import type { MapData } from "./telemetry";

export interface Bounds {
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
}

export interface Projection {
  bounds: Bounds;
  width: number;
  height: number;
  pad: number;
}

// Mirrors scripts/generate_top_view_map.py:to_screen so the 2D layer,
// building overlay, and live drones all share one coordinate convention.
export function computeBounds(map: MapData, margin = 10): Bounds {
  const xs: number[] = [];
  const ys: number[] = [];
  for (const b of map.building_models || []) {
    xs.push(b.coordinates[0]);
    ys.push(b.coordinates[1]);
  }
  for (const s of map.survivor_models || []) {
    xs.push(s.coordinates[0]);
    ys.push(s.coordinates[1]);
  }
  if (xs.length === 0) {
    xs.push(-50, 50);
    ys.push(-50, 50);
  }
  return {
    minX: Math.min(...xs) - margin,
    maxX: Math.max(...xs) + margin,
    minY: Math.min(...ys) - margin,
    maxY: Math.max(...ys) + margin,
  };
}

export function toScreen(x: number, y: number, p: Projection): { sx: number; sy: number } {
  const { bounds, width, height, pad } = p;
  const scaleX = (width - 2 * pad) / (bounds.maxX - bounds.minX || 1);
  const scaleY = (height - 2 * pad) / (bounds.maxY - bounds.minY || 1);
  const sx = pad + (x - bounds.minX) * scaleX;
  // Flip Y for standard top-view orientation.
  const sy = height - pad - (y - bounds.minY) * scaleY;
  return { sx, sy };
}
