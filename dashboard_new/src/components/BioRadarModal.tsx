"use client";
import { useEffect, useMemo, useRef } from "react";

interface Props {
  survivorId: string;
  survivorX: number;
  survivorY: number;
  onClose: () => void;
}

interface Reading {
  respirationBpm: number;
  heartRateBpm: number;
  hrv: "Low Stress" | "Moderate Stress" | "High Stress";
  confidence: "Low" | "Moderate" | "High";
  signalDurationSec: number;
}

// Per-survivor synthetic readings. Deterministic so the same survivor always
// shows the same card, but varied enough that each feels distinct.
const READINGS: Record<string, Reading> = {
  survivor_model_12: { respirationBpm: 19, heartRateBpm: 104, hrv: "High Stress", confidence: "High", signalDurationSec: 135 },
  survivor_model_13: { respirationBpm: 22, heartRateBpm: 112, hrv: "High Stress", confidence: "Moderate", signalDurationSec: 92 },
  survivor_model_14: { respirationBpm: 12, heartRateBpm: 74, hrv: "Low Stress", confidence: "High", signalDurationSec: 144 },
  survivor_model_15: { respirationBpm: 16, heartRateBpm: 88, hrv: "Moderate Stress", confidence: "High", signalDurationSec: 127 },
  survivor_model_16: { respirationBpm: 21, heartRateBpm: 99, hrv: "High Stress", confidence: "Moderate", signalDurationSec: 108 },
  survivor_model_17: { respirationBpm: 17, heartRateBpm: 93, hrv: "High Stress", confidence: "High", signalDurationSec: 121 },
  survivor_model_18: { respirationBpm: 15, heartRateBpm: 79, hrv: "Low Stress", confidence: "High", signalDurationSec: 156 },
  survivor_model_19: { respirationBpm: 20, heartRateBpm: 101, hrv: "High Stress", confidence: "Moderate", signalDurationSec: 96 },
};

const DEFAULT_READING: Reading = { respirationBpm: 17, heartRateBpm: 93, hrv: "High Stress", confidence: "High", signalDurationSec: 120 };

// World convention: +X east, +Y north (see SPAWN_POSES in LiveMap — NW is at
// x<0, y>0; SE is at x>0, y<0). The SW zone origin sits near the SW spawn
// pad so everything stays inside the base-bounded region.
function quadrantZone(x: number, y: number): "NW" | "NE" | "SW" | "SE" {
  // Center of the base-bounded area from LiveMap's SCAN_BOUNDARY.
  const cx = (-35 + 150) / 2;
  const cy = (-100 + 85) / 2;
  const north = y >= cy;
  const east = x >= cx;
  if (north && east) return "NE";
  if (north && !east) return "NW";
  if (!north && east) return "SE";
  return "SW";
}

export default function BioRadarModal({ survivorId, survivorX, survivorY, onClose }: Props) {
  const reading = READINGS[survivorId] ?? DEFAULT_READING;
  const zone = quadrantZone(survivorX, survivorY);
  const cardRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  const waveformPath = useMemo(() => buildWaveformPath(reading, 480, 110), [reading]);
  const fftPath = useMemo(() => buildFftPath(reading, 480, 110), [reading]);
  const respirationHz = (reading.respirationBpm / 60).toFixed(2);
  const heartHz = (reading.heartRateBpm / 60).toFixed(2);

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`Bio-Radar Scan Results for ${survivorId}`}
      onPointerDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(15, 23, 42, 0.35)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        zIndex: 200,
        padding: 16,
      }}
    >
      <div
        ref={cardRef}
        style={{
          width: "min(960px, 100%)",
          background: "linear-gradient(180deg, #ffffff 0%, #eff6ff 100%)",
          color: "#0f172a",
          border: "1px solid #bfdbfe",
          borderRadius: 10,
          boxShadow: "0 20px 50px rgba(30, 58, 138, 0.18)",
          fontFamily: "ui-sans-serif, sans-serif",
          overflow: "hidden",
          position: "relative",
        }}
        onPointerDown={(e) => e.stopPropagation()}
      >
        <TopBar zone={zone} confidence={reading.confidence} survivorId={survivorId} onClose={onClose} />

        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 1, background: "#bfdbfe" }}>
          <Panel title="TIME-DOMAIN WAVEFORM (Displacement vs. Time)">
            <WaveformChart path={waveformPath} width={480} height={110} />
          </Panel>
          <Panel title="VITAL SIGN FFT SPECTRUM (Amplitude vs. Frequency)">
            <FftChart path={fftPath} width={480} height={110} respirationHz={respirationHz} heartHz={heartHz} />
          </Panel>
        </div>

        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 1, background: "#bfdbfe" }}>
          <Panel title="SIGNAL QUALITY & TREND ASSESSMENT">
            <AssessmentBlock reading={reading} />
          </Panel>
          <Panel title="VITAL SIGNS SUMMARY (NUMERIC)">
            <VitalsBlock reading={reading} />
          </Panel>
        </div>
      </div>
    </div>
  );
}

