"use client";
import type { FleetFrame } from "@/lib/telemetry";

interface Props {
  frame: FleetFrame | null;
  wsStatus: "connecting" | "open" | "closed";
  latencyMs: number | null;
  mode: "live" | "replay";
}

export default function StatusPanel({ frame, wsStatus, latencyMs, mode }: Props) {
  return (
    <div className="panel" style={{ minWidth: 280 }}>
      <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
        <strong>Fleet</strong>
        <span className={`pill ${wsStatus === "open" ? "mavsdk" : "stale"}`}>{mode}: {wsStatus}</span>
      </div>
      <div style={{ fontSize: 12, color: "#94a3b8", marginBottom: 8 }}>
        latency: {latencyMs != null ? `${latencyMs} ms` : "—"}
      </div>
      <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        {(frame?.drones ?? []).map((d) => (
          <div key={d.id} style={{ borderTop: "1px solid #334155", paddingTop: 6 }}>
            <div style={{ display: "flex", justifyContent: "space-between" }}>
              <strong>{d.name}</strong>
              <span className={`pill ${d.source}`}>{d.source}</span>
            </div>
            <div style={{ fontSize: 11, color: "#cbd5e1" }}>
              x {d.x.toFixed(2)}  y {d.y.toFixed(2)}  z {d.z.toFixed(2)}
            </div>
            <div style={{ fontSize: 11, color: "#cbd5e1" }}>
              hdg {d.heading.toFixed(1)}°  spd {d.speed.toFixed(2)} m/s
            </div>
          </div>
        ))}
        {(!frame || frame.drones.length === 0) && (
          <div style={{ fontSize: 12, color: "#64748b" }}>waiting for telemetry...</div>
        )}
      </div>
    </div>
  );
}
