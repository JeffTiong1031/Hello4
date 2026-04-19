import type { Building } from "./telemetry";

export type BuildingCategory =
  | "office"
  | "charging"
  | "house"
  | "industrial"
  | "police"
  | "fire"
  | "unknown";

export interface BuildingFootprint {
  name: string;
  category: BuildingCategory;
  label: string;
  x: number;
  y: number;
  width: number; // along world X (east)
  depth: number; // along world Y (north)
  yaw: number;
  height: number;
}

interface CategoryDef {
  match: (name: string) => boolean;
  category: BuildingCategory;
  size: [number, number];
  label: string;
}

// Name-based defaults tuned to the disaster zone world. Exact geometry for
// every model isn't available as a clean footprint in the JSON, so we use
// category-scaled rectangles so the map still reads as an actual top-view.
const CATEGORY_DEFS: CategoryDef[] = [
  { match: (n) => n.startsWith("charging_center"), category: "charging", size: [8, 8], label: "Charging" },
  { match: (n) => n.startsWith("bldg_office"), category: "office", size: [6, 8], label: "Office" },
  { match: (n) => n.startsWith("collapsed_industrial"), category: "industrial", size: [18, 12], label: "Industrial (collapsed)" },
  { match: (n) => n.startsWith("collapsed_police_station"), category: "police", size: [12, 10], label: "Police (collapsed)" },
  { match: (n) => n.startsWith("collapsed_fire_station"), category: "fire", size: [12, 10], label: "Fire Station (collapsed)" },
  { match: (n) => n.startsWith("collapsed_house"), category: "house", size: [10, 8], label: "House (collapsed)" },
  { match: (n) => n.startsWith("indian_house"), category: "house", size: [6, 6], label: "House" },
  { match: (n) => n === "house" || n.startsWith("house_"), category: "house", size: [8, 6], label: "House" },
];

export const CATEGORY_COLORS: Record<BuildingCategory, { fill: string; stroke: string }> = {
  charging: { fill: "#0ea5e9", stroke: "#0369a1" },
  office: { fill: "#6366f1", stroke: "#3730a3" },
  house: { fill: "#94a3b8", stroke: "#475569" },
  industrial: { fill: "#f97316", stroke: "#9a3412" },
  police: { fill: "#1e40af", stroke: "#1e3a8a" },
  fire: { fill: "#dc2626", stroke: "#7f1d1d" },
  unknown: { fill: "#64748b", stroke: "#334155" },
};

export function classifyBuilding(b: Building): BuildingFootprint {
  const name = b.name;
  for (const def of CATEGORY_DEFS) {
    if (def.match(name)) {
      return {
        name,
        category: def.category,
        label: def.label,
        x: b.coordinates[0],
        y: b.coordinates[1],
        width: def.size[0],
        depth: def.size[1],
        yaw: 0,
        height: b.coordinates[2] ?? 0,
      };
    }
  }
  return {
    name,
    category: "unknown",
    label: name,
    x: b.coordinates[0],
    y: b.coordinates[1],
    width: 6,
    depth: 6,
    yaw: 0,
    height: b.coordinates[2] ?? 0,
  };
}