function TopBar({
  zone,
  confidence,
  survivorId,
  onClose,
}: {
  zone: "NW" | "NE" | "SW" | "SE";
  confidence: "Low" | "Moderate" | "High";
  survivorId: string;
  onClose: () => void;
}) {
  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: "1fr auto 1fr auto",
        alignItems: "center",
        gap: 12,
        padding: "10px 14px",
        background: "#dbeafe",
        borderBottom: "1px solid #bfdbfe",
      }}
    >
      <div>
        <div style={{ fontSize: 10, color: "#15803d", letterSpacing: 1, fontWeight: 700 }}>PRESENCE: LIFE DETECTED</div>
        <div style={{ fontSize: 13, color: "#0f172a", fontWeight: 600 }}>
          ({confidence} Confidence) · {survivorId}
        </div>
      </div>
      <div style={{ width: 1, height: 28, background: "#bfdbfe" }} />
      <div>
        <div style={{ fontSize: 10, color: "#b45309", letterSpacing: 1, fontWeight: 700 }}>ZONE</div>
        <div style={{ fontSize: 13, color: "#0f172a", fontWeight: 600 }}>SEISMIC ZONE {zone}</div>
      </div>
      <button
        onClick={onClose}
        aria-label="Close Bio-Radar scan"
        style={{
          background: "#ffffff",
          border: "1px solid #bfdbfe",
          color: "#0f172a",
          cursor: "pointer",
          fontSize: 18,
          lineHeight: 1,
          width: 28,
          height: 28,
          borderRadius: 6,
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        ×
      </button>
    </div>
  );
}

function Panel({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div style={{ background: "#ffffff", padding: 12 }}>
      <div style={{ fontSize: 10, color: "#1d4ed8", letterSpacing: 1, fontWeight: 700, marginBottom: 6 }}>{title}</div>
      {children}
    </div>
  );
}

function WaveformChart({ path, width, height }: { path: string; width: number; height: number }) {
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width="100%" height={height} preserveAspectRatio="none">
      <rect x={0} y={0} width={width} height={height} fill="#f8fafc" />
      <GridLines width={width} height={height} cols={8} rows={4} />
      <path d={path} fill="none" stroke="#2563eb" strokeWidth={1.3} />
      <text x={width - 6} y={14} fontSize={10} fill="#475569" textAnchor="end" fontFamily="ui-monospace, monospace">
        Respiration Wave
      </text>
      <text x={width - 6} y={height - 6} fontSize={10} fill="#475569" textAnchor="end" fontFamily="ui-monospace, monospace">
        Heart Micro-motion
      </text>
    </svg>
  );
}

function FftChart({
  path,
  width,
  height,
  respirationHz,
  heartHz,
}: {
  path: string;
  width: number;
  height: number;
  respirationHz: string;
  heartHz: string;
}) {
  const respX = (parseFloat(respirationHz) / 2.5) * width;
  const heartX = (parseFloat(heartHz) / 2.5) * width;
  return (
    <svg viewBox={`0 0 ${width} ${height}`} width="100%" height={height} preserveAspectRatio="none">
      <rect x={0} y={0} width={width} height={height} fill="#f8fafc" />
      <GridLines width={width} height={height} cols={5} rows={4} />
      <path d={path} fill="none" stroke="#0891b2" strokeWidth={1.3} />
      <circle cx={respX} cy={height * 0.35} r={3} fill="#2563eb" />
      <text x={respX + 6} y={height * 0.33} fontSize={10} fill="#1d4ed8" fontFamily="ui-monospace, monospace">
        Breathing Peak: {respirationHz} Hz
      </text>
      <circle cx={heartX} cy={height * 0.55} r={3} fill="#dc2626" />
      <text x={heartX + 6} y={height * 0.58} fontSize={10} fill="#b91c1c" fontFamily="ui-monospace, monospace">
        Heart Rate Peak: {heartHz} Hz
      </text>
    </svg>
  );
}

function GridLines({ width, height, cols, rows }: { width: number; height: number; cols: number; rows: number }) {
  const lines: React.ReactElement[] = [];
  for (let i = 1; i < cols; i++) {
    const x = (i / cols) * width;
    lines.push(<line key={`v${i}`} x1={x} y1={0} x2={x} y2={height} stroke="#e2e8f0" strokeWidth={0.5} />);
  }
  for (let i = 1; i < rows; i++) {
    const y = (i / rows) * height;
    lines.push(<line key={`h${i}`} x1={0} y1={y} x2={width} y2={y} stroke="#e2e8f0" strokeWidth={0.5} />);
  }
  return <g>{lines}</g>;
}

