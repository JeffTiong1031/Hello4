import { create } from 'zustand';

export type DroneStatus = 'idle' | 'searching' | 'charging' | 'returning' | 'flying' | 'landed';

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
}

export type Point = { x: number; y: number };

export interface ReasoningHistory {
    timestamp: number;
    reason: string;
}

export interface MissionUiState {
    /** When true, hide the scan-cover overlay (designated_route --skip-lawnmower). */
    disableScanOverlay: boolean;
    source?: string;
    ts?: number;
}

export interface ScanRevealCell {
    key: string;
    wx: number;
    wy: number;
}

/** Hard cap on reveal cell count to keep the SVG mask DOM bounded. Lives in
 *  the store so it survives LiveMap remounts. */
export const SCAN_MAX_REVEAL_CELLS = 1500;

interface SwarmState {
    drones: Drone[];
    survivors: Survivor[];
    exploredCells: Set<string>;
    isRunning: boolean;
    orchestratorReason: string;
    orchestratorHistory: ReasoningHistory[];
    totalSurvivors: number;
    viewMode: 'TPP' | 'FPP';
    /** Whether the scan-cover overlay should be rendered. Default true.
     *  Toggled off when the backend reports a mission with disable_scan_overlay. */
    scanOverlayEnabled: boolean;
    mission: MissionUiState;
    /** Persistent revealed cells for the scan-cover overlay. Kept in the
     *  store (not in LiveMap) so they survive panel/view-mode switches that
     *  unmount/remount LiveMap. */
    scanRevealCells: ScanRevealCell[];
    scanRevealKeys: Set<string>;

    setRunning: (isRunning: boolean) => void;
    updateDrone: (id: string, data: Partial<Drone>) => void;
    updateFleet: (fleetData: Array<Partial<Drone> & { name?: string }>) => void;
    setMissionState: (m: Partial<MissionUiState>) => void;
    discoverSurvivor: (id: string) => void;
    addExploredCell: (x: number, y: number) => void;
    setViewMode: (mode: 'TPP' | 'FPP') => void;
    appendScanReveals: (cells: ScanRevealCell[]) => void;
    clearScanReveals: () => void;
    /** Seed the survivor roster from MapData.survivor_models at app load.
     *  Survivors start hidden (`discovered=false`); the backend's survivor
     *  payload reveals them as drones find them. Idempotent — a second call
     *  with the same ids is a no-op. */
    initSurvivors: (list: Array<{ id: string; x: number; y: number }>) => void;
    /** Apply the global survivor payload from a FleetFrame. Marks any
     *  newly-discovered survivor, updates totalSurvivors, and keeps
     *  drone.survivorsFound in sync with per_drone. */
    applySurvivorState: (payload: {
        total?: number;
        discoveredIds?: string[];
        perDrone?: Record<string, number>;
    }) => void;
    reset: () => void;
}

const createInitialHistory = (id: string): ReasoningHistory[] => [
    { timestamp: Date.now() - 120000, reason: `System initialization. Drone ${id} online.` },
    { timestamp: Date.now() - 60000, reason: `Diagnostics passed. Ready on charging pad.` },
    { timestamp: Date.now(), reason: 'Awaiting commands' },
];

// Gazebo fleet IDs and spawn poses — mirror the `SPAWN_POSES` in LiveMap,
// `DRONE_PROFILES` in scripts/designated_route.py, and the drone models in
// world/disaster_zone_newest.sdf.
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

const INITIAL_MISSION: MissionUiState = { disableScanOverlay: false };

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

    setRunning: (isRunning) => set({ isRunning }),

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
        const merged: MissionUiState = { ...state.mission, ...m };
        // scanOverlayEnabled is the inverse of disableScanOverlay; collapsed
        // here so consumers can subscribe to one boolean.
        return {
            mission: merged,
            scanOverlayEnabled: !merged.disableScanOverlay,
        };
    }),

    updateDrone: (id, data) => set((state) => ({
        drones: state.drones.map(d => d.id === id ? { ...d, ...data } : d)
    })),

    updateFleet: (fleetData) => set((state) => {
        // Tolerate backend frames that populate either `id` or `name` (the
        // python backend sets both to the drone name; older snapshots only
        // carried `name`).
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
        // Any ids we didn't know about are new (e.g. backend added a drone)
        // — insert with safe defaults rather than dropping them.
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

    applySurvivorState: ({ total, discoveredIds, perDrone }) => set((state) => {
        const nextTotal = typeof total === 'number' && total > 0
            ? total
            : state.totalSurvivors;
        // Backend `discovered_ids` is AUTHORITATIVE: a survivor present in
        // the set is discovered, anything absent is not. We both promote
        // (false→true) and demote (true→false) accordingly — otherwise a
        // tab kept open across mission runs would carry stale discovered
        // flags from a previous run (e.g. after a skip-lawnmower reseed
        // narrows the discovered set). On demotion we clear timeFound so
        // the panel doesn't show a bogus "found at" timestamp for a
        // survivor that is no longer marked found.
        const discoveredSet = new Set(discoveredIds ?? []);
        let survivorsChanged = false;
        const nextSurvivors = state.survivors.map((s) => {
            const shouldBeDiscovered = discoveredSet.has(s.id);
            if (shouldBeDiscovered === s.discovered) return s;
            survivorsChanged = true;
            if (shouldBeDiscovered) {
                return { ...s, discovered: true, timeFound: s.timeFound ?? Date.now() };
            }
            return { ...s, discovered: false, timeFound: undefined };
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
    }),
}));
