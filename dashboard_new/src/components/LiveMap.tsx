"use client";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  CATEGORY_COLORS,
  classifyBuilding,
  type BuildingFootprint,
} from "@/lib/buildings";
import type { MapData, TargetBuilding } from "@/lib/telemetry";
import { useSwarmStore, type Drone, type DroneStatus, type ScanRevealCell, type Survivor } from "@/store/useSwarmStore";

// ── Interactive entity model ────────────────────────────────────────────
// Unified, typed view over every clickable thing on the map. Built once
// per render via useMemo so hit-testing (called on every pointer move)
// stays cheap. World coords are stored so screen positions can be derived
// against the current pan/zoom transform without re-deriving the source
// data structures.
type EntityKind = "drone" | "charging" | "building" | "survivor" | "target";

interface DroneEntity { kind: "drone"; id: string; wx: number; wy: number; data: Drone; }
interface ChargingEntity { kind: "charging"; id: string; wx: number; wy: number; data: BuildingFootprint; }
interface BuildingEntity { kind: "building"; id: string; wx: number; wy: number; data: BuildingFootprint; }
interface SurvivorEntity { kind: "survivor"; id: string; wx: number; wy: number; data: Survivor; }
interface TargetEntity { kind: "target"; id: string; wx: number; wy: number; data: TargetBuilding; }
type Entity = DroneEntity | ChargingEntity | BuildingEntity | SurvivorEntity | TargetEntity;

function entityKey(e: Entity): string {
  return `${e.kind}:${e.id}`;
}

// Pixel threshold (in viewBox units) for circular hit-tests; rectangles
// (charging/building) hit-test against their projected bounds.
const HIT_RADIUS_VB: Record<EntityKind, number> = {
  drone: 28,
  target: 22,
  // Match the visible pulse footprint (animates r=14..22 in viewBox units)
  // so hovering anywhere on the marker selects the survivor — important
  // when the survivor sits inside a building footprint.
  survivor: 24,
  charging: 0,
  building: 0,
};

// Lower priority value wins. Drones and targets win against overlapping
// building rects so a drone parked over a charging pad stays selectable.
const HIT_PRIORITY: Record<EntityKind, number> = {
  drone: 1,
  target: 2,
  survivor: 3,
  charging: 4,
  building: 5,
};

// pointermove distance in CSS pixels above which a press is treated as a
// drag rather than a click. Tuned to feel right with a trackpad and mouse.
const CLICK_MOVE_THRESH_PX = 5;

const VIEW_W = 1600;
const VIEW_H = 1000;
const TRAIL_LEN = 120;

// ── Scan-cover overlay tunables ─────────────────────────────────────────
// SCAN_CELL_M: world-space grid cell size for coalescing reveal points.
//   A drone moving inside the same cell does not produce a new SVG node.
// SCAN_REVEAL_R_M: world-space radius of each reveal hole.
// SCAN_BASE_REVEAL_R_M: larger persistent reveal at each spawn pad so the
//   pad and any docked drone are always visible.
// SCAN_DRONE_REVEAL_R_M: persistent reveal that follows each live drone so
//   the glyph is never visually obstructed.
// SCAN_FADE_MS: fade-in duration of each new reveal cell. The cover does
//   not pop instantly; it dissolves around the path.
// The reveal-cell hard cap (SCAN_MAX_REVEAL_CELLS) lives in useSwarmStore
// because reveal state is persisted there, not in this component.
const SCAN_CELL_M = 6;
const SCAN_REVEAL_R_M = 9;
const SCAN_BASE_REVEAL_R_M = 18;
const SCAN_DRONE_REVEAL_R_M = 12;
const SCAN_FADE_MS = 600;

// Base-bounded scan-cover rectangle. The four charging-pad spawn poses form
// the corners; the overlay only covers ground inside this rectangle, so the
// cover moves and scales with the world on pan/zoom. Kept in world units.
const SCAN_BOUNDARY = {
  minX: -35,
  maxX: 150,
  minY: -100,
  maxY: 85,
} as const;

// Colors re-used from the base map layer so the scan-cover redraw matches
// exactly: the grid stroke, the origin-axis stroke, and the ground gradient
// (referenced via `url(#ground)` — same gradient, pinned to user space).
const GRID_STROKE = "rgba(147, 197, 253, 0.4)";
const AXIS_STROKE = "rgba(96, 165, 250, 0.6)";
const DRONE_COLORS: Record<string, string> = {
  drone_nw: "#f97316",
  drone_ne: "#22d3ee",
  drone_se: "#a855f7",
  drone_sw: "#eab308",
};

const SPAWN_POSES: Array<{ id: string; x: number; y: number }> = [
  { id: "drone_nw", x: -35, y: 85 },
  { id: "drone_ne", x: 150, y: 85 },
  { id: "drone_se", x: 150, y: -100 },
  { id: "drone_sw", x: -35, y: -100 },
];

interface Transform {
  scale: number;
  tx: number;
  ty: number;
}

function worldToScreen(x: number, y: number, t: Transform) {
  return { sx: x * t.scale + t.tx, sy: -y * t.scale + t.ty };
}

function screenToWorld(sx: number, sy: number, t: Transform) {
  return { x: (sx - t.tx) / t.scale, y: -(sy - t.ty) / t.scale };
}

function pickGridStep(pxPerMeter: number): number {
  const targetPx = 80;
  const steps = [1, 2, 5, 10, 20, 50, 100, 200, 500];
  for (const s of steps) {
    if (s * pxPerMeter >= targetPx) return s;
  }
  return 1000;
}

const EMPTY_MAP: MapData = { building_models: [], survivor_models: [], target_buildings: [] };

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

export interface LayerToggles {
  label: boolean;
  heading: boolean;
  altitude: boolean;
  speed: boolean;
  trail: boolean;
  buildings: boolean;
  survivors: boolean;
  targets: boolean;
}

const DEFAULT_TOGGLES: LayerToggles = {
  label: true,
  heading: true,
  altitude: false,
  speed: false,
  trail: true,
  buildings: true,
  survivors: true,
  targets: true,
};

interface Props {
  toggles?: Partial<LayerToggles>;
  focusedDroneId?: string;
}