function AssessmentBlock({ reading }: { reading: Reading }) {
  const survival = reading.confidence === "High" ? "High Survival Probability" : "Moderate Survival Probability";
  return (
    <div style={{ fontSize: 11, color: "#1e293b", lineHeight: 1.6 }}>
      <Line label="Signal Quality" value={`Excellent (>${reading.signalDurationSec}s)`} />
      <Line label="Buried Subject Context" value="Confirmed" />
      <Line label="Micro-vibration Signature" value="Clear" />
      <Line label="Heart Rate Trend" value="Stable" />
      <Line label="Respiration Trend" value="Stable" />
      <Line label="Assessment" value={`Critically Buried, ${survival}`} />
    </div>
  );
}

function VitalsBlock({ reading }: { reading: Reading }) {
  const hrvColor =
    reading.hrv === "High Stress" ? "#dc2626" : reading.hrv === "Moderate Stress" ? "#b45309" : "#15803d";
  return (
    <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
      <Metric label="RESPIRATION" value={`${reading.respirationBpm}`} unit="Breaths/min (RPM)" color="#2563eb" />
      <Metric label="HEART RATE" value={`${reading.heartRateBpm}`} unit="Beats/min (BPM)" color="#dc2626" />
      <div style={{ gridColumn: "1 / -1" }}>
        <Metric label="HRV" value={reading.hrv} unit="" color={hrvColor} inline />
      </div>
    </div>
  );
}

function Line({ label, value }: { label: string; value: string }) {
  return (
    <div style={{ display: "flex", justifyContent: "space-between", gap: 12 }}>
      <span style={{ color: "#64748b" }}>{label}:</span>
      <span style={{ color: "#0f172a" }}>{value}</span>
    </div>
  );
}

function Metric({
  label,
  value,
  unit,
  color,
  inline = false,
}: {
  label: string;
  value: string;
  unit: string;
  color: string;
  inline?: boolean;
}) {
  return (
    <div
      style={{
        background: "#f8fafc",
        border: "1px solid #bfdbfe",
        borderRadius: 6,
        padding: "8px 10px",
        display: inline ? "flex" : "block",
        alignItems: inline ? "center" : undefined,
        justifyContent: inline ? "space-between" : undefined,
      }}
    >
      <div style={{ fontSize: 10, color: "#64748b", letterSpacing: 0.8 }}>{label}</div>
      <div style={{ fontSize: inline ? 14 : 22, color, fontWeight: 700, fontFamily: "ui-monospace, monospace" }}>
        {value} {unit && <span style={{ fontSize: 10, color: "#64748b", fontWeight: 500 }}>{unit}</span>}
      </div>
    </div>
  );
}

function buildWaveformPath(reading: Reading, width: number, height: number): string {
  const samples = 240;
  const midY = height / 2;
  const respAmp = height * 0.28;
  const heartAmp = height * 0.08;
  const respFreq = reading.respirationBpm / 60;
  const heartFreq = reading.heartRateBpm / 60;
  const pts: string[] = [];
  for (let i = 0; i <= samples; i++) {
    const t = (i / samples) * 8;
    const y =
      midY +
      Math.sin(t * respFreq * 2 * Math.PI) * respAmp +
      Math.sin(t * heartFreq * 2 * Math.PI) * heartAmp +
      (pseudoNoise(i, reading.heartRateBpm) - 0.5) * (height * 0.06);
    const x = (i / samples) * width;
    pts.push(`${i === 0 ? "M" : "L"} ${x.toFixed(1)} ${y.toFixed(1)}`);
  }
  return pts.join(" ");
}

function buildFftPath(reading: Reading, width: number, height: number): string {
  const samples = 180;
  const respHz = reading.respirationBpm / 60;
  const heartHz = reading.heartRateBpm / 60;
  const maxHz = 2.5;
  const pts: string[] = [];
  for (let i = 0; i <= samples; i++) {
    const hz = (i / samples) * maxHz;
    const base = 4 + pseudoNoise(i, reading.respirationBpm) * 6;
    const respPeak = gauss(hz, respHz, 0.08) * height * 0.55;
    const heartPeak = gauss(hz, heartHz, 0.1) * height * 0.4;
    const y = height - (base + respPeak + heartPeak);
    const x = (i / samples) * width;
    pts.push(`${i === 0 ? "M" : "L"} ${x.toFixed(1)} ${Math.max(0, Math.min(height, y)).toFixed(1)}`);
  }
  return pts.join(" ");
}

function gauss(x: number, mu: number, sigma: number): number {
  const d = (x - mu) / sigma;
  return Math.exp(-0.5 * d * d);
}

function pseudoNoise(i: number, seed: number): number {
  const n = Math.sin(i * 12.9898 + seed * 78.233) * 43758.5453;
  return n - Math.floor(n);
}

export const BIO_RADAR_SURVIVOR_IDS: ReadonlySet<string> = new Set([
  "survivor_model_12",
  "survivor_model_13",
  "survivor_model_14",
  "survivor_model_15",
  "survivor_model_16",
  "survivor_model_17",
  "survivor_model_18",
  "survivor_model_19",
]);
