import { create } from 'zustand';

export type DroneStatus = 'idle' | 'searching' | 'charging' | 'returning' | 'flying' | 'landed';
export type SimulationViewMode = 'TPP' | 'AI_COMMANDER' | 'MAP';

export interface Drone {
    id: string;
    x: number;
    y: number;
    z?: number;
    heading?: number;
    speed?: number;
    battery: number;
    survivorsFound: number;
    status: DroneStatus;
    reason: string;
    history: ReasoningHistory[];
    /** True once the first fleet frame for this drone has been applied. */
    hasTelemetry: boolean;
    /** Monotonic ms timestamp of the last telemetry frame for this drone. */
    lastTelemetryMs: number;
}

export interface Survivor {
    id: string;
    x: number;
    y: number;
    discovered: boolean;
    bodyTemp?: number;
    timeFound?: number;
    /** Authoritative drone attribution from backend survivor_state (when
     *  available). Falls back to nearest-drone heuristic in the generator. */
    discoveredBy?: string;
    /** Source phase the discovery came from (e.g. "scan_building"). */
    discoveredPhase?: string;
}

export type Point = { x: number; y: number };

export interface ReasoningHistory {
    timestamp: number;
    reason: string;
}

// ---------------------------------------------------------------------------
// Structured reasoning — one turn = one commander card + one grouped agent card.
// The generator emits fully-formed turns (all required agents already present);
// the UI renders directly from these fields, never from free-form strings.
// ---------------------------------------------------------------------------

export type ReasoningPhase = 'lawnmower' | 'scan_building';
export type ReasoningTurnKind =
    | 'seed'
    | 'phase'
    | 'strategy'
    | 'survivor'
    | 'survivor_stage1'
    | 'survivor_stage2'
    | 'survivor_alert'
    | 'drone_failure'
    | 'lifecycle'
    | 'mission_end';

/** Mission-lifecycle event codes emitted once per real transition. Recorded
 *  on the turn so the UI can style/group lifecycle events distinctly. */
export type LifecycleEventCode =
    | 'online'
    | 'arming'
    | 'movetoscan'
    | 'recall_charging'
    | 'landing_at_base'
    | 'startcharging'
    | 'chargingend'
    | 'arming_return'
    | 'resume_mission'
    | 'back_to_base'
    | 'landing_complete'
    | 'patrol_sector'
    | 'delegate_flight'
    | 'sensor_analysis'
    | 'route_optimization'
    | 'mission_summary'
    | 'thrust_loss'
    | 'nearest_drone_query'
    | 'database_handoff_query'
    | 'handoff_transfer_start'
    | 'handoff_transfer_complete'
    | 'end';

export interface TurnCommander {
    name: string;
    reasoning: string;
    mcp: string;
}

export interface TurnAgentRow {
    id: string;
    /** Raw backend node id; never rendered. */
    senderNode?: string;
    name: string;
    reasoning: string;
    mcp: string;
}

export interface ReasoningTurn {
    id: string;
    timestamp: number;
    phase?: ReasoningPhase;
    kind: ReasoningTurnKind;
    commander: TurnCommander;
    agents: TurnAgentRow[];
    /** Always true at publish time — the generator only emits complete turns. */
    completed: boolean;
    /** Dedupe signature; identical signatures are not re-pushed. */
    signature: string;
    /** Optional: one-line summary of all agent assignments (CoT line 3). */
    assignmentSummary?: string;
    /** Optional: discovered survivors snapshot at emission time (CoT line 2). */
    discoveredCount?: number;
    /** Optional: lifecycle event code if this turn was emitted from a
     *  mission-lifecycle transition. */
    eventCode?: LifecycleEventCode;
    /** When true, only the AgentGroupCard is rendered — no CommanderCard. */
    agentsOnly?: boolean;
}

/** Friendly display name lookup. Raw node ids must never leak into the UI. */
export function friendlyAgentName(node: string | undefined): string {
    if (!node) return 'Unknown Agent';
    switch (node) {
        case 'commander_node': return 'Commander';
        case 'agent_node/best_route': return 'Best Route Agent';
        case 'agent_node/drone_nw': return 'Drone_NW Agent';
        case 'agent_node/drone_ne': return 'Drone_NE Agent';
        case 'agent_node/drone_se': return 'Drone_SE Agent';
        case 'agent_node/drone_sw': return 'Drone_SW Agent';
        case 'agent_node/detection': return 'Detection Agent';
        case 'agent_node/database': return 'Database Agent';
        default: return 'Unknown Agent';
    }
}

