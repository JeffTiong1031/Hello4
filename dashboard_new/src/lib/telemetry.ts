export type TelemetrySource = "mavsdk" | "gazebo" | "stale" | "init";
export type DroneTelemetryStatus = "flying" | "charging" | "idle" | "landed";

export interface DroneFrame {
  id: string;
  name: string;
  x: number;
  y: number;
  z: number;
  heading: number;
  speed: number;
  source: TelemetrySource;
  connected: boolean;
  in_air: boolean;
  status: DroneTelemetryStatus;
  battery: number;
  /** Total survivors discovered by this drone across all phases of the
   *  current mission. Injected by the backend from logs/survivor_state.json. */
  survivors_found?: number;
  mav_age_ms: number | null;
  gz_age_ms: number | null;
}

/** Per-drone status override published by mission scripts (e.g. the
 *  failover script flags drone_se on thrust loss). Forwarded verbatim by
 *  the backend so the UI can swap the condition image and render a
 *  DAMAGED badge. */
export interface DroneStatusOverride {
  damaged?: boolean;
  /** Filename under `/drones/` that replaces the default condition image. */
  image?: string;
  /** Short text rendered on the blinking overlay (e.g. "DAMAGED"). */
  label?: string;
  /** Optional machine-readable cause code for filters / analytics. */
  reason?: string;
  /** Epoch seconds the override was written. */
  ts?: number;
}

export interface MissionState {
  /** When true, the dashboard hides the scan-cover overlay. Set by
   *  `designated_route.py --skip-lawnmower`. Absent / false → overlay enabled. */
  disable_scan_overlay?: boolean;
  /** Free-form provenance string (e.g. "designated_route"). For diagnostics. */
  source?: string;
  /** Epoch seconds the flag was written, for staleness checks if needed. */
  ts?: number;
  /** Keyed by drone id; present only when a mission script has flagged
   *  one or more drones (e.g. DAMAGED on thrust loss). */
  drone_status_overrides?: Record<string, DroneStatusOverride>;
}

/** Global survivor discovery state piggy-backed onto every fleet frame.
 *  Produced by scripts/survivor_state.py; consumed by useSwarmStore to
 *  drive the total / per-drone counts and reveal discovered survivors on
 *  the map. */
export interface SurvivorDiscoveryMeta {
  /** Authoritative drone id that discovered the survivor, or null if the
   *  mission bootstrap pre-seeded the record without attribution. */
  drone?: string | null;
  phase?: string | null;
  ts?: number | null;
}

export interface SurvivorsState {
  mission_id?: string | null;
  total: number;
  discovered_ids: string[];
  per_drone: Record<string, number>;
  /** Per-survivor discovery metadata keyed by survivor id. Absent on old
   *  backends → frontend falls back to nearest-drone heuristic. */
  discovered?: Record<string, SurvivorDiscoveryMeta>;
  updated_ts?: number | null;
}

export interface FleetFrame {
  type: "fleet";
  ts: number;
  drones: DroneFrame[];
  /** Optional mission UI state piggy-backed onto every fleet frame. */
  mission?: MissionState;
  /** Global survivor discovery state. Absent on old backends → no survivor
   *  tracking; frontend falls back to "no discoveries". */
  survivors?: SurvivorsState;
}

export interface Building {
  name: string;
  coordinates: [number, number, number];
}

export interface Survivor {
  name: string;
  coordinates: [number, number, number];
}

export interface TargetBuilding {
  target_name: string;
  building_name?: string;
  building_coordinates: [number, number, number];
  nearest_survivor_name?: string;
  distance_xy_m?: number;
}

export interface RoadSegment {
  name: string;
  cx: number;
  cy: number;
  length: number;
  width: number;
  yaw: number;
}

export interface MapData {
  building_models: Building[];
  survivor_models: Survivor[];
  target_buildings: TargetBuilding[];
  roads?: RoadSegment[];
}
