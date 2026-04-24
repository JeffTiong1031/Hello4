"use client";

import { useEffect } from "react";
import { useSwarmStore, type Drone, type DroneStatus } from "@/store/useSwarmStore";
import type { DroneFrame, FleetFrame, MissionState, SurvivorsState } from "@/lib/telemetry";

// Default WS URL. Override at build time with NEXT_PUBLIC_BACKEND_WS, e.g.
//   NEXT_PUBLIC_BACKEND_WS=ws://127.0.0.1:8765/ws/telemetry npm run dev
const ENV_WS_URL =
  typeof process !== "undefined" ? process.env.NEXT_PUBLIC_BACKEND_WS : undefined;
const DEFAULT_WS_URL = ENV_WS_URL && ENV_WS_URL.length > 0
  ? ENV_WS_URL
  : "ws://127.0.0.1:8765/ws/telemetry";

const INITIAL_BACKOFF_MS = 500;
const MAX_BACKOFF_MS = 5000;

// Enable verbose telemetry logging by setting NEXT_PUBLIC_TELEMETRY_DEBUG=1
// at build time. First frame is always logged so operators can tell at a
// glance whether the feed is actually flowing.
const DEBUG =
  typeof process !== "undefined" &&
  process.env.NEXT_PUBLIC_TELEMETRY_DEBUG === "1";

function toDroneUpdate(d: DroneFrame): Partial<Drone> & { id: string; name?: string } {
  const out: Partial<Drone> & { id: string; name?: string } = {
    id: d.id ?? d.name,
    name: d.name,
    x: d.x,
    y: d.y,
    z: d.z,
    heading: d.heading,
    speed: d.speed,
    battery: d.battery,
    status: d.status as DroneStatus,
  };
  if (typeof d.survivors_found === "number") {
    out.survivorsFound = d.survivors_found;
  }
  return out;
}

export function useTelemetry(url: string = DEFAULT_WS_URL) {
  useEffect(() => {
    if (typeof window === "undefined") return;

    let ws: WebSocket | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let stopped = false;
    let backoff = INITIAL_BACKOFF_MS;
    let sawFirstFrame = false;
    let malformedCount = 0;

    const updateFleet = useSwarmStore.getState().updateFleet;
    const setMissionState = useSwarmStore.getState().setMissionState;
    const applySurvivorState = useSwarmStore.getState().applySurvivorState;
    // Track the last mission payload as a stable JSON string so we only push
    // into Zustand when something actually changed — avoids re-renders for
    // every fleet frame (which arrives at STREAM_HZ).
    let lastMissionKey = "";
    // Same idea for survivor state: only push when the payload (total,
    // discovered ids, per-drone counts, updated_ts) actually changes.
    let lastSurvivorsKey = "";

    const detach = (socket: WebSocket | null) => {
      if (!socket) return;
      socket.onopen = null;
      socket.onmessage = null;
      socket.onerror = null;
      socket.onclose = null;
    };

    const scheduleReconnect = () => {
      if (stopped) return;
      reconnectTimer = setTimeout(connect, backoff);
      backoff = Math.min(backoff * 2, MAX_BACKOFF_MS);
    };

    const connect = () => {
      if (stopped) return;
      let socket: WebSocket;
      try {
        socket = new WebSocket(url);
      } catch (err) {
        if (DEBUG) console.warn("[telemetry] WebSocket ctor failed", err);
        scheduleReconnect();
        return;
      }
      ws = socket;

      socket.onopen = () => {
        backoff = INITIAL_BACKOFF_MS;
        if (DEBUG) console.info(`[telemetry] connected ${url}`);
      };

      socket.onmessage = (ev) => {
        let frame: FleetFrame;
        try {
          frame = JSON.parse(ev.data) as FleetFrame;
        } catch {
          malformedCount += 1;
          if (DEBUG && malformedCount <= 5) {
            console.warn("[telemetry] dropped malformed frame", ev.data);
          }
          return;
        }
        if (!frame || frame.type !== "fleet" || !Array.isArray(frame.drones)) {
          malformedCount += 1;
          if (DEBUG && malformedCount <= 5) {
            console.warn("[telemetry] dropped non-fleet frame", frame);
          }
          return;
        }
        if (!sawFirstFrame) {
          sawFirstFrame = true;
          console.info(
            `[telemetry] first fleet frame received: ${frame.drones.length} drones`,
          );
        }
        updateFleet(frame.drones.map(toDroneUpdate));

        // Mission UI flags piggy-back on every fleet frame. Only push to the
        // store when the payload actually changes; otherwise we'd thrash the
        // overlay state on every tick.
        const mission: MissionState | undefined = frame.mission;
        if (mission && typeof mission === "object") {
          const overrides = mission.drone_status_overrides;
          // Serialize overrides into the dedupe key so a DAMAGED badge
          // appearing / clearing actually triggers a store push. Sort
          // the drone ids for stability across JSON key ordering.
          let overridesKey = "";
          if (overrides && typeof overrides === "object") {
            const ids = Object.keys(overrides).sort();
            overridesKey = ids
              .map((id) => {
                const o = overrides[id] ?? {};
                return `${id}:${o.damaged ? 1 : 0}:${o.label ?? ""}:${o.image ?? ""}`;
              })
              .join(",");
          }
          const key =
            `${mission.disable_scan_overlay === true ? 1 : 0}` +
            `|${mission.source ?? ""}` +
            `|${overridesKey}`;
          if (key !== lastMissionKey) {
            lastMissionKey = key;
            setMissionState({
              disableScanOverlay: mission.disable_scan_overlay === true,
              source: mission.source,
              ts: mission.ts,
              droneStatusOverrides:
                overrides && typeof overrides === "object" ? overrides : {},
            });
          }
        }

        // Survivor discovery state. Updated_ts is monotonic per write so
        // it's a cheap change-detector; fall back to a shape hash when the
        // backend omits it (older payloads).
        const survivors: SurvivorsState | undefined = frame.survivors;
        if (survivors && typeof survivors === "object") {
          const sig = survivors.updated_ts != null
            ? `u:${survivors.updated_ts}`
            : `t:${survivors.total}|i:${(survivors.discovered_ids ?? []).length}`;
          if (sig !== lastSurvivorsKey) {
            lastSurvivorsKey = sig;
            applySurvivorState({
              total: survivors.total,
              discoveredIds: survivors.discovered_ids,
              perDrone: survivors.per_drone,
              discovered: survivors.discovered,
            });
          }
        }
      };

      socket.onerror = () => {
        // Let onclose handle the reconnect; errors don't always fire close.
        try { socket.close(); } catch {}
      };

      socket.onclose = () => {
        detach(socket);
        if (ws === socket) ws = null;
        if (stopped) return;
        if (DEBUG) console.warn(`[telemetry] closed — reconnect in ${backoff}ms`);
        scheduleReconnect();
      };
    };

    connect();

    return () => {
      stopped = true;
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      const prev = ws;
      ws = null;
      if (prev) {
        detach(prev);
        try { prev.close(); } catch {}
      }
    };
  }, [url]);
}
