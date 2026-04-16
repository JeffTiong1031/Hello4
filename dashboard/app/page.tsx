"use client";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import LiveMap, { type LayerToggles } from "@/components/LiveMap";
import StatusPanel from "@/components/StatusPanel";
import { TelemetryClient, type FleetFrame, type MapData, type TargetBuilding } from "@/lib/telemetry";

const BACKEND_HTTP = process.env.NEXT_PUBLIC_BACKEND_HTTP || "http://127.0.0.1:8765";
const BACKEND_WS = process.env.NEXT_PUBLIC_BACKEND_WS || "ws://127.0.0.1:8765/ws/telemetry";

const EMPTY_MAP: MapData = { building_models: [], survivor_models: [], target_buildings: [] };

// Each survivor should keep only its single nearest target building. The
// source JSON can list multiple targets pointing at the same survivor, so
// we reduce to the minimum distance per survivor before rendering.
function dedupeTargetsPerSurvivor(data: MapData): MapData {
  const best = new Map<string, TargetBuilding>();
  const orphans: TargetBuilding[] = [];
  for (const t of data.target_buildings || []) {
    const key = t.nearest_survivor_name;
    if (!key) {
      orphans.push(t);
      continue;
    }
    const cur = best.get(key);
    const td = t.distance_xy_m ?? Number.POSITIVE_INFINITY;
    const cd = cur?.distance_xy_m ?? Number.POSITIVE_INFINITY;
    if (!cur || td < cd) best.set(key, t);
  }
  return { ...data, target_buildings: [...best.values(), ...orphans] };
}

export default function Page() {
  const [mapData, setMapData] = useState<MapData>(EMPTY_MAP);
  const [frame, setFrame] = useState<FleetFrame | null>(null);
  const prevFrameRef = useRef<FleetFrame | null>(null);
  const [wsStatus, setWsStatus] = useState<"connecting" | "open" | "closed">("connecting");
  const [latencyMs, setLatencyMs] = useState<number | null>(null);
  const [mode, setMode] = useState<"live" | "replay">("live");
  const [toggles, setToggles] = useState<LayerToggles>({
    label: true,
    heading: true,
    altitude: false,
    speed: false,
    trail: true,
    buildings: true,
    survivors: true,
    targets: true,
  });

  // Replay state
  const [replayFrames, setReplayFrames] = useState<FleetFrame[] | null>(null);
  const [replayIdx, setReplayIdx] = useState(0);
  const [replayPlaying, setReplayPlaying] = useState(false);

  // Load the map data — try the live backend first, then fall back to the
  // bundled static snapshot so the map always renders even if the backend
  // is down.
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const r = await fetch(`${BACKEND_HTTP}/map-data`, { cache: "no-store" });
        if (r.ok) {
          const d = (await r.json()) as MapData;
          if (!cancelled) setMapData(dedupeTargetsPerSurvivor(d));
          return;
        }
      } catch {
        // fall through to static fallback
      }
      try {
        const r = await fetch("/static-map.json", { cache: "no-store" });
        if (r.ok) {
          const d = (await r.json()) as MapData;
          if (!cancelled) setMapData(dedupeTargetsPerSurvivor(d));
        }
      } catch {
        if (!cancelled) setMapData(EMPTY_MAP);
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  const handleFrame = useCallback((f: FleetFrame) => {
    if (mode !== "live") return;
    prevFrameRef.current = frame;
    setFrame(f);
    const serverMs = f.ts * 1000;
    setLatencyMs(Math.max(0, Math.round(Date.now() - serverMs)));
  }, [mode, frame]);

  useEffect(() => {
    if (mode !== "live") return;
    const client = new TelemetryClient(BACKEND_WS, handleFrame, setWsStatus);
    client.start();
    return () => client.stop();
  }, [mode, handleFrame]);

  useEffect(() => {
    if (mode !== "replay" || !replayFrames || !replayPlaying) return;
    const id = setInterval(() => {
      setReplayIdx((i) => {
        const next = i + 1;
        if (next >= replayFrames.length) {
          setReplayPlaying(false);
          return replayFrames.length - 1;
        }
        return next;
      });
    }, 50);
    return () => clearInterval(id);
  }, [mode, replayFrames, replayPlaying]);

  useEffect(() => {
    if (mode !== "replay" || !replayFrames) return;
    const cur = replayFrames[replayIdx];
    prevFrameRef.current = replayIdx > 0 ? replayFrames[replayIdx - 1] : null;
    setFrame(cur);
  }, [mode, replayFrames, replayIdx]);

  const onUploadLog = async (file: File) => {
    const text = await file.text();
    const frames: FleetFrame[] = [];
    for (const line of text.split("\n")) {
      if (!line.trim()) continue;
      try {
        const f = JSON.parse(line) as FleetFrame;
        if (f.type === "fleet") frames.push(f);
      } catch {
        // skip bad lines
      }
    }
    setReplayFrames(frames);
    setReplayIdx(0);
    setReplayPlaying(false);
    setMode("replay");
  };

  const toggleBtn = (key: keyof LayerToggles, label: string) => (
    <button
      className={toggles[key] ? "active" : ""}
      onClick={() => setToggles((t) => ({ ...t, [key]: !t[key] }))}
    >
      {label}
    </button>
  );

  return (
    <main style={{ display: "grid", gridTemplateColumns: "1fr 320px", gap: 16, padding: 16, height: "100vh" }}>
      <div style={{ display: "flex", flexDirection: "column", gap: 12, minWidth: 0 }}>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <strong style={{ marginRight: 8 }}>godeye drone</strong>
          <button className={mode === "live" ? "active" : ""} onClick={() => setMode("live")}>live</button>
          <button className={mode === "replay" ? "active" : ""} onClick={() => setMode("replay")} disabled={!replayFrames}>replay</button>
          <label style={{ marginLeft: 8 }}>
            <span>load log</span>
            <input
              type="file"
              accept=".jsonl,.json,.log,.txt"
              onChange={(e) => {
                const f = e.target.files?.[0];
                if (f) void onUploadLog(f);
              }}
              style={{ fontSize: 11 }}
            />
          </label>
          <span style={{ flex: 1 }} />
          {toggleBtn("buildings", "buildings")}
          {toggleBtn("survivors", "survivors")}
          {toggleBtn("targets", "targets")}
          {toggleBtn("label", "labels")}
          {toggleBtn("heading", "heading")}
          {toggleBtn("altitude", "alt")}
          {toggleBtn("speed", "speed")}
          {toggleBtn("trail", "trail")}
        </div>

        <div style={{ flex: 1, minHeight: 0 }}>
          <LiveMap
            mapData={mapData}
            frame={frame}
            previousFrame={prevFrameRef.current}
            toggles={toggles}
          />
        </div>

        {mode === "replay" && replayFrames && (
          <div className="panel">
            <div style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 8 }}>
              <button onClick={() => setReplayPlaying((p) => !p)}>
                {replayPlaying ? "pause" : "play"}
              </button>
              <span style={{ fontSize: 12, color: "#94a3b8" }}>
                {replayIdx + 1} / {replayFrames.length}
              </span>
            </div>
            <input
              type="range"
              min={0}
              max={replayFrames.length - 1}
              value={replayIdx}
              onChange={(e) => setReplayIdx(Number(e.target.value))}
            />
          </div>
        )}

        <div style={{ fontSize: 11, color: "#64748b" }}>
          drag to pan · wheel to zoom · backend: {BACKEND_HTTP}
        </div>
      </div>

      <StatusPanel frame={frame} wsStatus={wsStatus} latencyMs={latencyMs} mode={mode} />
    </main>
  );
}
