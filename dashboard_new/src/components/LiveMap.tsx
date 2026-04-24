"use client";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  CATEGORY_COLORS,
  classifyBuilding,
  type BuildingFootprint,
} from "@/lib/buildings";
import type { MapData, TargetBuilding } from "@/lib/telemetry";
import { useSwarmStore, type Drone, type DroneStatus, type ScanRevealCell, type Survivor } from "@/store/useSwarmStore";
import BioRadarModal, { BIO_RADAR_SURVIVOR_IDS } from "./BioRadarModal";
import ThermalVideoModal from "./ThermalVideoModal";

const THERMAL_VIDEO_SRC: Record<string, string> = {
  survivor_model_4: "/drones/thermal_video_output_2.mp4",
};

// Survivors discovered during scan_building (bio-radar) phase — thermal scan
// button is not applicable to these models.
const NO_THERMAL_BUTTON_IDS = new Set([
  "survivor_model_12", "survivor_model_13", "survivor_model_14",
  "survivor_model_15", "survivor_model_16", "survivor_model_17",
  "survivor_model_18", "survivor_model_19",
]);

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
// Tuned to match the visible glyph so hover/click only fires when the
// cursor is actually over the object, not merely inside its decorative
// pulse halo.
const HIT_RADIUS_VB: Record<EntityKind, number> = {
  drone: 24,
  target: 14,
  // Core red dot is r=5; allow a small comfort margin for clicking.
  survivor: 10,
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

interface FallenTreeRoadblock {
  id: string;
  start: { x: number; y: number };
  end: { x: number; y: number };
  label: string;
}

interface RouteNode {
  x: number;
  y: number;
}

interface SurvivorBestRoute {
  survivorId: string;
  blockedPath: ReadonlyArray<RouteNode>;
  reachablePath: ReadonlyArray<RouteNode>;
  blockedObstacle: RouteNode;
  chargingBase: RouteNode;
  survivorPoint: RouteNode;
}

const FALLEN_TREE_ROADBLOCKS: ReadonlyArray<FallenTreeRoadblock> = [
  {
    id: "fallen_tree_roadblock_1",
    start: { x: -20, y: -50 },
    end: { x: -30, y: -50 },
    label: "Fallen tree",
  },
];

const SURVIVOR_17_BEST_ROUTE: SurvivorBestRoute = {
  survivorId: "survivor_model_17",
  // Red route: shortest corridor, but currently blocked by the fallen tree.
  blockedPath: [
    { x: -25.1, y: -73.7 },
    { x: -25.2, y: -64.4 },
    { x: -25.4, y: -56.7 },
    { x: -25.5, y: -50.0 },
    { x: -25.6, y: -44.6 },
    { x: -23.5, y: -39.1 },
    { x: -17.1, y: -37.6 },
    { x: -9.2, y: -36.7 },
    { x: -5.9, y: -35.8 },
  ],
  // Green route: nearest currently reachable path around the blocked segment.
  reachablePath: [
    { x: -25.1, y: -73.7 },
    { x: -15.5, y: -74.7 },
    { x: -3.5, y: -74.2 },
    { x: 8.8, y: -73.2 },
    { x: 13.1, y: -72.9 },
    { x: 13.0, y: -61.5 },
    { x: 13.0, y: -50.8 },
    { x: 13.0, y: -41.3 },
    { x: 12.8, y: -35.4 },
    { x: 6.2, y: -35.5 },
    { x: 0.2, y: -35.6 },
    { x: -5.9, y: -35.8 },
  ],
  blockedObstacle: { x: -25.5, y: -50.0 },
  chargingBase: { x: -35.0, y: -100.0 },
  survivorPoint: { x: -4.38, y: -23.36 },
};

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

// Convert a client (clientX, clientY) pointer position into SVG viewBox
// coordinates, honoring `preserveAspectRatio="xMinYMid meet"`. A naive
// linear `clientX/rect.width * VIEW_W` is wrong whenever the container's
// aspect ratio differs from the viewBox's, because "meet" uniformly scales
// the viewBox to fit and leaves empty space on one axis. Returns the
// computed (px, py) plus the uniform CSS-px-per-viewBox-unit scale so drag
// deltas can be translated correctly too.
function clientToViewBox(
  svg: SVGSVGElement,
  clientX: number,
  clientY: number,
): { px: number; py: number; cssScale: number; padX: number; padY: number; rect: DOMRect } {
  const rect = svg.getBoundingClientRect();
  const cssAspect = rect.width / Math.max(rect.height, 1);
  const vbAspect = VIEW_W / VIEW_H;
  let cssScale: number;
  let padX = 0;
  let padY = 0;
  if (cssAspect > vbAspect) {
    // Container wider than viewBox ⇒ height constrains. xMin pins content
    // to the left, so the empty strip is on the right (padX stays 0).
    cssScale = rect.height / VIEW_H;
  } else {
    // Container taller than viewBox ⇒ width constrains. YMid centers
    // vertically, so padY splits the empty strip top and bottom.
    cssScale = rect.width / VIEW_W;
    padY = (rect.height - VIEW_H * cssScale) / 2;
  }
  return {
    px: (clientX - rect.left - padX) / cssScale,
    py: (clientY - rect.top - padY) / cssScale,
    cssScale,
    padX,
    padY,
    rect,
  };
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
  const setMissionState = useSwarmStore((s) => s.setMissionState);

  const svgRef = useRef<SVGSVGElement | null>(null);
  const wrapperRef = useRef<HTMLDivElement | null>(null);
  const popupRef = useRef<HTMLDivElement | null>(null);
  const [transform, setTransform] = useState<Transform>({ scale: 4, tx: VIEW_W / 2, ty: VIEW_H / 2 });
  const [hoverWorld, setHoverWorld] = useState<{ x: number; y: number } | null>(null);
  const [hoveredEntity, setHoveredEntity] = useState<Entity | null>(null);
  const [selectedEntity, setSelectedEntity] = useState<Entity | null>(null);
  const [bioRadarSurvivor, setBioRadarSurvivor] = useState<{ id: string; x: number; y: number } | null>(null);
  const [thermalVideo, setThermalVideo] = useState<{ id: string; src: string } | null>(null);
  const showSurvivor17BestRoute = selectedEntity?.kind === "survivor"
    && selectedEntity.id === SURVIVOR_17_BEST_ROUTE.survivorId;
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

  // Honor a startup "skip lawnmower" signal so the UI can start with the
  // scan-cover disabled when the mission script requests it. Supported
  // sources (in descending priority): URL query `?skip_lawnmower=1`, the
  // build-time `NEXT_PUBLIC_SKIP_LAWNMOWER` env var, or a runtime global set
  // by external tooling (`window.__SKIP_LAWNMOWER = true`). When present we
  // flip the mission flag that drives `scanOverlayEnabled` so the cover is
  // hidden just like the old behaviour.
  useEffect(() => {
    let skip = false;
    try {
      if (typeof window !== "undefined") {
        const params = new URLSearchParams(window.location.search);
        const v = params.get("skip_lawnmower");
        if (v === "1" || v === "true") skip = true;
        if ((window as any).__SKIP_LAWNMOWER === true) skip = true;
      }
      if (!skip && typeof process !== "undefined" && process.env.NEXT_PUBLIC_SKIP_LAWNMOWER) {
        if (process.env.NEXT_PUBLIC_SKIP_LAWNMOWER === "1" || process.env.NEXT_PUBLIC_SKIP_LAWNMOWER === "true") skip = true;
      }
    } catch {
      // ignore parsing errors
    }
    if (skip) {
      setMissionState({ disableScanOverlay: true });
    }
  }, [setMissionState]);

  // Unified entity list. Recomputed only when source data or relevant
  // toggles change, so pointermove hit-tests don't pay an allocation cost.
  const showBuildings = toggles.buildings;
  const showSurvivors = toggles.survivors;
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
    return list;
  }, [drones, footprints, survivors, showBuildings, showSurvivors]);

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
        // No padding: the hit rect tracks the visible rect exactly so the
        // cursor must be directly over the footprint to select it.
        const halfW = (f.width * transform.scale) / 2;
        const halfH = (f.depth * transform.scale) / 2;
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
    const svg = svgRef.current;
    if (!svg) return;
    const { px, py } = clientToViewBox(svg, e.clientX, e.clientY);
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
    const svg = svgRef.current;
    if (!svg) return;
    const { px, py, cssScale } = clientToViewBox(svg, e.clientX, e.clientY);
    setHoverWorld(screenToWorld(px, py, transform));

    const d = dragRef.current;
    if (d) {
      const cssDx = e.clientX - d.startX;
      const cssDy = e.clientY - d.startY;
      if (!d.moved && Math.hypot(cssDx, cssDy) > CLICK_MOVE_THRESH_PX) {
        d.moved = true;
      }
      if (d.moved) {
        // Uniform scale (meet) means one cssScale suffices for both axes.
        const dx = cssDx / cssScale;
        const dy = cssDy / cssScale;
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
    const svg = svgRef.current;
    if (!svg) return;
    const { px, py } = clientToViewBox(svg, e.clientX, e.clientY);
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
      // Let the bio-radar / thermal modals handle their own Escape first.
      if (e.key === "Escape" && !bioRadarSurvivor && !thermalVideo) setSelectedEntity(null);
    };
    const onDocDown = (e: MouseEvent) => {
      // Don't dismiss the popup while a modal is interacting.
      if (bioRadarSurvivor || thermalVideo) return;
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
  }, [selectedEntity, bioRadarSurvivor, thermalVideo]);

  const gridStep = pickGridStep(transform.scale);
  const topLeft = screenToWorld(0, 0, transform);
  const bottomRight = screenToWorld(VIEW_W, VIEW_H, transform);
  const gridMinX = Math.floor(topLeft.x / gridStep) * gridStep;
  const gridMaxX = Math.ceil(bottomRight.x / gridStep) * gridStep;
  const gridMinY = Math.floor(bottomRight.y / gridStep) * gridStep;
  const gridMaxY = Math.ceil(topLeft.y / gridStep) * gridStep;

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
          {/* Directional drop shadow — NW light → SE shadow, matching
              the buildingShade gradient direction. dx/dy offset plus a
              tight blur reads as vertical mass in 2D, giving buildings
              a faint 3D lift. */}
          <feGaussianBlur in="SourceAlpha" stdDeviation="1.6" />
          <feOffset dx="2" dy="2.4" result="offsetblur" />
          <feComponentTransfer>
            <feFuncA type="linear" slope="0.45" />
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
        <radialGradient id="survivorPulseDark" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stopColor="#8B0000" stopOpacity="0.95" />
          <stop offset="100%" stopColor="#8B0000" stopOpacity="0" />
        </radialGradient>
        {/* Directional roof shading — emulates oblique sun hitting the
            rooftop from the northwest. Top-left reads slightly lit,
            bottom-right sinks into shadow. Much more aerial-photo than
            the old center-white sheen. */}
        <linearGradient id="buildingShade" x1="0%" y1="0%" x2="100%" y2="100%">
          <stop offset="0%" stopColor="#ffffff" stopOpacity="0.10" />
          <stop offset="45%" stopColor="#ffffff" stopOpacity="0" />
          <stop offset="100%" stopColor="#000000" stopOpacity="0.22" />
        </linearGradient>
        {/* Grainy roof texture — turbulence passed through a low-alpha
            matrix so it reads as photographic noise on top of each fill
            rather than a pattern. Applied only to the sheen rect so the
            base color stays clean. */}
        <filter id="roofGrain" x="0%" y="0%" width="100%" height="100%">
          <feTurbulence type="fractalNoise" baseFrequency="1.4" numOctaves="2" seed="7" />
          <feColorMatrix type="matrix" values="
            0 0 0 0 0
            0 0 0 0 0
            0 0 0 0 0
            0 0 0 0.18 0" />
          <feComposite in2="SourceGraphic" operator="in" />
        </filter>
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
        // Only paint shoulder and centerline details once the road is
        // wide/long enough on screen to resolve them — keeps the render
        // readable at low zoom.
        const showShoulder = sh >= 4;
        const showCenterline = sw >= 14 && sh >= 3;
        const laneW = Math.max(0.35, sh * 0.07);
        const dashLen = Math.max(2.5, sw * 0.05);
        const gapLen = Math.max(3, sw * 0.07);
        return (
          <g key={r.name} transform={`translate(${sx},${sy}) rotate(${(-r.yaw * 180) / Math.PI})`}>
            {/* Cool neutral concrete surface — tuned to sit naturally
                on the light-blue terrain, slightly blue-tinted so it
                harmonises with the ground gradient. */}
            <rect
              x={-sw / 2}
              y={-sh / 2}
              width={sw}
              height={sh}
              fill="#9aa2ad"
              stroke="#525964"
              strokeWidth={0.5}
              strokeOpacity={0.75}
            />
            {/* Subtle shoulder highlights along both edges — cool-gray
                pair matching the surface tone. */}
            {showShoulder && (
              <>
                <line
                  x1={-sw / 2}
                  y1={-sh / 2 + 0.6}
                  x2={sw / 2}
                  y2={-sh / 2 + 0.6}
                  stroke="#c6ccd4"
                  strokeWidth={0.4}
                  strokeOpacity={0.7}
                  pointerEvents="none"
                />
                <line
                  x1={-sw / 2}
                  y1={sh / 2 - 0.6}
                  x2={sw / 2}
                  y2={sh / 2 - 0.6}
                  stroke="#6b727d"
                  strokeWidth={0.4}
                  strokeOpacity={0.55}
                  pointerEvents="none"
                />
              </>
            )}
            {/* Faded dashed centerline — aged road paint kept slightly
                creamy for visible contrast against the cool surface. */}
            {showCenterline && (
              <line
                x1={-sw / 2 + 2}
                y1={0}
                x2={sw / 2 - 2}
                y2={0}
                stroke="#f2ecd0"
                strokeOpacity={0.8}
                strokeWidth={laneW}
                strokeDasharray={`${dashLen} ${gapLen}`}
                pointerEvents="none"
              />
            )}
          </g>
        );
      })}

      {showSurvivor17BestRoute && (
        <SurvivorBestRouteLayer
          transform={transform}
          route={SURVIVOR_17_BEST_ROUTE}
        />
      )}

      <FallenTreeRoadblockLayer
        transform={transform}
        blockers={FALLEN_TREE_ROADBLOCKS}
      />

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
            // Small-footprint buildings can't carry an inset parapet
            // line without it collapsing into the outer stroke — skip it
            // below a threshold so the edge stays crisp at low zoom.
            const showParapet = Math.min(w, h) > 18;
            return (
              <g key={f.name} transform={`translate(${sx}, ${sy}) rotate(${(-f.yaw * 180) / Math.PI})`}>
                {/* Base fill — flat rooftop color from the palette. Near-
                    rectangular corners (rx=0.5) read as architecture, not
                    an icon. */}
                <rect
                  x={-w / 2}
                  y={-h / 2}
                  width={w}
                  height={h}
                  rx={0.5}
                  ry={0.5}
                  fill={colors.fill}
                  stroke={colors.stroke}
                  strokeWidth={0.75}
                />
                {/* Directional shade — emulates oblique sunlight from the
                    NW. Visible depth without plasticky gloss. */}
                <rect
                  x={-w / 2}
                  y={-h / 2}
                  width={w}
                  height={h}
                  rx={0.5}
                  ry={0.5}
                  fill="url(#buildingShade)"
                  pointerEvents="none"
                />
                {/* Photographic roof grain — fractal-noise alpha, very
                    faint. Kills the flat-vector look. */}
                <rect
                  x={-w / 2}
                  y={-h / 2}
                  width={w}
                  height={h}
                  rx={0.5}
                  ry={0.5}
                  fill="#000"
                  filter="url(#roofGrain)"
                  pointerEvents="none"
                />
                {/* Collapsed-roof overlay — caved-in patches, crack lines,
                    and debris specks layered inside the footprint. Charging
                    stations are the only active facility and skip it.
                    Footprint geometry is unchanged (all elements are
                    clamped inside the rect). */}
                {!isCharging && (
                  <CollapsedOverlay
                    name={f.name}
                    w={w}
                    h={h}
                    strokeColor={colors.stroke}
                  />
                )}
                {/* Raised rooftop mass for collapsed industrial structures
                    — a still-standing stairwell / mechanical housing sitting
                    at one edge of the roof. Gives the otherwise-flat slab a
                    readable altitude variation. Footprint unchanged: the
                    block sits inside the rect, flush with its edge. */}
                {f.category === "industrial" && (
                  <IndustrialRooftopBlock
                    name={f.name}
                    w={w}
                    h={h}
                    fillColor={colors.fill}
                    strokeColor={colors.stroke}
                  />
                )}
                {/* Inset parapet — a hairline set in from the edge, the
                    thing that makes rooftops read as rooftops in aerials.
                    Omitted on tiny footprints where it would merge with
                    the outer stroke. */}
                {showParapet && (
                  <rect
                    x={-w / 2 + 1.5}
                    y={-h / 2 + 1.5}
                    width={w - 3}
                    height={h - 3}
                    fill="none"
                    stroke={colors.stroke}
                    strokeOpacity={0.35}
                    strokeWidth={0.5}
                    strokeDasharray="2 1.5"
                    pointerEvents="none"
                  />
                )}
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
              // Survivors 12-19 get a dark-red blinking marker when detected
              // (they're the bio-radar/critical set). Everyone else uses the
              // standard red pulse.
              const idMatch = /^survivor_model_(\d+)$/.exec(s.id);
              const idNum = idMatch ? parseInt(idMatch[1], 10) : NaN;
              const isCritical = idNum >= 12 && idNum <= 19;
              return (
                <g
                  key={s.id}
                  className={isCritical ? "survivor-blink" : undefined}
                >
                  <circle
                    cx={sx}
                    cy={sy}
                    r={18}
                    fill={isCritical ? "url(#survivorPulseDark)" : "url(#survivorPulse)"}
                  >
                    <animate attributeName="r" values="14;22;14" dur="2s" repeatCount="indefinite" />
                  </circle>
                  <circle
                    cx={sx}
                    cy={sy}
                    r={5}
                    fill={isCritical ? "#8B0000" : "#f87171"}
                    stroke={isCritical ? "#450a0a" : "#fee2e2"}
                    strokeWidth={1.5}
                  />
                  {labelVisible && (
                    <text
                      x={sx + 9}
                      y={sy + 3}
                      fontSize={10}
                      fill={isCritical ? "#8B0000" : "#dc2626"}
                    >
                      {s.id}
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
        onOpenBioRadar={(s) => setBioRadarSurvivor(s)}
        onOpenThermalVideo={(id) => {
          // Row is only rendered for survivor_model_1..11; only survivor_model_4
          // has footage. Clicks on the other ten are a no-op by design.
          const src = THERMAL_VIDEO_SRC[id];
          if (src) setThermalVideo({ id, src });
        }}
      />
    )}
    {bioRadarSurvivor && (
      <BioRadarModal
        survivorId={bioRadarSurvivor.id}
        survivorX={bioRadarSurvivor.x}
        survivorY={bioRadarSurvivor.y}
        onClose={() => setBioRadarSurvivor(null)}
      />
    )}
    {thermalVideo && (
      <ThermalVideoModal
        survivorId={thermalVideo.id}
        videoSrc={thermalVideo.src}
        onClose={() => setThermalVideo(null)}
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

interface FallenTreeRoadblockLayerProps {
  transform: Transform;
  blockers: ReadonlyArray<FallenTreeRoadblock>;
}

interface SurvivorBestRouteLayerProps {
  transform: Transform;
  route: SurvivorBestRoute;
}

function SurvivorBestRouteLayer({ transform, route }: SurvivorBestRouteLayerProps) {
  const blockedPoints = route.blockedPath
    .map((p) => {
      const { sx, sy } = worldToScreen(p.x, p.y, transform);
      return `${sx.toFixed(1)},${sy.toFixed(1)}`;
    })
    .join(" ");
  const reachablePoints = route.reachablePath
    .map((p) => {
      const { sx, sy } = worldToScreen(p.x, p.y, transform);
      return `${sx.toFixed(1)},${sy.toFixed(1)}`;
    })
    .join(" ");
  const start = worldToScreen(route.blockedPath[0].x, route.blockedPath[0].y, transform);
  const end = worldToScreen(
    route.blockedPath[route.blockedPath.length - 1].x,
    route.blockedPath[route.blockedPath.length - 1].y,
    transform,
  );
  const chargingBase = worldToScreen(route.chargingBase.x, route.chargingBase.y, transform);
  const survivor = worldToScreen(route.survivorPoint.x, route.survivorPoint.y, transform);
  const obstacle = worldToScreen(route.blockedObstacle.x, route.blockedObstacle.y, transform);

  const startWorld = route.blockedPath[0];
  const endWorld = route.blockedPath[route.blockedPath.length - 1];
  const chargeCtrl1 = worldToScreen(route.chargingBase.x + 2.8, route.chargingBase.y + 11.0, transform);
  const chargeCtrl2 = worldToScreen(startWorld.x - 4.2, startWorld.y - 8.0, transform);
  const chargeToRoadPath = `M ${chargingBase.sx.toFixed(1)} ${chargingBase.sy.toFixed(1)} C ${chargeCtrl1.sx.toFixed(1)} ${chargeCtrl1.sy.toFixed(1)}, ${chargeCtrl2.sx.toFixed(1)} ${chargeCtrl2.sy.toFixed(1)}, ${start.sx.toFixed(1)} ${start.sy.toFixed(1)}`;

  const survivorCtrl1 = worldToScreen(endWorld.x + 1.1, endWorld.y + 5.0, transform);
  const survivorCtrl2 = worldToScreen(route.survivorPoint.x - 2.6, route.survivorPoint.y - 5.7, transform);
  const roadToSurvivorPath = `M ${end.sx.toFixed(1)} ${end.sy.toFixed(1)} C ${survivorCtrl1.sx.toFixed(1)} ${survivorCtrl1.sy.toFixed(1)}, ${survivorCtrl2.sx.toFixed(1)} ${survivorCtrl2.sy.toFixed(1)}, ${survivor.sx.toFixed(1)} ${survivor.sy.toFixed(1)}`;

  const blockedLabelAnchor = worldToScreen(route.blockedPath[4].x, route.blockedPath[4].y, transform);
  const recommendedLabelAnchor = worldToScreen(route.reachablePath[7].x, route.reachablePath[7].y, transform);

  const lane = Math.max(4, Math.min(12, transform.scale * 1.25));
  const core = Math.max(2.4, lane * 0.42);
  const connectorW = Math.max(1.4, core * 0.62);

  return (
    <g pointerEvents="none">
      {/* Connector: charging base -> left-down road edge. */}
      <path
        d={chargeToRoadPath}
        fill="none"
        stroke="#60a5fa"
        strokeWidth={connectorW}
        strokeLinecap="round"
        strokeDasharray={`${Math.max(3, connectorW * 1.8)} ${Math.max(3, connectorW * 1.2)}`}
        opacity={0.78}
      >
        <animate attributeName="opacity" from="0" to="0.78" dur="380ms" fill="freeze" />
      </path>

      {/* Connector: route end -> survivor_model_17. */}
      <path
        d={roadToSurvivorPath}
        fill="none"
        stroke="#fb7185"
        strokeWidth={connectorW}
        strokeLinecap="round"
        strokeDasharray={`${Math.max(3, connectorW * 1.7)} ${Math.max(3, connectorW * 1.15)}`}
        opacity={0.78}
      >
        <animate attributeName="opacity" from="0" to="0.78" dur="520ms" fill="freeze" />
      </path>

      {/* Blocked route (red). */}
      <g opacity={0}>
        <animate attributeName="opacity" from="0" to="1" dur="500ms" fill="freeze" />
        <polyline
          points={blockedPoints}
          fill="none"
          stroke="#ef4444"
          strokeWidth={lane * 2.9}
          strokeLinecap="round"
          strokeLinejoin="round"
          opacity={0.2}
        />
        <polyline
          points={blockedPoints}
          fill="none"
          stroke="#f87171"
          strokeWidth={lane * 1.7}
          strokeLinecap="round"
          strokeLinejoin="round"
          opacity={0.4}
        />
        <polyline
          points={blockedPoints}
          fill="none"
          stroke="#ef4444"
          strokeWidth={core}
          strokeLinecap="round"
          strokeLinejoin="round"
          pathLength={1}
          strokeDasharray="1"
          strokeDashoffset={1}
          opacity={0.98}
        >
          <animate attributeName="stroke-dashoffset" from="1" to="0" dur="650ms" fill="freeze" />
        </polyline>
      </g>

      {/* Reachable route (green). */}
      <g opacity={0}>
        <animate attributeName="opacity" from="0" to="1" begin="120ms" dur="540ms" fill="freeze" />
        <polyline
          points={reachablePoints}
          fill="none"
          stroke="#a3e635"
          strokeWidth={lane * 2.7}
          strokeLinecap="round"
          strokeLinejoin="round"
          opacity={0.2}
        />
        <polyline
          points={reachablePoints}
          fill="none"
          stroke="#84cc16"
          strokeWidth={lane * 1.6}
          strokeLinecap="round"
          strokeLinejoin="round"
          opacity={0.35}
        />
        <polyline
          points={reachablePoints}
          fill="none"
          stroke="#22c55e"
          strokeWidth={core}
          strokeLinecap="round"
          strokeLinejoin="round"
          pathLength={1}
          strokeDasharray="1"
          strokeDashoffset={1}
          opacity={0.98}
        >
          <animate attributeName="stroke-dashoffset" from="1" to="0" begin="120ms" dur="760ms" fill="freeze" />
        </polyline>
      </g>

      <g transform={`translate(${blockedLabelAnchor.sx - 12}, ${blockedLabelAnchor.sy - lane * 2.9})`} opacity={0}>
        <animate attributeName="opacity" from="0" to="1" dur="560ms" fill="freeze" />
        <rect x={0} y={0} width={96} height={20} rx={6} fill="#fff1f2" stroke="#f87171" strokeWidth={0.9} />
        <text x={48} y={14} textAnchor="middle" fontSize={11} fontWeight={700} fill="#b91c1c">
          Blocked Route
        </text>
      </g>

      <g transform={`translate(${recommendedLabelAnchor.sx + 10}, ${recommendedLabelAnchor.sy - lane * 2.8})`} opacity={0}>
        <animate attributeName="opacity" from="0" to="1" begin="100ms" dur="620ms" fill="freeze" />
        <rect x={0} y={0} width={122} height={20} rx={6} fill="#ecfccb" stroke="#84cc16" strokeWidth={0.9} />
        <text x={61} y={14} textAnchor="middle" fontSize={11} fontWeight={700} fill="#166534">
          Recommended Route
        </text>
      </g>

      <circle cx={start.sx} cy={start.sy} r={Math.max(3, core * 0.9)} fill="#ffffff" stroke="#334155" strokeWidth={1.2} />
      <circle cx={end.sx} cy={end.sy} r={Math.max(3, core * 0.9)} fill="#ffffff" stroke="#334155" strokeWidth={1.2} />
      <circle cx={chargingBase.sx} cy={chargingBase.sy} r={Math.max(2.6, core * 0.72)} fill="#dbeafe" stroke="#2563eb" strokeWidth={1} opacity={0.92} />
      <circle cx={survivor.sx} cy={survivor.sy} r={Math.max(2.6, core * 0.72)} fill="#ffe4e6" stroke="#e11d48" strokeWidth={1} opacity={0.92} />

      <g transform={`translate(${obstacle.sx - lane * 1.6}, ${obstacle.sy - lane * 1.7})`}>
        <polygon points="0,12 7,0 14,12" fill="#fde047" stroke="#92400e" strokeWidth={1} />
        <text x={7} y={10} textAnchor="middle" fontSize={9} fontWeight={700} fill="#111827">
          !
        </text>
      </g>
    </g>
  );
}

function FallenTreeRoadblockLayer({
  transform,
  blockers,
}: FallenTreeRoadblockLayerProps) {
  return (
    <g pointerEvents="none">
      {blockers.map((blocker) => {
        const start = worldToScreen(blocker.start.x, blocker.start.y, transform);
        const end = worldToScreen(blocker.end.x, blocker.end.y, transform);
        const dx = end.sx - start.sx;
        const dy = end.sy - start.sy;
        const length = Math.hypot(dx, dy);
        if (length < 1) return null;

        const angleDeg = (Math.atan2(dy, dx) * 180) / Math.PI;
        const trunkWidth = Math.max(4.5, Math.min(14, transform.scale * 1.9, length * 0.6));
        const halfTrunk = trunkWidth / 2;
        const branchWidth = Math.max(2, trunkWidth * 0.42);
        const twigWidth = Math.max(1.2, branchWidth * 0.45);
        const canopyR = Math.max(6.5, trunkWidth * 1.05);
        const stumpDepth = Math.max(6, trunkWidth * 0.95);

        const toothCount = 6;
        const stumpPoints: string[] = [`0,${-halfTrunk.toFixed(2)}`];
        for (let i = 0; i < toothCount; i += 1) {
          const y = -halfTrunk + (((i + 0.5) * trunkWidth) / toothCount);
          const x = i % 2 === 0 ? -stumpDepth : -stumpDepth * 0.52;
          stumpPoints.push(`${x.toFixed(2)},${y.toFixed(2)}`);
        }
        stumpPoints.push(`0,${halfTrunk.toFixed(2)}`);

        const crowns = [
          { id: "upper_a", baseT: 0.23, baseY: -0.08, tipT: 0.33, tipY: -2.15, r: 0.95, c0: "#95c963", c1: "#74b34a", c2: "#5a973d" },
          { id: "upper_b", baseT: 0.44, baseY: -0.12, tipT: 0.54, tipY: -2.65, r: 1.14, c0: "#7db34f", c1: "#66a845", c2: "#4f8f35" },
          { id: "upper_c", baseT: 0.67, baseY: -0.06, tipT: 0.77, tipY: -2.25, r: 1.0, c0: "#74b048", c1: "#5ea03f", c2: "#4a8532" },
          { id: "lower_a", baseT: 0.33, baseY: 0.1, tipT: 0.42, tipY: 2.08, r: 0.92, c0: "#76b64d", c1: "#65a944", c2: "#4e8c35" },
          { id: "lower_b", baseT: 0.57, baseY: 0.14, tipT: 0.67, tipY: 2.48, r: 1.08, c0: "#7fbe53", c1: "#6aad47", c2: "#54963a" },
        ] as const;

        const fallenLeaves = [
          { x: length * 0.2, y: trunkWidth * 3.35, rot: -18, w: trunkWidth * 1.18, h: trunkWidth * 0.6 },
          { x: length * 0.54, y: trunkWidth * 3.52, rot: 12, w: trunkWidth * 1.1, h: trunkWidth * 0.56 },
          { x: length * 0.78, y: trunkWidth * 3.3, rot: -8, w: trunkWidth * 0.95, h: trunkWidth * 0.5 },
        ] as const;

        return (
          <g key={blocker.id} filter="url(#softShadow)">
            <title>{blocker.label}</title>
            <g transform={`translate(${start.sx}, ${start.sy}) rotate(${angleDeg})`}>
              <line
                x1={0}
                y1={0}
                x2={length}
                y2={0}
                stroke="#7b5840"
                strokeWidth={trunkWidth}
                strokeLinecap="round"
                opacity={0.98}
              />
              <line
                x1={0}
                y1={-trunkWidth * 0.15}
                x2={length}
                y2={-trunkWidth * 0.1}
                stroke="#9a6f4c"
                strokeWidth={Math.max(1.4, trunkWidth * 0.24)}
                strokeLinecap="round"
                opacity={0.75}
              />
              {[0.24, 0.47, 0.7, 0.86].map((t, i) => {
                const x = length * t;
                const barkHalf = trunkWidth * (0.3 + (i % 2) * 0.08);
                return (
                  <line
                    key={`trunk-groove-${blocker.id}-${i}`}
                    x1={x}
                    y1={-barkHalf}
                    x2={x}
                    y2={barkHalf}
                    stroke="#5b3c28"
                    strokeWidth={1.05}
                    strokeLinecap="round"
                    opacity={0.45}
                  />
                );
              })}

              <polygon
                points={stumpPoints.join(" ")}
                fill="#d3b28d"
                stroke="#7e5b3f"
                strokeWidth={1}
                opacity={0.95}
              />
              <line
                x1={-stumpDepth * 0.78}
                y1={0}
                x2={-stumpDepth * 0.12}
                y2={0}
                stroke="#a47b52"
                strokeWidth={1}
                strokeLinecap="round"
                opacity={0.7}
              />

              {crowns.map((crown) => {
                const bx = length * crown.baseT;
                const by = trunkWidth * crown.baseY;
                const tx = length * crown.tipT;
                const ty = trunkWidth * crown.tipY;
                const cr = canopyR * crown.r;
                return (
                  <g key={`crown-${blocker.id}-${crown.id}`}>
                    <line
                      x1={bx}
                      y1={by}
                      x2={tx}
                      y2={ty}
                      stroke="#7d5a3f"
                      strokeWidth={branchWidth}
                      strokeLinecap="round"
                    />
                    <line
                      x1={tx - cr * 0.22}
                      y1={ty + cr * 0.18}
                      x2={tx + cr * 0.48}
                      y2={ty - cr * 0.44}
                      stroke="#7d5a3f"
                      strokeWidth={twigWidth}
                      strokeLinecap="round"
                      opacity={0.8}
                    />
                    <g transform={`translate(${tx}, ${ty})`} opacity={0.98}>
                      <circle cx={0} cy={0} r={cr} fill={crown.c0} />
                      <circle cx={-cr * 0.56} cy={cr * 0.11} r={cr * 0.72} fill={crown.c1} />
                      <circle cx={cr * 0.61} cy={-cr * 0.08} r={cr * 0.64} fill={crown.c2} />
                      <circle cx={-cr * 0.08} cy={-cr * 0.62} r={cr * 0.53} fill={crown.c1} />
                    </g>
                  </g>
                );
              })}

              {fallenLeaves.map((leaf, i) => (
                <g
                  key={`leaf-${blocker.id}-${i}`}
                  transform={`translate(${leaf.x}, ${leaf.y}) rotate(${leaf.rot})`}
                  opacity={0.9}
                >
                  <ellipse cx={0} cy={0} rx={leaf.w / 2} ry={leaf.h / 2} fill="#78b64b" />
                  <line
                    x1={-leaf.w * 0.34}
                    y1={0}
                    x2={leaf.w * 0.28}
                    y2={0}
                    stroke="#5a913c"
                    strokeWidth={1}
                    strokeLinecap="round"
                  />
                  <line
                    x1={leaf.w * 0.28}
                    y1={0}
                    x2={leaf.w * 0.44}
                    y2={leaf.h * 0.2}
                    stroke="#5a913c"
                    strokeWidth={0.9}
                    strokeLinecap="round"
                  />
                </g>
              ))}
            </g>
          </g>
        );
      })}
    </g>
  );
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
  onOpenBioRadar: (s: { id: string; x: number; y: number }) => void;
  onOpenThermalVideo: (id: string) => void;
  popupRef: React.RefObject<HTMLDivElement>;
}

function EntityPopup({ entity, transform, svgEl, onClose, onOpenBioRadar, onOpenThermalVideo, popupRef }: EntityPopupProps) {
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
    // Match the SVG's preserveAspectRatio="xMinYMid meet": xMin means no
    // left padding (extra space goes to the right), YMid centers vertically.
    if (cssAspect > vbAspect) {
      cssScale = rect.height / VIEW_H;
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
      <EntityPopupBody entity={entity} onOpenBioRadar={onOpenBioRadar} onOpenThermalVideo={onOpenThermalVideo} />
    </div>
  );
}

function EntityPopupBody({
  entity,
  onOpenBioRadar,
  onOpenThermalVideo,
}: {
  entity: Entity;
  onOpenBioRadar: (s: { id: string; x: number; y: number }) => void;
  onOpenThermalVideo: (id: string) => void;
}) {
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
    const hasBioRadar = BIO_RADAR_SURVIVOR_IDS.has(s.id);
    return (
      <div>
        <Header title={s.id} subtitle="Survivor" />
        <Row k="id" v={s.id} />
        <Row k="x / y" v={`${s.x.toFixed(2)} / ${s.y.toFixed(2)} m`} />
        <Row k="discovered" v={s.discovered ? "yes" : "no"} />
        {s.timeFound != null && (
          <Row k="found at" v={new Date(s.timeFound).toLocaleTimeString()} />
        )}
        {hasBioRadar && (
          <BioRadarRow onClick={() => onOpenBioRadar({ id: s.id, x: s.x, y: s.y })} />
        )}
        {!NO_THERMAL_BUTTON_IDS.has(s.id) && (
          <ThermalScanRow onClick={() => onOpenThermalVideo(s.id)} />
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

function BioRadarRow({ onClick }: { onClick: () => void }) {
  return (
    <button
      type="button"
      onClick={onClick}
      style={{
        marginTop: 8,
        width: "100%",
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 8,
        padding: "8px 10px",
        borderRadius: 6,
        border: "1px solid #bfdbfe",
        background: "linear-gradient(90deg, #eff6ff 0%, #fef2f2 100%)",
        color: "#0f172a",
        fontFamily: "ui-sans-serif, sans-serif",
        fontSize: 12,
        fontWeight: 600,
        cursor: "pointer",
      }}
    >
      <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
        <span
          aria-hidden
          style={{
            display: "inline-block",
            width: 8,
            height: 8,
            borderRadius: "50%",
            background: "#ef4444",
            boxShadow: "0 0 0 3px rgba(239,68,68,0.25)",
          }}
        />
        Bio-Radar Scan Results
      </span>
      <span style={{ color: "#64748b", fontSize: 14, lineHeight: 1 }}>›</span>
    </button>
  );
}

function ThermalScanRow({ onClick }: { onClick: () => void }) {
  return (
    <button
      type="button"
      onClick={onClick}
      style={{
        marginTop: 6,
        width: "100%",
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 8,
        padding: "8px 10px",
        borderRadius: 6,
        border: "1px solid #fed7aa",
        background: "linear-gradient(90deg, #fff7ed 0%, #fffbeb 100%)",
        color: "#0f172a",
        fontFamily: "ui-sans-serif, sans-serif",
        fontSize: 12,
        fontWeight: 600,
        cursor: "pointer",
      }}
    >
      <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
        <span
          aria-hidden
          style={{
            display: "inline-block",
            width: 8,
            height: 8,
            borderRadius: "50%",
            background: "#f97316",
            boxShadow: "0 0 0 3px rgba(249,115,22,0.25)",
          }}
        />
        Thermal Imaging Scan Result
      </span>
      <span style={{ color: "#64748b", fontSize: 14, lineHeight: 1 }}>›</span>
    </button>
  );
}

// ── Collapsed-building overlay ─────────────────────────────────────────
// Deterministic rubble detail painted inside each building footprint:
// caved-in dark patches, rim highlights, crack lines, and dust specks.
// Seeded off the building name so every building keeps the same "damage
// pattern" across re-renders, but neighbouring buildings look different.
// Everything is clamped inside the footprint rect — size/shape unchanged.

function fnv1a(s: string): number {
    let h = 0x811c9dc5;
    for (let i = 0; i < s.length; i++) {
        h ^= s.charCodeAt(i);
        h = Math.imul(h, 0x01000193);
    }
    return h >>> 0;
}

function mulberry32(a: number): () => number {
    return () => {
        a = (a + 0x6D2B79F5) | 0;
        let t = Math.imul(a ^ (a >>> 15), 1 | a);
        t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
}

function CollapsedOverlay({
    name,
    w,
    h,
    strokeColor,
}: {
    name: string;
    w: number;
    h: number;
    strokeColor: string;
}) {
    // Too small to draw meaningful damage — bail out and let the base
    // roof + grain carry the look at far zoom.
    if (Math.min(w, h) < 4) return null;

    const rand = mulberry32(fnv1a(name));
    const halfW = w / 2;
    const halfH = h / 2;
    const margin = Math.min(w, h) * 0.08;
    const usableW = w - 2 * margin;
    const usableH = h - 2 * margin;

    const els: JSX.Element[] = [];

    // --- Caved-in patches: irregular dark ellipses indicating collapsed
    //     roof sections. Density scales with footprint area.
    const area = w * h;
    const nHoles = Math.max(1, Math.min(5, Math.round(area / 900) + 1));
    for (let i = 0; i < nHoles; i++) {
        const cx = -halfW + margin + rand() * usableW;
        const cy = -halfH + margin + rand() * usableH;
        const base = Math.min(w, h);
        const rx = base * (0.08 + rand() * 0.12);
        const ry = rx * (0.55 + rand() * 0.6);
        const rot = rand() * 180;
        // Darker core + thin rim highlight (exposed interior edge).
        els.push(
            <ellipse
                key={`hole-${i}`}
                cx={cx}
                cy={cy}
                rx={rx}
                ry={ry}
                transform={`rotate(${rot.toFixed(1)} ${cx.toFixed(2)} ${cy.toFixed(2)})`}
                fill="#1a1612"
                fillOpacity={0.55}
                pointerEvents="none"
            />,
        );
        els.push(
            <ellipse
                key={`hole-rim-${i}`}
                cx={cx}
                cy={cy}
                rx={rx}
                ry={ry}
                transform={`rotate(${rot.toFixed(1)} ${cx.toFixed(2)} ${cy.toFixed(2)})`}
                fill="none"
                stroke={strokeColor}
                strokeOpacity={0.7}
                strokeWidth={0.4}
                pointerEvents="none"
            />,
        );
    }

    // --- Crack lines: jagged polylines walking across the roof. Fewer
    //     on small footprints so they don't saturate.
    const nCracks = Math.min(3, Math.max(1, Math.floor(Math.min(w, h) / 10)));
    for (let i = 0; i < nCracks; i++) {
        const horizontal = rand() > 0.5;
        const segments = 4 + Math.floor(rand() * 3);
        const pts: string[] = [];
        for (let s = 0; s <= segments; s++) {
            const t = s / segments;
            let x: number;
            let y: number;
            if (horizontal) {
                const startY = -halfH + margin + rand() * usableH;
                x = -halfW + margin + t * usableW;
                y = startY + (rand() - 0.5) * h * 0.18;
            } else {
                const startX = -halfW + margin + rand() * usableW;
                y = -halfH + margin + t * usableH;
                x = startX + (rand() - 0.5) * w * 0.18;
            }
            // Clamp inside the rect so cracks never leak past the edge.
            x = Math.max(-halfW + 0.5, Math.min(halfW - 0.5, x));
            y = Math.max(-halfH + 0.5, Math.min(halfH - 0.5, y));
            pts.push(`${x.toFixed(2)},${y.toFixed(2)}`);
        }
        els.push(
            <polyline
                key={`crack-${i}`}
                points={pts.join(" ")}
                fill="none"
                stroke="#120e08"
                strokeOpacity={0.6}
                strokeWidth={0.5}
                strokeLinecap="round"
                strokeLinejoin="round"
                pointerEvents="none"
            />,
        );
    }

    // --- Debris specks: small darker dots scattered across the roof for
    //     chunk-of-rubble texture. Handful per building.
    const nSpecks = Math.min(12, Math.max(4, Math.round(area / 400)));
    for (let i = 0; i < nSpecks; i++) {
        const cx = -halfW + margin + rand() * usableW;
        const cy = -halfH + margin + rand() * usableH;
        const r = 0.3 + rand() * 0.7;
        els.push(
            <circle
                key={`speck-${i}`}
                cx={cx}
                cy={cy}
                r={r}
                fill={strokeColor}
                fillOpacity={0.55}
                pointerEvents="none"
            />,
        );
    }

    return <>{els}</>;
}

// ── Industrial rooftop block ───────────────────────────────────────────
// A small raised mass (stairwell / mechanical housing) sitting flush
// against one of the four edges of an industrial building. Makes the
// otherwise-flat slab read as having altitude variation without changing
// the footprint — the block is always contained inside the rect. Edge,
// size, and placement along the edge are seeded from the name so each
// industrial building has its own stable configuration.

function IndustrialRooftopBlock({
    name,
    w,
    h,
    fillColor,
    strokeColor,
}: {
    name: string;
    w: number;
    h: number;
    fillColor: string;
    strokeColor: string;
}) {
    // Too small to read as a distinct block — skip.
    if (Math.min(w, h) < 6) return null;

    const rand = mulberry32(fnv1a(name + ":rooftop"));
    const edge = Math.floor(rand() * 4); // 0=top 1=right 2=bottom 3=left
    const alongFactor = 0.55 + rand() * 0.25; // 0.55–0.80
    const acrossFactor = 0.40 + rand() * 0.18; // 0.40–0.58

    let bx: number;
    let by: number;
    let bw: number;
    let bh: number;
    if (edge === 0 || edge === 2) {
        bw = w * alongFactor;
        bh = h * acrossFactor;
        const cx = -w / 2 + bw / 2 + rand() * (w - bw);
        bx = cx - bw / 2;
        by = edge === 0 ? -h / 2 : h / 2 - bh;
    } else {
        bw = w * acrossFactor;
        bh = h * alongFactor;
        const cy = -h / 2 + bh / 2 + rand() * (h - bh);
        by = cy - bh / 2;
        bx = edge === 3 ? -w / 2 : w / 2 - bw;
    }

    // Cast shadow from the raised block onto the lower roof — offset SE
    // to match the global NW→SE light direction. Clipped softly by low
    // alpha so it just adds lift without looking stamped on.
    const shadowDX = Math.max(0.8, Math.min(w, h) * 0.06);
    const shadowDY = shadowDX * 1.1;

    return (
        <>
            <rect
                x={bx + shadowDX}
                y={by + shadowDY}
                width={bw}
                height={bh}
                fill="#000"
                fillOpacity={0.32}
                pointerEvents="none"
            />
            {/* Raised mass — slightly darker than the base roof so it
                reads as a taller structure catching less of the roof's
                ambient light on its vertical walls. */}
            <rect
                x={bx}
                y={by}
                width={bw}
                height={bh}
                fill={fillColor}
                stroke={strokeColor}
                strokeWidth={0.6}
                strokeOpacity={0.95}
                pointerEvents="none"
            />
            {/* Directional shade on the raised mass — darker toward SE,
                lighter toward NW — so the block itself also picks up
                the scene's light direction. */}
            <rect
                x={bx}
                y={by}
                width={bw}
                height={bh}
                fill="url(#buildingShade)"
                pointerEvents="none"
            />
            {/* Collapsed detail on the raised mass — partial caved-in
                patches, cracks, and debris specks scaled to the block's
                own footprint. Translate into the block's local frame so
                CollapsedOverlay (which centers on origin) clamps all
                detail inside the block's rectangle. */}
            <g transform={`translate(${(bx + bw / 2).toFixed(2)} ${(by + bh / 2).toFixed(2)})`}>
                <CollapsedOverlay
                    name={name + ":block"}
                    w={bw}
                    h={bh}
                    strokeColor={strokeColor}
                />
            </g>
            {/* NW highlight seam — thin light line along the top and
                left edges of the block, hinting a lit vertical face. */}
            <path
                d={`M ${(bx).toFixed(2)} ${(by + bh).toFixed(2)} L ${(bx).toFixed(2)} ${(by).toFixed(2)} L ${(bx + bw).toFixed(2)} ${(by).toFixed(2)}`}
                fill="none"
                stroke="#ffffff"
                strokeOpacity={0.28}
                strokeWidth={0.5}
                pointerEvents="none"
            />
        </>
    );
}
