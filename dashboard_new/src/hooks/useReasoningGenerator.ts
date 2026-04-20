"use client";

import { useEffect, useRef } from "react";
import {
    useSwarmStore,
    friendlyAgentName,
    type Drone,
    type DroneStatus,
    type LifecycleEventCode,
    type ReasoningPhase,
    type ReasoningTurn,
    type ReasoningTurnKind,
    type Survivor,
    type TurnAgentRow,
} from "@/store/useSwarmStore";

// ---------------------------------------------------------------------------
// Phase model — see scripts/lawnmower_search.py and scripts/designated_route.py.
// ---------------------------------------------------------------------------

function mapSourceToPhase(
    source: string | undefined,
    disableScanOverlay: boolean,
): ReasoningPhase {
    if (disableScanOverlay) return "scan_building";
    if (!source) return "lawnmower";
    const s = source.toLowerCase();
    if (s.includes("designated") || s.includes("route") || s.includes("scan_building")) {
        return "scan_building";
    }
    return "lawnmower";
}

// ---------------------------------------------------------------------------
// Deterministic helpers
// ---------------------------------------------------------------------------

let seq = 0;
const nextId = (tag: string) => {
    seq = (seq + 1) | 0;
    return `${tag}-${Date.now().toString(36)}-${seq.toString(36)}`;
};

const fmt = (n: number | undefined) =>
    typeof n === "number" && Number.isFinite(n) ? n.toFixed(1) : "0.0";

function droneQuadrant(id: string): "NW" | "NE" | "SE" | "SW" | null {
    const m = /drone_(nw|ne|se|sw)/i.exec(id);
    return m ? (m[1].toUpperCase() as "NW" | "NE" | "SE" | "SW") : null;
}

function nearestDroneToSurvivor(
    survivor: Survivor,
    drones: Drone[],
): Drone | null {
    let best: Drone | null = null;
    let bestD = Infinity;
    for (const d of drones) {
        const dx = d.x - survivor.x;
        const dy = d.y - survivor.y;
        const r = dx * dx + dy * dy;
        if (r < bestD) {
            bestD = r;
            best = d;
        }
    }
    return best;
}

function fnvHash(s: string): number {
    let h = 2166136261;
    for (let i = 0; i < s.length; i++) {
        h ^= s.charCodeAt(i);
        h = Math.imul(h, 16777619);
    }
    return h >>> 0;
}

function detectionConfidence(id: string, floor = 62): number {
    const span = 36; // 62..98
    return floor + (fnvHash(id) % span);
}

// ---------------------------------------------------------------------------
// Static map (charging centers + roads) for Best Route Agent.
// ---------------------------------------------------------------------------

interface ChargingCenter { name: string; x: number; y: number; }
interface Road { name: string; cx: number; cy: number; }
interface StaticMapCache { chargingCenters: ChargingCenter[]; roads: Road[]; }

let staticMapCache: StaticMapCache | null = null;
let staticMapLoading: Promise<void> | null = null;

function loadStaticMap(): Promise<void> {
    if (staticMapCache) return Promise.resolve();
    if (staticMapLoading) return staticMapLoading;
    staticMapLoading = (async () => {
        try {
            const r = await fetch("/static-map.json", { cache: "no-store" });
            if (!r.ok) return;
            const data = await r.json();
            const buildings: Array<{ name: string; coordinates: [number, number, number] }> =
                Array.isArray(data?.building_models) ? data.building_models : [];
            const roads: Array<{ name: string; cx: number; cy: number }> =
                Array.isArray(data?.roads) ? data.roads : [];
            staticMapCache = {
                chargingCenters: buildings
                    .filter((b) => typeof b.name === "string" && b.name.startsWith("charging_center"))
                    .map((b) => ({ name: b.name, x: b.coordinates[0], y: b.coordinates[1] })),
                roads: roads.map((r) => ({ name: r.name, cx: r.cx, cy: r.cy })),
            };
        } catch {
            staticMapCache = { chargingCenters: [], roads: [] };
        }
    })();
    return staticMapLoading;
}

