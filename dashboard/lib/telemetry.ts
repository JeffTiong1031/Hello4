export type TelemetrySource = "mavsdk" | "gazebo" | "stale" | "init";
export type DroneStatus = "flying" | "charging" | "idle" | "landed";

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
  status: DroneStatus;
  battery: number;
  mav_age_ms: number | null;
  gz_age_ms: number | null;
}

export interface FleetFrame {
  type: "fleet";
  ts: number;
  drones: DroneFrame[];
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
  /** Unique name matching the SDF model name */
  name: string;
  /** World-frame centre X (east) */
  cx: number;
  /** World-frame centre Y (north) */
  cy: number;
  /** Road length in metres (long axis) */
  length: number;
  /** Road width in metres (short axis) */
  width: number;
  /** Yaw in radians: 0 = E-W, π/2 = N-S */
  yaw: number;
}

export interface MapData {
  building_models: Building[];
  survivor_models: Survivor[];
  target_buildings: TargetBuilding[];
  roads?: RoadSegment[];
}

type FrameHandler = (frame: FleetFrame) => void;
type StatusHandler = (status: "connecting" | "open" | "closed") => void;

export class TelemetryClient {
  private url: string;
  private ws: WebSocket | null = null;
  private onFrame: FrameHandler;
  private onStatus: StatusHandler;
  private backoffMs = 500;
  private stopped = false;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;

  constructor(url: string, onFrame: FrameHandler, onStatus: StatusHandler) {
    this.url = url;
    this.onFrame = onFrame;
    this.onStatus = onStatus;
  }

  start() {
    this.stopped = false;
    this.connect();
  }

  stop() {
    this.stopped = true;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.ws?.close();
    this.ws = null;
  }

  private connect() {
    this.onStatus("connecting");
    const ws = new WebSocket(this.url);
    this.ws = ws;
    ws.onopen = () => {
      this.backoffMs = 500;
      this.onStatus("open");
    };
    ws.onmessage = (ev) => {
      try {
        const frame = JSON.parse(ev.data) as FleetFrame;
        if (frame?.type === "fleet") this.onFrame(frame);
      } catch {
        // ignore malformed frames
      }
    };
    ws.onclose = () => {
      this.onStatus("closed");
      if (this.stopped) return;
      this.reconnectTimer = setTimeout(() => this.connect(), this.backoffMs);
      this.backoffMs = Math.min(this.backoffMs * 2, 5000);
    };
    ws.onerror = () => {
      ws.close();
    };
  }
}