export default function LiveMap({ toggles: togglesOverride, focusedDroneId }: Props) {
  const toggles: LayerToggles = { ...DEFAULT_TOGGLES, ...(togglesOverride ?? {}) };

  const drones = useSwarmStore((s) => s.drones);
  const scanOverlayEnabled = useSwarmStore((s) => s.scanOverlayEnabled);
  const revealCells = useSwarmStore((s) => s.scanRevealCells);
  const appendScanReveals = useSwarmStore((s) => s.appendScanReveals);
  const survivors = useSwarmStore((s) => s.survivors);
  const initSurvivors = useSwarmStore((s) => s.initSurvivors);

  const svgRef = useRef<SVGSVGElement | null>(null);
  const wrapperRef = useRef<HTMLDivElement | null>(null);
  const popupRef = useRef<HTMLDivElement | null>(null);
  const [transform, setTransform] = useState<Transform>({ scale: 4, tx: VIEW_W / 2, ty: VIEW_H / 2 });
  const [hoverWorld, setHoverWorld] = useState<{ x: number; y: number } | null>(null);
  const [hoveredEntity, setHoveredEntity] = useState<Entity | null>(null);
  const [selectedEntity, setSelectedEntity] = useState<Entity | null>(null);
  // Tracks the active pointer: where it went down, where it has moved, the
  // map translation when the press began, and whether the cumulative motion
  // has crossed the drag threshold. Lives in a ref so updates don't trigger
  // a render on every pointermove.
  const dragRef = useRef<{
    startX: number;
    startY: number;
    tx: number;
    ty: number;
    moved: boolean;
  } | null>(null);

  const [mapData, setMapData] = useState<MapData>(EMPTY_MAP);
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const r = await fetch("/static-map.json", { cache: "no-store" });
        if (r.ok) {
          const d = (await r.json()) as MapData;
          if (!cancelled) setMapData(dedupeTargetsPerSurvivor(d));
        }
      } catch {
        if (!cancelled) setMapData(EMPTY_MAP);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const footprints: BuildingFootprint[] = useMemo(
    () => (mapData.building_models || []).map(classifyBuilding),
    [mapData],
  );

  // Seed the store's survivor roster from the static map so the discovery
  // payload has something to mark. Idempotent: `initSurvivors` is a no-op when
  // the roster hasn't changed and preserves any existing `discovered` flags.
  useEffect(() => {
    const list = (mapData.survivor_models || []).map((s) => ({
      id: s.name,
      x: s.coordinates[0],
      y: s.coordinates[1],
    }));
    if (list.length === 0) return;
    initSurvivors(list);
  }, [mapData, initSurvivors]);

  // Fit view to content on first render once map data is available.
  const didFit = useRef(false);
  useEffect(() => {
    if (didFit.current || footprints.length === 0) return;
    const xs: number[] = [];
    const ys: number[] = [];
    for (const f of footprints) {
      xs.push(f.x);
      ys.push(f.y);
    }
    for (const s of mapData.survivor_models || []) {
      xs.push(s.coordinates[0]);
      ys.push(s.coordinates[1]);
    }
    if (xs.length === 0) return;
    const minX = Math.min(...xs) - 20;
    const maxX = Math.max(...xs) + 20;
    const minY = Math.min(...ys) - 20;
    const maxY = Math.max(...ys) + 20;
    const spanX = maxX - minX || 1;
    const spanY = maxY - minY || 1;
    const scale = Math.min(VIEW_W / spanX, VIEW_H / spanY) * 0.9;
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;
    setTransform({
      scale,
      tx: VIEW_W / 2 - cx * scale,
      ty: VIEW_H / 2 + cy * scale,
    });
    didFit.current = true;
  }, [footprints, mapData]);

  // When focused on a single drone, keep the view centered on it.
  useEffect(() => {
    if (!focusedDroneId) return;
    const d = drones.find((x) => x.id === focusedDroneId);
    if (!d) return;
    setTransform((prev) => ({
      scale: Math.max(prev.scale, 6),
      tx: VIEW_W / 2 - d.x * Math.max(prev.scale, 6),
      ty: VIEW_H / 2 + d.y * Math.max(prev.scale, 6),
    }));
    // Only recenter on focus change, not every drone update, so interactions stay smooth.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focusedDroneId]);

  // Trail buffer per drone keyed by id. Only record for drones that have
  // received telemetry — otherwise we'd draw a trail anchored at the placeholder
  // spawn pose.
  const trailRef = useRef<Map<string, Array<{ x: number; y: number }>>>(new Map());
  useEffect(() => {
    const trails = trailRef.current;
    for (const d of drones) {
      if (!d.hasTelemetry) continue;
      let arr = trails.get(d.id);
      if (!arr) {
        arr = [];
        trails.set(d.id, arr);
      }
      const last = arr[arr.length - 1];
      if (!last || Math.hypot(last.x - d.x, last.y - d.y) > 0.05) {
        arr.push({ x: d.x, y: d.y });
      }
      if (arr.length > TRAIL_LEN) arr.splice(0, arr.length - TRAIL_LEN);
    }
  }, [drones]);

  // Persistent reveal trail for the scan-cover overlay lives in the Zustand
  // store so it survives LiveMap remounts (e.g. layout changes, panel
  // navigation). Here we only compute new cells from incoming telemetry and
  // append them; dedup and the FIFO cap happen inside the store action.
  useEffect(() => {
    if (!scanOverlayEnabled) return;
    const additions: ScanRevealCell[] = [];
    for (const d of drones) {
      if (!d.hasTelemetry) continue;
      const cx = Math.round(d.x / SCAN_CELL_M);
      const cy = Math.round(d.y / SCAN_CELL_M);
      additions.push({ key: `${cx},${cy}`, wx: cx * SCAN_CELL_M, wy: cy * SCAN_CELL_M });
    }
    if (additions.length === 0) return;
    appendScanReveals(additions);
  }, [drones, scanOverlayEnabled, appendScanReveals]);

  // Unified entity list. Recomputed only when source data or relevant
  // toggles change, so pointermove hit-tests don't pay an allocation cost.
  const showBuildings = toggles.buildings;
  const showSurvivors = toggles.survivors;
  const showTargets = toggles.targets;
  const targetBuildings = mapData.target_buildings;
  const entities = useMemo<Entity[]>(() => {
    const list: Entity[] = [];
    for (const d of drones) {
      list.push({ kind: "drone", id: d.id, wx: d.x, wy: d.y, data: d });
    }
    for (const f of footprints) {
      if (f.category === "charging") {
        if (showBuildings) {
          list.push({ kind: "charging", id: f.name, wx: f.x, wy: f.y, data: f });
        }
      } else if (showBuildings) {
        list.push({ kind: "building", id: f.name, wx: f.x, wy: f.y, data: f });
      }
    }
    if (showSurvivors) {
      for (const s of survivors) {
        if (!s.discovered) continue;
        list.push({ kind: "survivor", id: s.id, wx: s.x, wy: s.y, data: s });
      }
    }
    if (showTargets) {
      for (const t of targetBuildings || []) {
        list.push({
          kind: "target",
          id: t.target_name,
          wx: t.building_coordinates[0],
          wy: t.building_coordinates[1],
          data: t,
        });
      }
    }
    return list;
  }, [drones, footprints, survivors, targetBuildings, showBuildings, showSurvivors, showTargets]);

  // Resolve nearest entity at the given viewBox-space pointer position.
  // Charging/building hits use rotated rect bounds; everything else is a
  // pixel-distance check. Priority breaks ties so finer markers (drones,
  // targets) win against larger overlapping rectangles.
  const hitTest = useCallback((px: number, py: number): Entity | null => {
    let best: { ent: Entity; dist: number; priority: number } | null = null;
    for (const e of entities) {
      const { sx, sy } = worldToScreen(e.wx, e.wy, transform);
      if (e.kind === "charging" || e.kind === "building") {
        const f = e.data;
        // Tight padding so a building rect doesn't swallow a survivor pulse
        // sitting on its edge; charging pads are small enough that 1px is
        // still comfortable to click.
        const halfW = (f.width * transform.scale) / 2 + 1;
        const halfH = (f.depth * transform.scale) / 2 + 1;
        const dx = px - sx;
        const dy = py - sy;
        // SVG rotates clockwise; classifier yaw is CCW, so invert when
        // transforming the pointer into the rect's local frame.
        const a = -(-f.yaw);
        const cosA = Math.cos(a);
        const sinA = Math.sin(a);
        const lx = dx * cosA - dy * sinA;
        const ly = dx * sinA + dy * cosA;
        if (Math.abs(lx) <= halfW && Math.abs(ly) <= halfH) {
          const dist = Math.hypot(dx, dy);
          const priority = HIT_PRIORITY[e.kind];
          if (!best || priority < best.priority || (priority === best.priority && dist < best.dist)) {
            best = { ent: e, dist, priority };
          }
        }
      } else {
        const dist = Math.hypot(px - sx, py - sy);
        if (dist <= HIT_RADIUS_VB[e.kind]) {
          const priority = HIT_PRIORITY[e.kind];
          if (!best || priority < best.priority || (priority === best.priority && dist < best.dist)) {
            best = { ent: e, dist, priority };
          }
        }
      }
    }
    return best?.ent ?? null;
  }, [entities, transform]);

  const onWheel = useCallback((e: React.WheelEvent<SVGSVGElement>) => {
    e.preventDefault();
    const rect = svgRef.current?.getBoundingClientRect();
    if (!rect) return;
    const px = ((e.clientX - rect.left) / rect.width) * VIEW_W;
    const py = ((e.clientY - rect.top) / rect.height) * VIEW_H;
    const world = screenToWorld(px, py, transform);
    const factor = Math.exp(-e.deltaY * 0.0015);
    const newScale = Math.min(40, Math.max(0.3, transform.scale * factor));
    setTransform({
      scale: newScale,
      tx: px - world.x * newScale,
      ty: py + world.y * newScale,
    });
  }, [transform]);

  const onPointerDown = useCallback((e: React.PointerEvent<SVGSVGElement>) => {
    (e.currentTarget as SVGSVGElement).setPointerCapture(e.pointerId);
    dragRef.current = {
      startX: e.clientX,
      startY: e.clientY,
      tx: transform.tx,
      ty: transform.ty,
      moved: false,
    };
  }, [transform]);

  const onPointerMove = useCallback((e: React.PointerEvent<SVGSVGElement>) => {
    const rect = svgRef.current?.getBoundingClientRect();
    if (!rect) return;
    const px = ((e.clientX - rect.left) / rect.width) * VIEW_W;
    const py = ((e.clientY - rect.top) / rect.height) * VIEW_H;
    setHoverWorld(screenToWorld(px, py, transform));

    const d = dragRef.current;
    if (d) {
      const cssDx = e.clientX - d.startX;
      const cssDy = e.clientY - d.startY;
      if (!d.moved && Math.hypot(cssDx, cssDy) > CLICK_MOVE_THRESH_PX) {
        d.moved = true;
      }
      if (d.moved) {
        const dx = (cssDx / rect.width) * VIEW_W;
        const dy = (cssDy / rect.height) * VIEW_H;
        setTransform((prev) => ({ ...prev, tx: d.tx + dx, ty: d.ty + dy }));
        // While dragging, suppress entity hover so labels don't flicker.
        if (hoveredEntity) setHoveredEntity(null);
        return;
      }
    }

    const next = hitTest(px, py);
    // Reference-equality short circuit avoids a re-render every frame when
    // the cursor sits over the same entity.
    if (next !== hoveredEntity) {
      const sameKey = next && hoveredEntity && entityKey(next) === entityKey(hoveredEntity);
      if (!sameKey) setHoveredEntity(next);
    }
  }, [transform, hitTest, hoveredEntity]);

  const onPointerUp = useCallback((e: React.PointerEvent<SVGSVGElement>) => {
    const d = dragRef.current;
    dragRef.current = null;
    try {
      (e.currentTarget as SVGSVGElement).releasePointerCapture(e.pointerId);
    } catch {}
    // Drag → never a click. Click → hit-test and select (or clear).
    if (!d || d.moved) return;
    const rect = svgRef.current?.getBoundingClientRect();
    if (!rect) return;
    const px = ((e.clientX - rect.left) / rect.width) * VIEW_W;
    const py = ((e.clientY - rect.top) / rect.height) * VIEW_H;
    const hit = hitTest(px, py);
    setSelectedEntity(hit);
  }, [hitTest]);

  const onPointerLeave = useCallback(() => {
    dragRef.current = null;
    setHoverWorld(null);
    setHoveredEntity(null);
  }, []);

  // Dismiss the popup on Escape and on mousedown outside it. SVG clicks
  // already route through onPointerUp, so we only need this listener for
  // clicks that land outside the SVG entirely (sidebars, header chrome).
  useEffect(() => {
    if (!selectedEntity) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setSelectedEntity(null);
    };
    const onDocDown = (e: MouseEvent) => {
      const target = e.target as Node | null;
      if (!target) return;
      if (popupRef.current && popupRef.current.contains(target)) return;
      if (svgRef.current && svgRef.current.contains(target)) return;
      setSelectedEntity(null);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("mousedown", onDocDown);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("mousedown", onDocDown);
    };
  }, [selectedEntity]);

  const gridStep = pickGridStep(transform.scale);
  const topLeft = screenToWorld(0, 0, transform);
  const bottomRight = screenToWorld(VIEW_W, VIEW_H, transform);
  const gridMinX = Math.floor(topLeft.x / gridStep) * gridStep;
  const gridMaxX = Math.ceil(bottomRight.x / gridStep) * gridStep;
  const gridMinY = Math.floor(bottomRight.y / gridStep) * gridStep;
  const gridMaxY = Math.ceil(topLeft.y / gridStep) * gridStep;

  const survivorLookup = new Map(
    (mapData.survivor_models || []).map((s) => [s.name, s]),
  );
  // Hover gate by entity kind+id. Drones and charging bases keep their
  // always-visible labels; everything else opts in only while hovered.
  const hoveredKey = hoveredEntity ? entityKey(hoveredEntity) : null;

  // A drone is rendered as the "live" glyph once it has received at least one
  // telemetry frame. Before that it's shown as a grey placeholder at its real
  // Gazebo spawn pose (seeded by the store). This avoids the previous
  // double-render where all four drones stacked at (0,0) while also drawing
  // four spawn placeholders on top.
  const spawnLookup = new Map(SPAWN_POSES.map((p) => [p.id, p]));

  return (
    <div
      ref={wrapperRef}
      style={{
        position: "relative",
        width: "100%",
        height: "100%",
        background: "linear-gradient(180deg, #eff6ff 0%, #dbeafe 100%)",
      }}
    >
    <svg
      ref={svgRef}
      viewBox={`0 0 ${VIEW_W} ${VIEW_H}`}
      preserveAspectRatio="xMinYMid meet"
      style={{
        width: "100%",
        height: "100%",
        borderRadius: 12,
        cursor: dragRef.current?.moved
          ? "grabbing"
          : hoveredEntity
            ? "pointer"
            : "grab",
        display: "block",
        touchAction: "none",
        userSelect: "none",
      }}
      onWheel={onWheel}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onPointerLeave={onPointerLeave}
    >
      <defs>
        {/* userSpaceOnUse + absolute coords pin the gradient to the viewport
            rather than the bounding box of whatever element references it.
            That way both the full-viewport ground rect AND the scan-cover
            polygon sample from the exact same gradient, so the covered area
            is visually indistinguishable from surrounding ground. */}
        <radialGradient
          id="ground"
          cx={VIEW_W / 2}
          cy={VIEW_H / 2}
          r={VIEW_W * 0.7}
          gradientUnits="userSpaceOnUse"
        >
          <stop offset="0%" stopColor="#eff6ff" />
          <stop offset="100%" stopColor="#dbeafe" />
        </radialGradient>
        <filter id="softShadow" x="-50%" y="-50%" width="200%" height="200%">
          <feGaussianBlur in="SourceAlpha" stdDeviation="2" />
          <feOffset dx="0" dy="1" result="offsetblur" />
          <feComponentTransfer>
            <feFuncA type="linear" slope="0.5" />
          </feComponentTransfer>
          <feMerge>
            <feMergeNode />
            <feMergeNode in="SourceGraphic" />
          </feMerge>
        </filter>
        <radialGradient id="survivorPulse" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stopColor="#f87171" stopOpacity="0.9" />
          <stop offset="100%" stopColor="#f87171" stopOpacity="0" />
        </radialGradient>
      </defs>

      <rect x={0} y={0} width={VIEW_W} height={VIEW_H} fill="url(#ground)" />

      <GridLines transform={transform} gridStep={gridStep} minX={gridMinX} maxX={gridMaxX} minY={gridMinY} maxY={gridMaxY} />
      <OriginAxes transform={transform} />

      <g fill="#64748b" fontSize={10} fontFamily="ui-monospace, monospace">
        {Array.from({ length: Math.floor((gridMaxX - gridMinX) / gridStep) + 1 }).map((_, i) => {
          const wx = gridMinX + i * gridStep;
          const { sx } = worldToScreen(wx, 0, transform);
          if (sx < 20 || sx > VIEW_W - 20) return null;
          return (
            <text key={`lx${i}`} x={sx + 3} y={VIEW_H - 6}>
              {wx}m
            </text>
          );
        })}
        {Array.from({ length: Math.floor((gridMaxY - gridMinY) / gridStep) + 1 }).map((_, i) => {
          const wy = gridMinY + i * gridStep;
          const { sy } = worldToScreen(0, wy, transform);
          if (sy < 12 || sy > VIEW_H - 12) return null;
          return (
            <text key={`ly${i}`} x={6} y={sy - 3}>
              {wy}m
            </text>
          );
        })}
      </g>

      {(mapData.roads ?? []).map((r) => {
        const { sx, sy } = worldToScreen(r.cx, r.cy, transform);
        const sw = r.length * transform.scale;
        const sh = r.width * transform.scale;
        return (
          <g key={r.name} transform={`translate(${sx},${sy}) rotate(${(-r.yaw * 180) / Math.PI})`}>
            <rect
              x={-sw / 2}
              y={-sh / 2}
              width={sw}
              height={sh}
              fill="#cbd5e1"
              stroke="#94a3b8"
              strokeWidth={0.5}
              opacity={0.85}
            />
          </g>
        );
      })}

      {toggles.buildings && (
        <g filter="url(#softShadow)">
          {footprints.map((f) => {
            const { sx, sy } = worldToScreen(f.x, f.y, transform);
            const w = f.width * transform.scale;
            const h = f.depth * transform.scale;
            const colors = CATEGORY_COLORS[f.category];
            const isCharging = f.category === "charging";
            const key = `${isCharging ? "charging" : "building"}:${f.name}`;
            // Charging stations always label; other buildings only on hover.
            const labelVisible = isCharging || hoveredKey === key;
            return (
              <g key={f.name} transform={`translate(${sx}, ${sy}) rotate(${(-f.yaw * 180) / Math.PI})`}>
                <rect
                  x={-w / 2}
                  y={-h / 2}
                  width={w}
                  height={h}
                  rx={2}
                  fill={colors.fill}
                  fillOpacity={0.85}
                  stroke={colors.stroke}
                  strokeWidth={1.2}
                />
                {labelVisible && (
                  <text
                    x={0}
                    y={h / 2 + 12}
                    fontSize={10}
                    textAnchor="middle"
                    fill={isCharging ? "#0369a1" : "#334155"}
                    fontFamily="ui-sans-serif, sans-serif"
                    fontWeight={isCharging ? 700 : 400}
                  >
                    {f.name}
                  </text>
                )}
              </g>
            );
          })}
        </g>
      )}

      {/* Survivor icons: only render survivors that have been discovered by a
          drone. Undiscovered survivors stay hidden — the dashboard shouldn't
          reveal their positions before the swarm finds them. Source of truth
          is the store, kept in sync by applySurvivorState in useTelemetry. */}
      {toggles.survivors && (
        <g>
          {survivors
            .filter((s) => s.discovered)
            .map((s) => {
              const { sx, sy } = worldToScreen(s.x, s.y, transform);
              const labelVisible = hoveredKey === `survivor:${s.id}`;
              return (
                <g key={s.id}>
                  <circle cx={sx} cy={sy} r={18} fill="url(#survivorPulse)">
                    <animate attributeName="r" values="14;22;14" dur="2s" repeatCount="indefinite" />
                  </circle>
                  <circle cx={sx} cy={sy} r={5} fill="#f87171" stroke="#fee2e2" strokeWidth={1.5} />
                  {labelVisible && (
                    <text x={sx + 9} y={sy + 3} fontSize={10} fill="#dc2626">
                      {s.id}
                    </text>
                  )}
                </g>
              );
            })}
        </g>
      )}

      {toggles.targets && (
        <g>
          {(mapData.target_buildings || []).map((t) => {
            const { sx, sy } = worldToScreen(
              t.building_coordinates[0],
              t.building_coordinates[1],
              transform,
            );
            const link = t.nearest_survivor_name
              ? survivorLookup.get(t.nearest_survivor_name)
              : undefined;
            const linkPts = link
              ? worldToScreen(link.coordinates[0], link.coordinates[1], transform)
              : null;
            const labelVisible = hoveredKey === `target:${t.target_name}`;
            return (
              <g key={t.target_name}>
                <circle
                  cx={sx}
                  cy={sy}
                  r={16}
                  fill="none"
                  stroke="#22c55e"
                  strokeWidth={2}
                  strokeDasharray="4 3"
                />
                {linkPts && (
                  <line
                    x1={sx}
                    y1={sy}
                    x2={linkPts.sx}
                    y2={linkPts.sy}
                    stroke="#4ade80"
                    strokeWidth={1.2}
                    strokeDasharray="3 3"
                    opacity={0.7}
                  />
                )}
                {labelVisible && (
                  <text x={sx + 20} y={sy + 4} fontSize={10} fill="#15803d">
                    {t.target_name}
                  </text>
                )}
              </g>
            );
          })}
        </g>
      )}

      {/* Scan-cover overlay: hides the map until drones reveal it. Sits
          ABOVE map geometry (roads, buildings, survivors, targets) and
          BELOW the drone trail / drone glyphs / UI chrome, so flying
          drones, their breadcrumb trail, and the scale/compass/hover
          readouts remain visible. Pointer events disabled so pan/zoom
          drags still hit the SVG. */}
      {scanOverlayEnabled && (
        <ScanCoverOverlay
          transform={transform}
          drones={drones}
          spawnPoses={SPAWN_POSES}
          revealCells={revealCells}
          grid={{ step: gridStep, minX: gridMinX, maxX: gridMaxX, minY: gridMinY, maxY: gridMaxY }}
        />
      )}

      {toggles.trail && (
        <g>
          {Array.from(trailRef.current.entries()).map(([id, arr]) => {
            const color = DRONE_COLORS[id] ?? "#ef4444";
            const pts = arr
              .map((p) => {
                const { sx, sy } = worldToScreen(p.x, p.y, transform);
                return `${sx.toFixed(1)},${sy.toFixed(1)}`;
              })
              .join(" ");
            return (
              <polyline
                key={`trail-${id}`}
                points={pts}
                fill="none"
                stroke={color}
                strokeWidth={2}
                opacity={0.7}
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            );
          })}
        </g>
      )}

      {/* Spawn placeholders: drones we know about but haven't yet received
          telemetry for. Rendered at their real Gazebo spawn pose. */}
      <g>
        {drones
          .filter((d) => !d.hasTelemetry)
          .map((d) => {
            const spawn = spawnLookup.get(d.id);
            const wx = spawn ? spawn.x : d.x;
            const wy = spawn ? spawn.y : d.y;
            const { sx, sy } = worldToScreen(wx, wy, transform);
            return (
              <DroneIcon
                key={`spawn-${d.id}`}
                sx={sx}
                sy={sy}
                id={d.id}
                yawDeg={0}
                placeholder
                showLabel={toggles.label}
              />
            );
          })}
      </g>

      {/* Live drone glyphs: only drones with at least one telemetry frame. */}
      <g>
        {drones
          .filter((d) => d.hasTelemetry)
          .map((d) => {
            const { sx, sy } = worldToScreen(d.x, d.y, transform);
            return (
              <DroneIcon
                key={d.id}
                sx={sx}
                sy={sy}
                id={d.id}
                yawDeg={d.heading ?? 0}
                showLabel={toggles.label}
                showHeading={toggles.heading}
                showAltitude={toggles.altitude}
                showSpeed={toggles.speed}
                altitude={d.z}
                speed={d.speed}
                battery={d.battery}
                status={d.status}
              />
            );
          })}
      </g>

      <ScaleBar transform={transform} />

      <g transform={`translate(${VIEW_W - 70}, 70)`}>
        <circle r={30} fill="#ffffff" opacity={0.8} stroke="#bfdbfe" />
        <polygon points="0,-22 6,0 0,-4 -6,0" fill="#ef4444" />
        <polygon points="0,22 6,0 0,4 -6,0" fill="#64748b" />
        <text y={-32} textAnchor="middle" fontSize={10} fill="#1e293b">
          N
        </text>
      </g>

      {hoverWorld && (
        <g>
          <rect x={VIEW_W - 220} y={VIEW_H - 50} width={210} height={34} rx={6} fill="#ffffff" opacity={0.85} stroke="#bfdbfe" strokeWidth={0.5} />
          <text x={VIEW_W - 210} y={VIEW_H - 30} fontSize={11} fill="#334155" fontFamily="ui-monospace, monospace">
            x {hoverWorld.x.toFixed(1)}  y {hoverWorld.y.toFixed(1)} m
          </text>
          <text x={VIEW_W - 210} y={VIEW_H - 18} fontSize={10} fill="#64748b" fontFamily="ui-monospace, monospace">
            zoom {transform.scale.toFixed(1)}× · grid {gridStep}m
          </text>
        </g>
      )}
    </svg>
    {selectedEntity && (
      <EntityPopup
        popupRef={popupRef}
        entity={selectedEntity}
        transform={transform}
        svgEl={svgRef.current}
        onClose={() => setSelectedEntity(null)}
      />
    )}
    </div>
  );
}

interface DroneIconProps {
  sx: number;
  sy: number;
  id: string;
  yawDeg: number;
  placeholder?: boolean;
  showLabel?: boolean;
  showHeading?: boolean;
  showAltitude?: boolean;
  showSpeed?: boolean;
  altitude?: number;
  speed?: number;
  battery?: number;
  status?: DroneStatus;
}

function DroneIcon({
  sx,
  sy,
  id,
  yawDeg,
  placeholder = false,
  showLabel = true,
  showHeading = true,
  showAltitude = false,
  showSpeed = false,
  altitude,
  speed,
  battery,
  status,
}: DroneIconProps) {
  const color = DRONE_COLORS[id] ?? "#ef4444";
  const rot = -yawDeg;
  const opacity = placeholder ? 0.6 : 1;
  const armLen = 18;
  const rotorR = 7;
  const isCharging = status === "charging";
  return (
    <g transform={`translate(${sx}, ${sy})`} opacity={opacity}>
      {isCharging && (
        <g>
          <circle r={32} fill="none" stroke="#facc15" strokeWidth={2.5}>
            <animate attributeName="r" values="22;38;22" dur="1.4s" repeatCount="indefinite" />
            <animate attributeName="opacity" values="0.95;0.15;0.95" dur="1.4s" repeatCount="indefinite" />
          </circle>
          <circle r={26} fill="#facc15" opacity={0.12}>
            <animate attributeName="opacity" values="0.22;0.05;0.22" dur="1.4s" repeatCount="indefinite" />
          </circle>
        </g>
      )}
      <circle r={26} fill={color} opacity={0.08} />
      <circle r={16} fill={color} opacity={0.14} />

      <g transform={`rotate(${rot})`}>
        {showHeading && (
          <path
            d={`M 0 0 L ${armLen + 18} -9 L ${armLen + 22} 0 L ${armLen + 18} 9 Z`}
            fill={color}
            opacity={0.35}
          />
        )}

        <g stroke={placeholder ? color : "#0f172a"} strokeWidth={3} strokeLinecap="round">
          <line x1={-armLen} y1={-armLen} x2={armLen} y2={armLen} />
          <line x1={-armLen} y1={armLen} x2={armLen} y2={-armLen} />
        </g>
        <g stroke={color} strokeWidth={1.5} strokeLinecap="round">
          <line x1={-armLen} y1={-armLen} x2={armLen} y2={armLen} />
          <line x1={-armLen} y1={armLen} x2={armLen} y2={-armLen} />
        </g>

        {[
          [armLen, armLen],
          [-armLen, armLen],
          [-armLen, -armLen],
          [armLen, -armLen],
        ].map(([rx, ry], i) => (
          <g key={i} transform={`translate(${rx}, ${ry})`}>
            <circle r={rotorR} fill="#0f172a" stroke={color} strokeWidth={2} />
            {!placeholder && (
              <g>
                <line
                  x1={-rotorR + 1}
                  y1={0}
                  x2={rotorR - 1}
                  y2={0}
                  stroke={color}
                  strokeWidth={1.5}
                  opacity={0.85}
                >
                  <animateTransform
                    attributeName="transform"
                    type="rotate"
                    from="0"
                    to="360"
                    dur="0.25s"
                    repeatCount="indefinite"
                  />
                </line>
              </g>
            )}
          </g>
        ))}

        <circle r={8} fill="#0f172a" stroke={color} strokeWidth={2.5} />
        <circle cx={5} cy={0} r={2} fill={color} />
      </g>

      {showLabel && (
        <text x={armLen + 6} y={-armLen - 2} fontSize={12} fontWeight={700} fill="#0f172a">
          {id}
        </text>
      )}
      {placeholder && showLabel && (
        <text x={armLen + 6} y={-armLen + 12} fontSize={9} fill="#64748b">
          spawn
        </text>
      )}
      {showAltitude && altitude != null && (
        <text x={armLen + 6} y={-armLen + 12} fontSize={10} fill="#334155">
          z {altitude.toFixed(1)}m
        </text>
      )}
      {showSpeed && speed != null && (
        <text x={armLen + 6} y={-armLen + 24} fontSize={10} fill="#334155">
          {speed.toFixed(1)} m/s
        </text>
      )}
      {!placeholder && battery != null && (
        <g transform={`translate(0, ${-armLen - 14})`}>
          <rect x={-18} y={-4} width={36} height={8} rx={2} fill="#ffffff" stroke="#94a3b8" strokeWidth={1} />
          <rect x={16} y={-2} width={2} height={4} fill="#94a3b8" />
          <rect
            x={-17}
            y={-3}
            width={Math.max(0, Math.min(34, (battery / 100) * 34))}
            height={6}
            fill={battery > 50 ? "#22c55e" : battery > 20 ? "#eab308" : "#ef4444"}
          />
          <text x={22} y={3} fontSize={9} fill="#1e293b" fontFamily="ui-monospace, monospace">
            {battery.toFixed(0)}%
          </text>
          {isCharging && (
            <text x={0} y={3} fontSize={10} textAnchor="middle" fill="#facc15" fontWeight={700}>
              ⚡
            </text>
          )}
        </g>
      )}
    </g>
  );
}

interface GridSpec {
  step: number;
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
}

interface ScanCoverOverlayProps {
  transform: Transform;
  drones: Drone[];
  spawnPoses: ReadonlyArray<{ id: string; x: number; y: number }>;
  revealCells: Array<{ key: string; wx: number; wy: number }>;
  grid: GridSpec;
}

function GridLines({
  transform,
  gridStep,
  minX,
  maxX,
  minY,
  maxY,
}: {
  transform: Transform;
  gridStep: number;
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
}) {
  return (
    <g stroke={GRID_STROKE} strokeWidth={1}>
      {Array.from({ length: Math.floor((maxX - minX) / gridStep) + 1 }).map((_, i) => {
        const wx = minX + i * gridStep;
        const { sx } = worldToScreen(wx, 0, transform);
        return <line key={`vx${i}`} x1={sx} y1={0} x2={sx} y2={VIEW_H} />;
      })}
      {Array.from({ length: Math.floor((maxY - minY) / gridStep) + 1 }).map((_, i) => {
        const wy = minY + i * gridStep;
        const { sy } = worldToScreen(0, wy, transform);
        return <line key={`hy${i}`} x1={0} y1={sy} x2={VIEW_W} y2={sy} />;
      })}
    </g>
  );
}

function OriginAxes({ transform }: { transform: Transform }) {
  const origin = worldToScreen(0, 0, transform);
  return (
    <g stroke={AXIS_STROKE} strokeWidth={1.5}>
      <line x1={0} y1={origin.sy} x2={VIEW_W} y2={origin.sy} />
      <line x1={origin.sx} y1={0} x2={origin.sx} y2={VIEW_H} />
    </g>
  );
}

/**
 * SVG mask-based scan-cover overlay, bounded by the four charging-base
 * spawn poses.
 *
 * Geometry:
 *   - The cover shape is a rectangle defined in WORLD coordinates by
 *     SCAN_BOUNDARY (derived from the four drone_{nw,ne,se,sw} positions).
 *   - Every render, its corners are projected through `worldToScreen`, so
 *     when the user pans or zooms the map, the cover translates and scales
 *     with the same world transform — it is NOT a viewport-fixed blanket.
 *   - The mask uses `maskUnits="userSpaceOnUse"` so mask coordinates match
 *     the post-projection screen coordinates of the polygon. White inside
 *     the boundary = covered, black holes inside = revealed.
 *
 * Reveal holes (all in world coordinates, projected each frame):
 *   - Spawn pads: large persistent reveals so base + any docked drone is
 *     always visible.
 *   - Live drones: medium reveal centered on each current drone pose.
 *   - Historical trail cells: persisted in the Zustand store, so they
 *     survive LiveMap unmount/remount across view-mode and panel switches.
 *
 * Camouflage: the cover is painted with the SAME `url(#ground)` gradient as
 * the base-map rect (pinned to user space, so both elements sample the
 * exact same gradient). On top of the cover we re-render the grid and the
 * origin axes with the same mask, so the grid pattern continues seamlessly
 * across the covered region. Covered ground is visually indistinguishable
 * from surrounding ground; only map content (buildings, roads, survivors,
 * targets) is occluded.
 *
 * Progressive fade: each new trail cell mounts with an `<animate>` element
 * that ramps `fill-opacity` from 0 → 1 over `SCAN_FADE_MS` and freezes.
 * The React key is the cell key (stable across renders and remounts), so
 * SMIL animations do not restart on parent re-renders.
 */
function ScanCoverOverlay({
  transform,
  drones,
  spawnPoses,
  revealCells,
  grid,
}: ScanCoverOverlayProps) {
  const maskId = "scan-cover-mask";
  const baseR = SCAN_BASE_REVEAL_R_M * transform.scale;
  const droneR = SCAN_DRONE_REVEAL_R_M * transform.scale;
  const cellR = SCAN_REVEAL_R_M * transform.scale;

  // Project the world-space boundary rectangle through the current pan/zoom
  // transform. Because Y flips between world and screen, the max-Y world
  // corner maps to the top-left in screen space.
  const tl = worldToScreen(SCAN_BOUNDARY.minX, SCAN_BOUNDARY.maxY, transform);
  const tr = worldToScreen(SCAN_BOUNDARY.maxX, SCAN_BOUNDARY.maxY, transform);
  const br = worldToScreen(SCAN_BOUNDARY.maxX, SCAN_BOUNDARY.minY, transform);
  const bl = worldToScreen(SCAN_BOUNDARY.minX, SCAN_BOUNDARY.minY, transform);
  const boundaryPoints = `${tl.sx},${tl.sy} ${tr.sx},${tr.sy} ${br.sx},${br.sy} ${bl.sx},${bl.sy}`;

  return (
    <g pointerEvents="none">
      <defs>
        <mask
          id={maskId}
          maskUnits="userSpaceOnUse"
          x={0}
          y={0}
          width={VIEW_W}
          height={VIEW_H}
        >
          {/* Covered area: only inside the base-bounded polygon. */}
          <polygon points={boundaryPoints} fill="white" />
          {spawnPoses.map((p) => {
            const { sx, sy } = worldToScreen(p.x, p.y, transform);
            return <circle key={`base-${p.id}`} cx={sx} cy={sy} r={baseR} fill="black" />;
          })}
          {drones
            .filter((d) => d.hasTelemetry)
            .map((d) => {
              const { sx, sy } = worldToScreen(d.x, d.y, transform);
              return (
                <circle key={`drone-${d.id}`} cx={sx} cy={sy} r={droneR} fill="black" />
              );
            })}
          {revealCells.map((c) => {
            const { sx, sy } = worldToScreen(c.wx, c.wy, transform);
            return (
              <circle
                key={`cell-${c.key}`}
                cx={sx}
                cy={sy}
                r={cellR}
                fill="black"
                fillOpacity={0}
              >
                <animate
                  attributeName="fill-opacity"
                  from="0"
                  to="1"
                  dur={`${SCAN_FADE_MS}ms`}
                  fill="freeze"
                />
              </circle>
            );
          })}
        </mask>
      </defs>
      {/* Ground layer inside the cover, filled from the same user-space
          radial gradient the background rect uses. Visually indistinguishable
          from surrounding ground. */}
      <polygon points={boundaryPoints} fill="url(#ground)" mask={`url(#${maskId})`} />
      {/* Grid + origin axes re-drawn on top of the cover and masked to it so
          the grid pattern continues seamlessly across the covered area.
          Same stroke colors and line generators as the base map grid; the
          mask confines the strokes to covered regions (revealed holes and
          outside-boundary get nothing painted here, so the underlying base
          grid + map content remain untouched). */}
      <g mask={`url(#${maskId})`}>
        <GridLines
          transform={transform}
          gridStep={grid.step}
          minX={grid.minX}
          maxX={grid.maxX}
          minY={grid.minY}
          maxY={grid.maxY}
        />
        <OriginAxes transform={transform} />
      </g>
    </g>
  );
}

function ScaleBar({ transform }: { transform: Transform }) {
  const target = 160;
  const meters = target / transform.scale;
  const pow = Math.pow(10, Math.floor(Math.log10(meters)));
  const base = meters / pow;
  const nice = base >= 5 ? 5 : base >= 2 ? 2 : 1;
  const stepM = nice * pow;
  const barPx = stepM * transform.scale;
  return (
    <g transform={`translate(24, ${VIEW_H - 30})`}>
      <rect x={-6} y={-18} width={barPx + 60} height={26} rx={6} fill="#ffffff" opacity={0.85} stroke="#bfdbfe" strokeWidth={0.5} />
      <line x1={0} y1={0} x2={barPx} y2={0} stroke="#1e293b" strokeWidth={3} />
      <line x1={0} y1={-4} x2={0} y2={4} stroke="#1e293b" strokeWidth={2} />
      <line x1={barPx} y1={-4} x2={barPx} y2={4} stroke="#1e293b" strokeWidth={2} />
      <text x={barPx + 8} y={4} fontSize={11} fill="#1e293b" fontFamily="ui-monospace, monospace">
        {stepM} m
      </text>
    </g>
  );
}

export type { Drone };

// ── Entity details popup ────────────────────────────────────────────────
// HTML overlay anchored to the selected entity in screen space. We project
// the entity's world coords through the live transform to a viewBox point,
// then convert to CSS pixels using the SVG's bounding rect plus the
// xMidYMid-meet padding implied by the viewBox. Re-derived on every render
// so it tracks pan/zoom; svg.getBoundingClientRect handles container resize.
interface EntityPopupProps {
  entity: Entity;
  transform: Transform;
  svgEl: SVGSVGElement | null;
  onClose: () => void;
  popupRef: React.RefObject<HTMLDivElement>;
}

function EntityPopup({ entity, transform, svgEl, onClose, popupRef }: EntityPopupProps) {
  const { sx, sy } = worldToScreen(entity.wx, entity.wy, transform);
  let left = 0;
  let top = 0;
  if (svgEl) {
    const rect = svgEl.getBoundingClientRect();
    const vbAspect = VIEW_W / VIEW_H;
    const cssAspect = rect.width / Math.max(rect.height, 1);
    let cssScale: number;
    let padX = 0;
    let padY = 0;
    if (cssAspect > vbAspect) {
      cssScale = rect.height / VIEW_H;
      padX = (rect.width - VIEW_W * cssScale) / 2;
    } else {
      cssScale = rect.width / VIEW_W;
      padY = (rect.height - VIEW_H * cssScale) / 2;
    }
    left = padX + sx * cssScale;
    top = padY + sy * cssScale;
  }

  return (
    <div
      ref={popupRef}
      role="dialog"
      aria-modal="false"
      style={{
        position: "absolute",
        left,
        top,
        transform: "translate(12px, -50%)",
        zIndex: 50,
        minWidth: 240,
        maxWidth: 320,
        background: "rgba(255, 255, 255, 0.96)",
        border: "1px solid #bfdbfe",
        borderRadius: 8,
        boxShadow: "0 10px 30px rgba(30, 58, 138, 0.15)",
        color: "#1e293b",
        fontFamily: "ui-sans-serif, sans-serif",
        fontSize: 12,
        padding: 12,
        pointerEvents: "auto",
      }}
      onPointerDown={(e) => e.stopPropagation()}
      onPointerUp={(e) => e.stopPropagation()}
      onWheel={(e) => e.stopPropagation()}
    >
      <button
        onClick={onClose}
        aria-label="Close"
        style={{
          position: "absolute",
          top: 6,
          right: 8,
          background: "transparent",
          border: 0,
          color: "#64748b",
          cursor: "pointer",
          fontSize: 16,
          lineHeight: 1,
          padding: 4,
        }}
      >
        ×
      </button>
      <EntityPopupBody entity={entity} />
    </div>
  );
}

function EntityPopupBody({ entity }: { entity: Entity }) {
  if (entity.kind === "drone") {
    const d = entity.data;
    const tele = d.hasTelemetry
      ? `live (${Math.max(0, Math.round((Date.now() - d.lastTelemetryMs) / 100) / 10)}s ago)`
      : "no telemetry yet";
    return (
      <div>
        <Header title={d.id} subtitle="Drone" />
        <Row k="id" v={d.id} />
        <Row k="x / y / z" v={`${d.x.toFixed(2)} / ${d.y.toFixed(2)} / ${(d.z ?? 0).toFixed(2)} m`} />
        <Row k="speed" v={`${(d.speed ?? 0).toFixed(2)} m/s`} />
        <Row k="heading" v={`${(d.heading ?? 0).toFixed(1)}°`} />
        <Row k="battery" v={`${d.battery.toFixed(0)} %`} />
        <Row k="status" v={d.status} />
        <Row k="telemetry" v={tele} />
      </div>
    );
  }
  if (entity.kind === "charging") {
    const f = entity.data;
    return (
      <div>
        <Header title={f.name} subtitle="Charging Base" />
        <Row k="name" v={f.name} />
        <Row k="x / y" v={`${f.x.toFixed(2)} / ${f.y.toFixed(2)} m`} />
        <Row k="category" v="charging" />
      </div>
    );
  }
  if (entity.kind === "building") {
    const f = entity.data;
    return (
      <div>
        <Header title={f.label || f.name} subtitle="Building" />
        <Row k="name" v={f.name} />
        <Row k="category" v={f.category} />
        <Row k="x / y" v={`${f.x.toFixed(2)} / ${f.y.toFixed(2)} m`} />
        <Row k="width × depth" v={`${f.width.toFixed(1)} × ${f.depth.toFixed(1)} m`} />
      </div>
    );
  }
  if (entity.kind === "survivor") {
    const s = entity.data;
    return (
      <div>
        <Header title={s.id} subtitle="Survivor" />
        <Row k="id" v={s.id} />
        <Row k="x / y" v={`${s.x.toFixed(2)} / ${s.y.toFixed(2)} m`} />
        <Row k="discovered" v={s.discovered ? "yes" : "no"} />
        {s.timeFound != null && (
          <Row k="found at" v={new Date(s.timeFound).toLocaleTimeString()} />
        )}
      </div>
    );
  }
  // target
  const t = entity.data;
  return (
    <div>
      <Header title={t.target_name} subtitle="Target" />
      <Row k="target" v={t.target_name} />
      {t.building_name && <Row k="building" v={t.building_name} />}
      {t.nearest_survivor_name && <Row k="nearest survivor" v={t.nearest_survivor_name} />}
      {t.distance_xy_m != null && (
        <Row k="distance" v={`${t.distance_xy_m.toFixed(2)} m`} />
      )}
    </div>
  );
}

function Header({ title, subtitle }: { title: string; subtitle: string }) {
  return (
    <div style={{ marginBottom: 8, paddingRight: 18 }}>
      <div style={{ fontSize: 10, textTransform: "uppercase", color: "#64748b", letterSpacing: 0.5 }}>
        {subtitle}
      </div>
      <div style={{ fontSize: 14, fontWeight: 700, color: "#0f172a" }}>{title}</div>
    </div>
  );
}

function Row({ k, v }: { k: string; v: string }) {
  return (
    <div style={{ display: "flex", justifyContent: "space-between", gap: 12, padding: "2px 0" }}>
      <span style={{ color: "#64748b" }}>{k}</span>
      <span style={{ color: "#1e293b", fontFamily: "ui-monospace, monospace" }}>{v}</span>
    </div>
  );
}
