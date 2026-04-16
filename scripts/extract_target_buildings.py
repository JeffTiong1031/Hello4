#!/usr/bin/env python3
import argparse
import json
import math
import xml.etree.ElementTree as ET
from pathlib import Path


def pose_xyz(pose_text: str) -> list[float]:
    values = (pose_text or "0 0 0").strip().split()
    padded = (values + ["0", "0", "0"])[:3]
    return [float(padded[0]), float(padded[1]), float(padded[2])]


def contains_any(text: str, keywords: list[str]) -> bool:
    text_l = text.lower()
    return any(k in text_l for k in keywords)


def extract_entities(world_file: Path) -> tuple[list[dict], list[dict]]:
    root = ET.parse(world_file).getroot()
    world = root.find("world")
    if world is None:
        raise ValueError("No <world> element found in SDF file")

    models = []
    includes = []

    for model in world.findall("model"):
        name = model.get("name", "")
        x, y, z = pose_xyz(model.findtext("pose"))
        models.append(
            {
                "name": name,
                "coordinates": [x, y, z],
                "source": "model",
                "uri": None,
            }
        )

    for include in world.findall("include"):
        name = (include.findtext("name") or "").strip()
        uri = (include.findtext("uri") or "").strip()
        x, y, z = pose_xyz(include.findtext("pose"))
        includes.append(
            {
                "name": name,
                "coordinates": [x, y, z],
                "source": "include",
                "uri": uri,
            }
        )

    return models, includes


def load_roads(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    roads: list[dict] = []
    required = {"name", "cx", "cy", "length", "width", "yaw"}
    for item in data:
        if not isinstance(item, dict):
            continue
        if not required.issubset(item.keys()):
            continue
        roads.append(
            {
                "name": item["name"],
                "cx": float(item["cx"]),
                "cy": float(item["cy"]),
                "length": float(item["length"]),
                "width": float(item["width"]),
                "yaw": float(item["yaw"]),
            }
        )
    return roads


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Extract building/survivor coordinates and nearby target buildings from an SDF world file."
    )
    parser.add_argument(
        "--world",
        default="world/disaster_zone_newest.sdf",
        help="Path to SDF world file",
    )
    parser.add_argument(
        "--output",
        default="world/target_buildings.json",
        help="Path to output JSON file",
    )
    parser.add_argument(
        "--near-threshold",
        type=float,
        default=35.0,
        help="XY distance threshold (meters) to classify target buildings near survivors",
    )
    parser.add_argument(
        "--roads-json",
        default="world/curved_roads.json",
        help="Optional JSON file containing road segments to include in output",
    )
    args = parser.parse_args()

    world_file = Path(args.world)
    output_file = Path(args.output)
    roads_json = Path(args.roads_json)
    models, includes = extract_entities(world_file)

    # Building keywords include common naming variants seen in this world.
    building_keywords = ["building", "bldg", "house", "station", "industrial", "office", "charging"]
    survivor_keywords = ["survivor"]

    all_entities = models + includes
    building_models = [
        e
        for e in all_entities
        if contains_any(f"{e['name']} {e['uri'] or ''}", building_keywords)
    ]
    survivor_models = [
        e
        for e in all_entities
        if contains_any(f"{e['name']} {e['uri'] or ''}", survivor_keywords)
    ]

    target_buildings = []
    target_idx = 1

    for building in building_models:
        bx, by, bz = building["coordinates"]
        nearest = None
        nearest_dist = float("inf")

        for survivor in survivor_models:
            sx, sy, _ = survivor["coordinates"]
            dist = math.hypot(bx - sx, by - sy)
            if dist < nearest_dist:
                nearest_dist = dist
                nearest = survivor

        if nearest is None:
            continue

        if nearest_dist <= args.near_threshold:
            target_buildings.append(
                {
                    "target_name": f"target_building_{target_idx}",
                    "building_name": building["name"],
                    "building_coordinates": building["coordinates"],
                    "nearest_survivor_name": nearest["name"],
                    "nearest_survivor_coordinates": nearest["coordinates"],
                    "distance_xy_m": round(nearest_dist, 3),
                }
            )
            target_idx += 1

    payload = {
        "world_file": str(world_file),
        "near_threshold_m": args.near_threshold,
        "roads": load_roads(roads_json),
        "building_models": building_models,
        "survivor_models": survivor_models,
        "target_buildings": target_buildings,
    }

    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    print(f"Saved: {output_file}")
    print(f"Building models: {len(building_models)}")
    print(f"Survivor models: {len(survivor_models)}")
    print(f"Target buildings: {len(target_buildings)}")
    print(f"Road segments: {len(payload['roads'])}")


if __name__ == "__main__":
    main()