function nearestByXY<T>(
    target: { x: number; y: number },
    list: T[],
    getX: (t: T) => number,
    getY: (t: T) => number,
): { item: T; dist: number } | null {
    let best: T | null = null;
    let bestD = Infinity;
    for (const item of list) {
        const dx = getX(item) - target.x;
        const dy = getY(item) - target.y;
        const d = Math.hypot(dx, dy);
        if (d < bestD) {
            bestD = d;
            best = item;
        }
    }
    return best ? { item: best, dist: bestD } : null;
}

function chargingCenterFriendlyName(raw: string): string {
    const q = raw.replace(/^charging_center_/, "").toUpperCase();
    return q ? `Charging Center ${q}` : raw;
}

// ---------------------------------------------------------------------------
// Turn building helpers
// ---------------------------------------------------------------------------

function makeAgentRow(
    senderNode: string,
    reasoning: string,
    mcp: string,
): TurnAgentRow {
    return {
        id: nextId("agt"),
        senderNode,
        name: friendlyAgentName(senderNode),
        reasoning,
        mcp,
    };
}

function buildTurn(params: {
    kind: ReasoningTurnKind;
    phase?: ReasoningPhase;
    eventCode?: LifecycleEventCode;
    commanderReasoning: string;
    commanderMcp: string;
    agents: TurnAgentRow[];
    assignmentSummary?: string;
    discoveredCount?: number;
    signatureExtra?: string;
}): ReasoningTurn {
    const {
        kind, phase, eventCode, commanderReasoning, commanderMcp, agents,
        assignmentSummary, discoveredCount, signatureExtra,
    } = params;

    const sigPayload = JSON.stringify({
        kind,
        phase,
        event: eventCode,
        cmd: { r: commanderReasoning, m: commanderMcp },
        agents: agents.map((a) => ({ n: a.name, r: a.reasoning, m: a.mcp })),
        assignmentSummary,
        discoveredCount,
        extra: signatureExtra,
    });

    return {
        id: nextId("turn"),
        timestamp: Date.now(),
        kind,
        phase,
        eventCode,
        commander: {
            name: friendlyAgentName("commander_node"),
            reasoning: commanderReasoning,
            mcp: commanderMcp,
        },
        agents,
        completed: true,
        signature: String(fnvHash(sigPayload)),
        assignmentSummary,
        discoveredCount,
    };
}

// ---------------------------------------------------------------------------
// Drone spawn / hub model — must mirror GAZEBO_SPAWN_POSES in the store and
// dashboard_backend.py DRONES config.
// ---------------------------------------------------------------------------

const SPAWN_POSES: Record<string, { x: number; y: number }> = {
    drone_nw: { x: -35, y: 85 },
    drone_ne: { x: 150, y: 85 },
    drone_se: { x: 150, y: -100 },
    drone_sw: { x: -35, y: -100 },
};

const HUB_RADIUS_M = 15;
const RESUME_CHECKPOINT_M = 10;
const BATTERY_LOW_PCT = 20;
const BATTERY_FULL_PCT = 95;

function distXY(a: { x: number; y: number }, b: { x: number; y: number }): number {
    return Math.hypot(a.x - b.x, a.y - b.y);
}

function droneHub(d: Drone): { x: number; y: number } {
    return SPAWN_POSES[d.id] ?? SPAWN_POSES.drone_nw;
}

function isFlying(d: Drone): boolean {
    return d.status === "flying" || d.status === "returning" || d.status === "searching";
}

function isNearHub(d: Drone): boolean {
    return distXY(d, droneHub(d)) <= HUB_RADIUS_M;
}

// ---------------------------------------------------------------------------
// Per-drone + global lifecycle state refs
// ---------------------------------------------------------------------------

interface PerDroneState {
    prevStatus: DroneStatus | null;
    prevFlying: boolean;
    prevNearHub: boolean;
    savedCheckpoint: { x: number; y: number; t: number } | null;
    inRechargeCycle: boolean;
    rechargeRecalled: boolean;
    landingAtBaseEmitted: boolean;
    startChargingEmitted: boolean;
    chargingEndEmitted: boolean;
    armingReturnEmitted: boolean;
    resumeEmitted: boolean;
}

function initialPerDrone(): PerDroneState {
    return {
        prevStatus: null,
        prevFlying: false,
        prevNearHub: true,
        savedCheckpoint: null,
        inRechargeCycle: false,
        rechargeRecalled: false,
        landingAtBaseEmitted: false,
        startChargingEmitted: false,
        chargingEndEmitted: false,
        armingReturnEmitted: false,
        resumeEmitted: false,
    };
}

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