/** Hard cap on reasoning turn history. Turns are larger than the old
 *  per-event records so the cap is lower. */
export const REASONING_TURN_CAP = 80;

export interface DroneStatusOverride {
    damaged?: boolean;
    image?: string;
    label?: string;
    reason?: string;
    ts?: number;
}

export interface MissionUiState {
    /** When true, hide the scan-cover overlay (designated_route --skip-lawnmower). */
    disableScanOverlay: boolean;
    source?: string;
    ts?: number;
    /** Per-drone status overrides published by mission scripts. Empty
     *  record when no drone is flagged. */
    droneStatusOverrides: Record<string, DroneStatusOverride>;
}

export interface ScanRevealCell {
    key: string;
    wx: number;
    wy: number;
}

/** Hard cap on reveal cell count to keep the SVG mask DOM bounded. */
export const SCAN_MAX_REVEAL_CELLS = 1500;

interface SwarmState {
    drones: Drone[];
    survivors: Survivor[];
    exploredCells: Set<string>;
    isRunning: boolean;
    orchestratorReason: string;
    orchestratorHistory: ReasoningHistory[];
    totalSurvivors: number;
    viewMode: SimulationViewMode;
    scanOverlayEnabled: boolean;
    mission: MissionUiState;
    scanRevealCells: ScanRevealCell[];
    scanRevealKeys: Set<string>;
    /** Rolling buffer of structured reasoning turns. */
    reasoningTurns: ReasoningTurn[];
    /** Gate flag: the AI Commander reasoning pipeline only runs once the
     *  user presses Start in the AI Commander modal. */
    aiCommanderStarted: boolean;

    setRunning: (isRunning: boolean) => void;
    updateDrone: (id: string, data: Partial<Drone>) => void;
    updateFleet: (fleetData: Array<Partial<Drone> & { name?: string }>) => void;
    setMissionState: (m: Partial<MissionUiState>) => void;
    discoverSurvivor: (id: string) => void;
    addExploredCell: (x: number, y: number) => void;
    setViewMode: (mode: SimulationViewMode) => void;
    appendScanReveals: (cells: ScanRevealCell[]) => void;
    clearScanReveals: () => void;
    initSurvivors: (list: Array<{ id: string; x: number; y: number }>) => void;
    applySurvivorState: (payload: {
        total?: number;
        discoveredIds?: string[];
        perDrone?: Record<string, number>;
        /** Per-survivor id -> { drone, phase } mapping from authoritative
         *  backend source. When omitted, attribution falls back to
         *  nearest-drone heuristic in the reasoning generator. */
        discovered?: Record<string, { drone?: string | null; phase?: string | null }>;
    }) => void;
    /** Push one fully-formed turn. No-op when the signature matches the
     *  previous turn (dedupe) — prevents repeated identical summaries. */
    pushReasoningTurn: (turn: ReasoningTurn) => void;
    setAiCommanderStarted: (started: boolean) => void;
    reset: () => void;
}

const createInitialHistory = (id: string): ReasoningHistory[] => [
    { timestamp: Date.now() - 120000, reason: `System initialization. Drone ${id} online.` },
    { timestamp: Date.now() - 60000, reason: `Diagnostics passed. Ready on charging pad.` },
    { timestamp: Date.now(), reason: 'Awaiting commands' },
];

export const GAZEBO_SPAWN_POSES = [
    { id: 'drone_nw', x: -35, y: 85 },
    { id: 'drone_ne', x: 150, y: 85 },
    { id: 'drone_se', x: 150, y: -100 },
    { id: 'drone_sw', x: -35, y: -100 },
] as const;

const INITIAL_DRONES: Drone[] = GAZEBO_SPAWN_POSES.map(({ id, x, y }) => ({
    id,
    x,
    y,
    z: 0,
    heading: 0,
    speed: 0,
    battery: 100,
    survivorsFound: 0,
    status: 'idle',
    reason: 'Awaiting commands',
    history: createInitialHistory(id),
    hasTelemetry: false,
    lastTelemetryMs: 0,
}));

const INITIAL_HISTORY: ReasoningHistory[] = [
    { timestamp: Date.now() - 120000, reason: 'System initialized. Booting up initial drone telemetry...' },
    { timestamp: Date.now() - 60000, reason: 'Calibration complete. Awaiting Gazebo fleet feed.' },
    { timestamp: Date.now(), reason: 'Connected to telemetry stream. Monitoring drones...' },
];

const INITIAL_SURVIVORS: Survivor[] = [];

const INITIAL_MISSION: MissionUiState = {
    disableScanOverlay: false,
    droneStatusOverrides: {},
};

export const useSwarmStore = create<SwarmState>()((set) => ({
    drones: INITIAL_DRONES,
    survivors: INITIAL_SURVIVORS,
    exploredCells: new Set<string>(),
    isRunning: false,
    orchestratorReason: 'Connected to telemetry stream. Monitoring drones...',
    orchestratorHistory: INITIAL_HISTORY,
    totalSurvivors: 0,
    viewMode: 'TPP',
    scanOverlayEnabled: true,
    mission: INITIAL_MISSION,
    scanRevealCells: [],
    scanRevealKeys: new Set<string>(),
    reasoningTurns: [],
    aiCommanderStarted: false,

    setRunning: (isRunning) => set({ isRunning }),

    pushReasoningTurn: (turn) => set((state) => {
        if (!turn) return {};
        const last = state.reasoningTurns[state.reasoningTurns.length - 1];
        // Dedupe: if the last turn has the exact same signature, skip. This
        // catches "strategy" summaries that haven't meaningfully changed
        // between ticks, while still letting critical turns (like survivor
        // detections) through because their signatures are unique per id.
        if (last && last.signature === turn.signature) return {};
        const combined = state.reasoningTurns.concat(turn);
        const trimmed = combined.length > REASONING_TURN_CAP
            ? combined.slice(combined.length - REASONING_TURN_CAP)
            : combined;
        return { reasoningTurns: trimmed };
    }),

    setAiCommanderStarted: (started) => set((state) => {
        if (state.aiCommanderStarted === started) return {};
        // Wipe any stale turns when (re)starting so the user gets a clean
        // feed rather than resuming on top of old content.
        if (started) {
            return { aiCommanderStarted: true, reasoningTurns: [] };
        }
        return { aiCommanderStarted: false };
    }),

    appendScanReveals: (incoming) => set((state) => {
        if (!incoming || incoming.length === 0) return {};
        const existingKeys = state.scanRevealKeys;
        const additions: ScanRevealCell[] = [];
        const seenInBatch = new Set<string>();
        for (const c of incoming) {
            if (existingKeys.has(c.key) || seenInBatch.has(c.key)) continue;
            seenInBatch.add(c.key);
            additions.push(c);
        }
        if (additions.length === 0) return {};
        const nextKeys = new Set(existingKeys);
        for (const c of additions) nextKeys.add(c.key);
        let nextCells = state.scanRevealCells.concat(additions);
        if (nextCells.length > SCAN_MAX_REVEAL_CELLS) {
            const drop = nextCells.length - SCAN_MAX_REVEAL_CELLS;
            const dropped = nextCells.slice(0, drop);
            nextCells = nextCells.slice(drop);
            for (const d of dropped) nextKeys.delete(d.key);
        }
        return { scanRevealCells: nextCells, scanRevealKeys: nextKeys };
    }),

    clearScanReveals: () => set({
        scanRevealCells: [],
        scanRevealKeys: new Set<string>(),
    }),

    setMissionState: (m) => set((state) => {
        const merged: MissionUiState = {
            ...state.mission,
            ...m,
            // Backend omits drone_status_overrides when no drone is
            // flagged, so an `undefined` spread from `m` leaves
            // `state.mission.droneStatusOverrides` intact. Reset to an
            // empty object if the backend explicitly sent none so a
            // cleared override actually propagates to the UI.
            droneStatusOverrides:
                m.droneStatusOverrides ?? state.mission.droneStatusOverrides ?? {},
        };
        return {
            mission: merged,
            scanOverlayEnabled: !merged.disableScanOverlay,
        };
    }),

    updateDrone: (id, data) => set((state) => ({
        drones: state.drones.map(d => d.id === id ? { ...d, ...data } : d)
    })),

    updateFleet: (fleetData) => set((state) => {
        const byId = new Map<string, Partial<Drone>>();
        for (const d of fleetData) {
            if (!d) continue;
            const key = (typeof d.id === 'string' && d.id)
                ? d.id
                : (typeof d.name === 'string' && d.name ? d.name : null);
            if (!key) continue;
            byId.set(key, d);
        }
        if (byId.size === 0) return {};
        const now = Date.now();
        const merged = state.drones.map(d => {
            const update = byId.get(d.id);
            if (!update) return d;
            byId.delete(d.id);
            return {
                ...d,
                ...update,
                id: d.id,
                hasTelemetry: true,
                lastTelemetryMs: now,
            };
        });
        for (const [id, update] of byId) {
            merged.push({
                id,
                x: update.x ?? 0,
                y: update.y ?? 0,
                z: update.z ?? 0,
                heading: update.heading ?? 0,
                speed: update.speed ?? 0,
                battery: update.battery ?? 100,
                survivorsFound: update.survivorsFound ?? 0,
                status: update.status ?? 'idle',
                reason: update.reason ?? 'Awaiting commands',
                history: update.history ?? createInitialHistory(id),
                hasTelemetry: true,
                lastTelemetryMs: now,
            });
        }
        return { drones: merged };
    }),

    discoverSurvivor: (id) => set((state) => ({
        survivors: state.survivors.map(s => s.id === id ? {
            ...s,
            discovered: true,
            timeFound: Date.now()
        } : s)
    })),

    initSurvivors: (list) => set((state) => {
        const existingById = new Map(state.survivors.map(s => [s.id, s]));
        let changed = state.survivors.length !== list.length;
        const next: Survivor[] = list.map((entry) => {
            const prev = existingById.get(entry.id);
            if (prev && prev.x === entry.x && prev.y === entry.y) {
                return prev;
            }
            changed = true;
            return {
                id: entry.id,
                x: entry.x,
                y: entry.y,
                discovered: prev?.discovered ?? false,
                timeFound: prev?.timeFound,
                bodyTemp: prev?.bodyTemp,
            };
        });
        if (!changed) return {};
        return {
            survivors: next,
            totalSurvivors: Math.max(state.totalSurvivors, next.length),
        };
    }),

    applySurvivorState: ({ total, discoveredIds, perDrone, discovered }) => set((state) => {
        const nextTotal = typeof total === 'number' && total > 0
            ? total
            : state.totalSurvivors;
        const discoveredSet = new Set(discoveredIds ?? []);
        let survivorsChanged = false;
        const nextSurvivors = state.survivors.map((s) => {
            const shouldBeDiscovered = discoveredSet.has(s.id);
            const meta = discovered ? discovered[s.id] : undefined;
            const nextBy = meta && typeof meta.drone === 'string' ? meta.drone : undefined;
            const nextPhase = meta && typeof meta.phase === 'string' ? meta.phase : undefined;
            const attrChanged = nextBy !== s.discoveredBy || nextPhase !== s.discoveredPhase;
            if (shouldBeDiscovered === s.discovered && !attrChanged) return s;
            survivorsChanged = true;
            if (shouldBeDiscovered) {
                return {
                    ...s,
                    discovered: true,
                    timeFound: s.timeFound ?? Date.now(),
                    discoveredBy: nextBy,
                    discoveredPhase: nextPhase,
                };
            }
            return {
                ...s,
                discovered: false,
                timeFound: undefined,
                discoveredBy: undefined,
                discoveredPhase: undefined,
            };
        });
        let dronesChanged = false;
        const nextDrones = perDrone
            ? state.drones.map((d) => {
                const count = perDrone[d.id];
                if (typeof count === 'number' && count !== d.survivorsFound) {
                    dronesChanged = true;
                    return { ...d, survivorsFound: count };
                }
                return d;
            })
            : state.drones;
        const out: Partial<SwarmState> = {};
        if (survivorsChanged) out.survivors = nextSurvivors;
        if (dronesChanged) out.drones = nextDrones;
        if (nextTotal !== state.totalSurvivors) out.totalSurvivors = nextTotal;
        return out;
    }),

    addExploredCell: (x, y) => set((state) => {
        const newSet = new Set(state.exploredCells);
        newSet.add(`${x},${y}`);
        return { exploredCells: newSet };
    }),

    setViewMode: (viewMode) => set({ viewMode }),

    reset: () => set({
        drones: INITIAL_DRONES,
        survivors: INITIAL_SURVIVORS,
        totalSurvivors: 0,
        exploredCells: new Set(),
        isRunning: false,
        orchestratorReason: 'Connected to telemetry stream. Monitoring drones...',
        orchestratorHistory: INITIAL_HISTORY,
        scanOverlayEnabled: true,
        mission: INITIAL_MISSION,
        scanRevealCells: [],
        scanRevealKeys: new Set<string>(),
        reasoningTurns: [],
        aiCommanderStarted: false,
    }),
}));