/** If no drone has produced a telemetry frame within this window, treat the
 *  Python mission script as stopped and pause emissions (before terminal
 *  end only). */
const INACTIVITY_IDLE_MS = 10000;

/** Tick cadence of the poller — independent of emission cadence. */
const TICK_MS = 2000;

/** After all drones are grounded near their hubs post-scan, wait this long
 *  before emitting terminal end (unless an explicit atexit signal arrives). */
const MISSION_END_DEBOUNCE_MS = 4000;

export function useReasoningGenerator() {
    const pushReasoningTurn = useSwarmStore((s) => s.pushReasoningTurn);
    const aiCommanderStarted = useSwarmStore((s) => s.aiCommanderStarted);

    const prevDiscoveredRef = useRef<Set<string>>(new Set());
    const prevPhaseRef = useRef<ReasoningPhase | null>(null);
    const seededRef = useRef(false);
    const isPausedRef = useRef(false);

    // Global lifecycle gates — each event fires at most once per session.
    const onlineEmittedRef = useRef(false);
    const armingEmittedRef = useRef(false);
    const moveToScanEmittedRef = useRef(false);
    const backToBaseEmittedRef = useRef(false);
    const landingCompleteEmittedRef = useRef(false);
    const terminalEndEmittedRef = useRef(false);
    const missionEndedRef = useRef(false); // Hard freeze after terminal end.
    const missionEndTimerStartRef = useRef<number | null>(null);

    // Per-drone state — keyed by drone id.
    const perDroneRef = useRef<Map<string, PerDroneState>>(new Map());

    useEffect(() => {
        if (typeof window === "undefined") return;
        if (!aiCommanderStarted) return;

        // Reset per-session refs so each Start produces a clean feed.
        prevDiscoveredRef.current = new Set();
        prevPhaseRef.current = null;
        seededRef.current = false;
        isPausedRef.current = false;
        onlineEmittedRef.current = false;
        armingEmittedRef.current = false;
        moveToScanEmittedRef.current = false;
        backToBaseEmittedRef.current = false;
        landingCompleteEmittedRef.current = false;
        terminalEndEmittedRef.current = false;
        missionEndedRef.current = false;
        missionEndTimerStartRef.current = null;
        perDroneRef.current = new Map();

        loadStaticMap();

        // Gated push — every emission funnels through here so the
        // missionEnded freeze is enforced in exactly one place.
        const emit = (turn: ReasoningTurn) => {
            if (missionEndedRef.current) return;
            pushReasoningTurn(turn);
        };

        const tick = () => {
            // Hard stop: once terminal end has been emitted, no further
            // reasoning turns are permitted for this run, even if telemetry
            // continues to flow from a stale backend.
            if (missionEndedRef.current) return;

            const state = useSwarmStore.getState();
            const { drones, survivors, mission } = state;
            const now = Date.now();
            const phase = mapSourceToPhase(
                mission.source,
                mission.disableScanOverlay,
            );

            // Inactivity heuristic — pause before terminal end only.
            const drones_hasTelemetry = drones.some((d) => d.hasTelemetry);
            const lastTelemetryMs = drones.reduce(
                (acc, d) => (d.lastTelemetryMs > acc ? d.lastTelemetryMs : acc),
                0,
            );
            const missionTs = typeof mission.ts === "number" ? mission.ts * 1000 : 0;
            const lastActivityMs = Math.max(lastTelemetryMs, missionTs);
            const isActive = seededRef.current
                ? drones_hasTelemetry && lastActivityMs > 0 && (now - lastActivityMs) < INACTIVITY_IDLE_MS
                : true;

            if (!isActive) {
                isPausedRef.current = true;
                return;
            }
            if (isPausedRef.current && isActive) {
                isPausedRef.current = false;
            }

            // --- Seed: one-time boot turn -----------------------------------
            if (!seededRef.current) {
                seededRef.current = true;
                prevPhaseRef.current = phase;
                const agents: TurnAgentRow[] = drones.map((d) =>
                    makeAgentRow(
                        `agent_node/${d.id}`,
                        `${droneQuadrant(d.id) ?? "sector"} sector standing by.`,
                        `low_level_mcp.${d.id}.ready`,
                    ),
                );
                emit(buildTurn({
                    kind: "seed",
                    phase,
                    commanderReasoning: `Commander online. Active phase ${phase}. Awaiting drone telemetry handshake.`,
                    commanderMcp: "high_level_mcp.plan_active_phase",
                    agents,
                }));
                for (const s of survivors) {
                    if (s.discovered) prevDiscoveredRef.current.add(s.id);
                }
            }

            // --- Phase transition ------------------------------------------
            if (prevPhaseRef.current !== phase) {
                const prev = prevPhaseRef.current;
                prevPhaseRef.current = phase;
                const agents: TurnAgentRow[] = drones.map((d) =>
                    makeAgentRow(
                        `agent_node/${d.id}`,
                        `Copy phase ${phase}. Adjusting track for ${droneQuadrant(d.id) ?? "sector"}.`,
                        `low_level_mcp.${d.id}.apply_phase`,
                    ),
                );
                emit(buildTurn({
                    kind: "phase",
                    phase,
                    commanderReasoning: `Phase transition ${prev ?? "init"} → ${phase}. Reassigning sectors across the agent mesh.`,
                    commanderMcp: "high_level_mcp.plan_active_phase",
                    agents,
                    signatureExtra: `${prev}->${phase}`,
                }));
            }

            // --- Lifecycle: online check before takeoff --------------------
            const allOnline = drones.length > 0 && drones.every((d) => d.hasTelemetry);
            if (!onlineEmittedRef.current && allOnline) {
                onlineEmittedRef.current = true;
                const agents: TurnAgentRow[] = drones.map((d) =>
                    makeAgentRow(
                        `agent_node/${d.id}`,
                        `${droneQuadrant(d.id) ?? "sector"} Agent: Online check OK. Battery ${d.battery.toFixed(0)}%, position (${fmt(d.x)}, ${fmt(d.y)}).`,
                        `low_level_mcp.${d.id}.report_online`,
                    ),
                );
                emit(buildTurn({
                    kind: "lifecycle",
                    phase,
                    eventCode: "online",
                    commanderReasoning: `Pre-flight online check: all ${drones.length} selected drones report telemetry and are ready to arm.`,
                    commanderMcp: "high_level_mcp.pre_flight_online_check",
                    agents,
                    signatureExtra: "lifecycle:online",
                }));
            }

            // --- Per-drone transition tracking ----------------------------
            const anyFlying = drones.some(isFlying);
            const everyGroundedNearHub = drones.length > 0 && drones.every((d) => !isFlying(d) && isNearHub(d));

            for (const d of drones) {
                let pd = perDroneRef.current.get(d.id);
                if (!pd) {
                    pd = initialPerDrone();
                    perDroneRef.current.set(d.id, pd);
                }

                const nowFlying = isFlying(d);
                const nowNearHub = isNearHub(d);
                const prevFlying = pd.prevFlying;

                // --- arming (global, first drone becoming flying after online) ---
                if (!armingEmittedRef.current && onlineEmittedRef.current
                    && !prevFlying && nowFlying) {
                    armingEmittedRef.current = true;
                    const agents: TurnAgentRow[] = drones.map((x) =>
                        makeAgentRow(
                            `agent_node/${x.id}`,
                            `${droneQuadrant(x.id) ?? "sector"} Agent: Arming motors and establishing offboard hold.`,
                            `low_level_mcp.${x.id}.arm_and_takeoff`,
                        ),
                    );
                    emit(buildTurn({
                        kind: "lifecycle",
                        phase,
                        eventCode: "arming",
                        commanderReasoning: "Arming fleet: motors spooling up, offboard hold confirmed across all responders.",
                        commanderMcp: "high_level_mcp.arm_fleet",
                        agents,
                        signatureExtra: "lifecycle:arming",
                    }));
                }

                // --- movetoscan (global, first drone to leave hub after arming) ---
                if (!moveToScanEmittedRef.current && armingEmittedRef.current
                    && nowFlying && !nowNearHub) {
                    moveToScanEmittedRef.current = true;
                    const agents: TurnAgentRow[] = drones
                        .filter((x) => isFlying(x))
                        .map((x) =>
                            makeAgentRow(
                                `agent_node/${x.id}`,
                                `${droneQuadrant(x.id) ?? "sector"} Agent: Departing hub, routing to first assigned waypoint.`,
                                `low_level_mcp.${x.id}.offboard_set_position`,
                            ),
                        );
                    emit(buildTurn({
                        kind: "lifecycle",
                        phase,
                        eventCode: "movetoscan",
                        commanderReasoning: "Fleet moving to scan: drones departing hubs and heading to assigned scan tracks.",
                        commanderMcp: "high_level_mcp.dispatch_scan_tracks",
                        agents,
                        signatureExtra: "lifecycle:movetoscan",
                    }));
                }

                // --- recall base charging (per-drone, battery ≤ 20 while flying) ---
                if (!pd.inRechargeCycle && nowFlying && d.battery <= BATTERY_LOW_PCT) {
                    pd.inRechargeCycle = true;
                    pd.rechargeRecalled = true;
                    pd.landingAtBaseEmitted = false;
                    pd.startChargingEmitted = false;
                    pd.chargingEndEmitted = false;
                    pd.armingReturnEmitted = false;
                    pd.resumeEmitted = false;
                    pd.savedCheckpoint = { x: d.x, y: d.y, t: now };
                    const label = droneQuadrant(d.id) ?? "sector";
                    const agents: TurnAgentRow[] = [
                        makeAgentRow(
                            `agent_node/${d.id}`,
                            `${label} Agent: Battery ${d.battery.toFixed(0)}% ≤ ${BATTERY_LOW_PCT}%. Saving checkpoint (${fmt(d.x)}, ${fmt(d.y)}). Recalling to hub for recharge.`,
                            `low_level_mcp.${d.id}.rtl_for_recharge`,
                        ),
                    ];
                    emit(buildTurn({
                        kind: "lifecycle",
                        phase,
                        eventCode: "recall_charging",
                        commanderReasoning: `${label} drone low battery — recalling to hub for recharge and saving last checkpoint.`,
                        commanderMcp: "high_level_mcp.recall_for_charging",
                        agents,
                        signatureExtra: `lifecycle:recall:${d.id}`,
                    }));
                }

                // --- landing at base (recharge-active drone reaches hub & exits flying) ---
                if (pd.inRechargeCycle && !pd.landingAtBaseEmitted
                    && prevFlying && !nowFlying && nowNearHub) {
                    pd.landingAtBaseEmitted = true;
                    const label = droneQuadrant(d.id) ?? "sector";
                    emit(buildTurn({
                        kind: "lifecycle",
                        phase,
                        eventCode: "landing_at_base",
                        commanderReasoning: `${label} drone touched down at base for recharge.`,
                        commanderMcp: "high_level_mcp.land_at_base",
                        agents: [
                            makeAgentRow(
                                `agent_node/${d.id}`,
                                `${label} Agent: Landing at base, engaging ground power interface.`,
                                `low_level_mcp.${d.id}.land`,
                            ),
                        ],
                        signatureExtra: `lifecycle:landing:${d.id}`,
                    }));
                }

                // --- startcharging (status enters charging during recharge cycle) ---
                if (pd.inRechargeCycle && !pd.startChargingEmitted
                    && pd.prevStatus !== "charging" && d.status === "charging") {
                    pd.startChargingEmitted = true;
                    const label = droneQuadrant(d.id) ?? "sector";
                    emit(buildTurn({
                        kind: "lifecycle",
                        phase,
                        eventCode: "startcharging",
                        commanderReasoning: `${label} drone charging started at base hub.`,
                        commanderMcp: "high_level_mcp.charge_start",
                        agents: [
                            makeAgentRow(
                                `agent_node/${d.id}`,
                                `${label} Agent: Charging started at ${d.battery.toFixed(0)}%.`,
                                `low_level_mcp.${d.id}.charge_start`,
                            ),
                        ],
                        signatureExtra: `lifecycle:startcharging:${d.id}`,
                    }));
                }

                // --- chargingend (charging → idle with battery ≥ full threshold) ---
                if (pd.inRechargeCycle && !pd.chargingEndEmitted
                    && pd.prevStatus === "charging" && d.status !== "charging"
                    && d.battery >= BATTERY_FULL_PCT) {
                    pd.chargingEndEmitted = true;
                    const label = droneQuadrant(d.id) ?? "sector";
                    emit(buildTurn({
                        kind: "lifecycle",
                        phase,
                        eventCode: "chargingend",
                        commanderReasoning: `${label} drone finished charging (${d.battery.toFixed(0)}%).`,
                        commanderMcp: "high_level_mcp.charge_end",
                        agents: [
                            makeAgentRow(
                                `agent_node/${d.id}`,
                                `${label} Agent: Charging complete at ${d.battery.toFixed(0)}%. Ready for takeoff.`,
                                `low_level_mcp.${d.id}.charge_end`,
                            ),
                        ],
                        signatureExtra: `lifecycle:chargingend:${d.id}`,
                    }));
                }

                // --- arming and return last saved location (post-charge takeoff) ---
                if (pd.inRechargeCycle && pd.chargingEndEmitted && !pd.armingReturnEmitted
                    && !prevFlying && nowFlying && pd.savedCheckpoint) {
                    pd.armingReturnEmitted = true;
                    const label = droneQuadrant(d.id) ?? "sector";
                    const cp = pd.savedCheckpoint;
                    emit(buildTurn({
                        kind: "lifecycle",
                        phase,
                        eventCode: "arming_return",
                        commanderReasoning: `${label} drone arming to return to saved checkpoint (${fmt(cp.x)}, ${fmt(cp.y)}).`,
                        commanderMcp: "high_level_mcp.resume_from_checkpoint",
                        agents: [
                            makeAgentRow(
                                `agent_node/${d.id}`,
                                `${label} Agent: Armed. Navigating to saved checkpoint (${fmt(cp.x)}, ${fmt(cp.y)}).`,
                                `low_level_mcp.${d.id}.goto_checkpoint`,
                            ),
                        ],
                        signatureExtra: `lifecycle:armreturn:${d.id}`,
                    }));
                }

                // --- resume mission (drone reaches checkpoint vicinity, continues) ---
                if (pd.inRechargeCycle && pd.armingReturnEmitted && !pd.resumeEmitted
                    && pd.savedCheckpoint && nowFlying
                    && distXY(d, pd.savedCheckpoint) <= RESUME_CHECKPOINT_M) {
                    pd.resumeEmitted = true;
                    const label = droneQuadrant(d.id) ?? "sector";
                    emit(buildTurn({
                        kind: "lifecycle",
                        phase,
                        eventCode: "resume_mission",
                        commanderReasoning: `${label} drone reached saved checkpoint and is resuming mission track.`,
                        commanderMcp: "high_level_mcp.resume_mission",
                        agents: [
                            makeAgentRow(
                                `agent_node/${d.id}`,
                                `${label} Agent: Checkpoint reacquired. Resuming designated route.`,
                                `low_level_mcp.${d.id}.resume_path`,
                            ),
                        ],
                        signatureExtra: `lifecycle:resume:${d.id}`,
                    }));
                    // Close the recharge cycle so a subsequent battery dip
                    // re-arms the per-drone gates cleanly.
                    pd.inRechargeCycle = false;
                    pd.rechargeRecalled = false;
                    pd.savedCheckpoint = null;
                }

                pd.prevStatus = d.status;
                pd.prevFlying = nowFlying;
                pd.prevNearHub = nowNearHub;
            }

            // --- Survivor discovery — 3-cell staged flow -------------------
            const discoveredNow = new Set<string>();
            for (const s of survivors) if (s.discovered) discoveredNow.add(s.id);
            for (const id of discoveredNow) {
                if (prevDiscoveredRef.current.has(id)) continue;
                prevDiscoveredRef.current.add(id);

                const survivor = survivors.find((s) => s.id === id);
                if (!survivor) continue;

                // Attribution: prefer authoritative backend metadata; fall
                // back to nearest-drone heuristic only when absent or null.
                let attributedDroneId: string | null = null;
                if (typeof survivor.discoveredBy === "string" && survivor.discoveredBy.length > 0) {
                    attributedDroneId = survivor.discoveredBy;
                }
                if (!attributedDroneId) {
                    const nearest = nearestDroneToSurvivor(survivor, drones);
                    attributedDroneId = nearest?.id ?? "drone_nw";
                }

                const droneLabel = droneQuadrant(attributedDroneId) ?? "NW";
                const droneAgentName = friendlyAgentName(`agent_node/${attributedDroneId}`);
                const conf = detectionConfidence(id);
                const coords = `(${fmt(survivor.x)}, ${fmt(survivor.y)})`;
                const ts = new Date(now).toISOString();

                // --- Stage 1 — responder + Detection Agent --------------
                const stage1Agents: TurnAgentRow[] = [
                    makeAgentRow(
                        `agent_node/${attributedDroneId}`,
                        `${droneAgentName}: Descending for close-range sensor pass at coord ${coords}.`,
                        `low_level_mcp.${attributedDroneId}.inspect_descend`,
                    ),
                    makeAgentRow(
                        "agent_node/detection",
                        `Detection Agent: Heartbeat and breathing cadence captured at coord ${coords}, confidence ${conf}%.`,
                        "low_level_mcp.detection.emit_survivor_found",
                    ),
                    makeAgentRow(
                        "agent_node/detection",
                        `Detection Agent: Requesting Database Agent confirmation and Best Route Agent route calculation.`,
                        "low_level_mcp.detection.request_confirmation",
                    ),
                ];
                emit(buildTurn({
                    kind: "survivor_stage1",
                    phase,
                    commanderReasoning: `Detection spike near ${coords} — ${droneLabel} responder descending for close-range sensor pass. Confidence ${conf}%.`,
                    commanderMcp: "high_level_mcp.survivor_event_review",
                    agents: stage1Agents,
                    signatureExtra: `survivor:${id}:stage1`,
                }));

                // --- Stage 2 — Database + Best Route --------------------
                const stage2Agents: TurnAgentRow[] = [
                    makeAgentRow(
                        "agent_node/database",
                        `Database Agent: Credible — confidence ${conf}% ≥ 60% gate, timestamp ${ts}.`,
                        "low_level_mcp.database.record_survivor_event",
                    ),
                ];
                const sm = staticMapCache;
                let routeHintText: string | null = null;
                let nearestCCName: string | null = null;
                if (sm && sm.chargingCenters.length > 0) {
                    const nearestCC = nearestByXY(
                        { x: survivor.x, y: survivor.y },
                        sm.chargingCenters,
                        (c) => c.x,
                        (c) => c.y,
                    );
                    if (nearestCC) {
                        const cc = nearestCC.item;
                        const mid = { x: (cc.x + survivor.x) / 2, y: (cc.y + survivor.y) / 2 };
                        const nearestRoad = sm.roads.length > 0
                            ? nearestByXY(mid, sm.roads, (r) => r.cx, (r) => r.cy)
                            : null;
                        const roadHint = nearestRoad
                            ? `via ${nearestRoad.item.name} near midpoint (${fmt(mid.x)}, ${fmt(mid.y)})`
                            : "direct line; no road grid available";
                        nearestCCName = chargingCenterFriendlyName(cc.name);
                        routeHintText = `${nearestCCName} at (${fmt(cc.x)}, ${fmt(cc.y)}), ${nearestCC.dist.toFixed(1)}m away; ${roadHint}`;
                        stage2Agents.push(makeAgentRow(
                            "agent_node/best_route",
                            `Best Route Agent: Nearest hub ${nearestCCName} at (${fmt(cc.x)}, ${fmt(cc.y)}), ${nearestCC.dist.toFixed(1)}m. Recommended approach ${roadHint}.`,
                            "low_level_mcp.best_route.recommend_nearest",
                        ));
                    }
                }
                if (stage2Agents.length === 1) {
                    // Fallback — keep the turn useful even without a static map.
                    stage2Agents.push(makeAgentRow(
                        "agent_node/best_route",
                        `Best Route Agent: No static hub data loaded; deferring route to on-board planner.`,
                        "low_level_mcp.best_route.recommend_nearest",
                    ));
                }
                emit(buildTurn({
                    kind: "survivor_stage2",
                    phase,
                    commanderReasoning: `Confirming survivor at ${coords}: Database Agent gate check + Best Route Agent route calculation.`,
                    commanderMcp: "high_level_mcp.survivor_event_confirm",
                    agents: stage2Agents,
                    signatureExtra: `survivor:${id}:stage2`,
                }));

                // --- Stage 3 — Commander alert summary ------------------
                const routeLine = routeHintText
                    ? `Recommended hub: ${routeHintText}.`
                    : "Recommended hub: pending route data.";
                const commanderAlert =
                    `🚨 SURVIVOR CONFIRMED — ${droneAgentName} at ${coords}. `
                    + `Confidence ${conf}% (gate ≥ 60%), timestamp ${ts}. ${routeLine}`;
                emit(buildTurn({
                    kind: "survivor_alert",
                    phase,
                    commanderReasoning: commanderAlert,
                    commanderMcp: "high_level_mcp.survivor_alert_broadcast",
                    agents: [],
                    signatureExtra: `survivor:${id}:alert`,
                }));
            }

            // --- Mission end detection ------------------------------------
            const sourceStr = (mission.source ?? "").toLowerCase();
            const isTerminalSource = sourceStr.includes("atexit");

            // back_to_base: after movetoscan, all drones grounded near hubs
            // again. Fires once.
            if (!backToBaseEmittedRef.current && moveToScanEmittedRef.current
                && everyGroundedNearHub) {
                backToBaseEmittedRef.current = true;
                const agents: TurnAgentRow[] = drones.map((d) =>
                    makeAgentRow(
                        `agent_node/${d.id}`,
                        `${droneQuadrant(d.id) ?? "sector"} Agent: Returned to hub, scan segment complete.`,
                        `low_level_mcp.${d.id}.return_to_base`,
                    ),
                );
                emit(buildTurn({
                    kind: "lifecycle",
                    phase,
                    eventCode: "back_to_base",
                    commanderReasoning: "Scan complete — all drones returning to base.",
                    commanderMcp: "high_level_mcp.back_to_base",
                    agents,
                    signatureExtra: "lifecycle:back_to_base",
                }));
            }

            // landing_complete: all drones landed at base post-scan.
            if (!landingCompleteEmittedRef.current && backToBaseEmittedRef.current
                && everyGroundedNearHub
                && drones.every((d) => d.status === "landed" || d.status === "idle" || d.status === "charging")) {
                landingCompleteEmittedRef.current = true;
                emit(buildTurn({
                    kind: "lifecycle",
                    phase,
                    eventCode: "landing_complete",
                    commanderReasoning: "All drones have landed at base. Mission wind-down in progress.",
                    commanderMcp: "high_level_mcp.landing_complete",
                    agents: drones.map((d) => makeAgentRow(
                        `agent_node/${d.id}`,
                        `${droneQuadrant(d.id) ?? "sector"} Agent: Safely landed. Standing down.`,
                        `low_level_mcp.${d.id}.stand_down`,
                    )),
                    signatureExtra: "lifecycle:landing_complete",
                }));
                missionEndTimerStartRef.current = now;
            }

            // end: terminal signal OR debounced completion after landing.
            if (!terminalEndEmittedRef.current) {
                const debouncedCompletion =
                    landingCompleteEmittedRef.current
                    && missionEndTimerStartRef.current !== null
                    && (now - missionEndTimerStartRef.current) >= MISSION_END_DEBOUNCE_MS
                    && !anyFlying;

                if (isTerminalSource || debouncedCompletion) {
                    terminalEndEmittedRef.current = true;
                    const reasonDetail = isTerminalSource
                        ? "mission script signalled terminal exit"
                        : "all objectives satisfied and fleet standing down";
                    emit(buildTurn({
                        kind: "mission_end",
                        phase,
                        eventCode: "end",
                        commanderReasoning: `Mission end — ${reasonDetail}. Reasoning stream closing.`,
                        commanderMcp: "high_level_mcp.mission_end",
                        agents: [],
                        signatureExtra: "lifecycle:end",
                    }));
                    // Engage the hard freeze AFTER the end turn is pushed
                    // so the terminal cell is recorded and no further turns
                    // can be emitted for this run.
                    missionEndedRef.current = true;
                }
            }
        };

        tick();
        const timer = window.setInterval(tick, TICK_MS);
        return () => window.clearInterval(timer);
    }, [pushReasoningTurn, aiCommanderStarted]);
}
