#!/usr/bin/env python3
"""Transform disaster_zone_newest.sdf → disaster_zone_new.sdf.

Changes applied (charging centres untouched):
  1. Rename <world name='disaster_zone_newest'> → 'disaster_zone_new'
  2. Reposition every building / scenery model to the new urban-grid layout.
  3. Move cylinder to a safe in-bounds location.
    4. Replace ALL survivor <include> blocks with configured survivor placements.
  5. Replace the auto-generated road section (road_curve_*) with the
     freshly regenerated curved_roads_models.sdf.inc.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

# ── paths ──────────────────────────────────────────────────────────────────
REPO = Path(__file__).resolve().parent.parent
SRC  = REPO / "world" / "disaster_zone_newest.sdf"
DST  = REPO / "world" / "disaster_zone_new.sdf"
INC  = REPO / "world" / "curved_roads_models.sdf.inc"


# ── new building poses (world-frame x y z roll pitch yaw) ─────────────────
#
# Grid layout
#   N-S road centrelines: x = -20, 18, 60, 108, 138
#   E-W road centrelines: y =  70, 38,  5, -30, -38, -68
#
# Available column centres (8 m from N-S roads):
#   Col-A: x ∈ [-12, 10]   (between x=-20 and x=18)
#   Col-B: x ∈ [ 26, 52]   (between x= 18 and x=60)
#   Col-C: x ∈ [ 68,100]   (between x= 60 and x=108)
#   Col-D: x ∈ [116,130]   (between x=108 and x=138)
#
# Available row centres (8 m from E-W roads):
#   Row-1 (top):       y ∈ [46, 62]   (between y=38 and y=70)
#   Row-2 (mid-upper): y ∈ [-22,  0]  (between y=-30 and y=5)
#   Row-3 (bottom):    y ∈ [-60,-46]  (between y=-68 and y=-38)
#   Inter-loop zone:   y ∈ [13, 30]   (between y=5 and y=38, N-S roads only)
#
BUILDING_POSES: dict[str, str] = {
    # ── Row-1 / Col-A ──────────────────────────────────────────────────────
    "indian_house":              "-3 52 3 2.6645352591003757e-15 0 0",
    "collapsed_house_4":         "6 58 3 0 0 0",

    # ── Row-1 / Col-B ──────────────────────────────────────────────────────
    "house":                     "26 52 2 2.6645352591003757e-15 0 0",
    "house_1":                   "36 57 2 2.6645352591003757e-15 0 0",
    "house_4":                   "36 62 2 2.6645352591003757e-15 0 0",
    "house_2":                   "44 54 2 2.6645352591003757e-15 0 0",

    # ── Row-1 / Col-C ──────────────────────────────────────────────────────
    "house_3":                   "68 54 2 2.6645352591003757e-15 0 0",
    "house_5":                   "80 48 2 2.6645352591003757e-15 0 0",
    "collapsed_industrial_1_1":  "91 57 0.5 0 0 0",

    # ── Row-1 / Col-D ──────────────────────────────────────────────────────
    "house_6":                   "116 52 2 2.6645352591003757e-15 0 0",
    "indian_house_4":            "124 57 3 2.6645352591003757e-15 0 0",

    # ── Row-2 / Col-A ──────────────────────────────────────────────────────
    "collapsed_fire_station":    "0 -10 3 0 0 0",
    "collapsed_industrial":      "-6 -20 0.5 0 0 0",

    # ── Row-2 / Col-B ──────────────────────────────────────────────────────
    "collapsed_police_station":  "28 -8 3 0 0 0",
    "indian_house_1_1":          "40 -20 3 2.6645352591003757e-15 0 0",

    # ── Row-2 / Col-C ──────────────────────────────────────────────────────
    "collapsed_industrial_1":    "68 -8 0.5 0 0 0",
    "collapsed_industrial_2":    "82 -18 0.5 0 0 0",
    "indian_house_2":            "94 -8 3 2.6645352591003757e-15 0 0",

    # ── Row-2 / Col-D ──────────────────────────────────────────────────────
    "collapsed_police_station_1":"116 -10 3 0 0 0",
    "indian_house_3":            "126 -20 3 2.6645352591003757e-15 0 0",

    # ── Row-3 / Col-A ──────────────────────────────────────────────────────
    "collapsed_house":           "4 -46 3 0 0 0",
    "collapsed_industrial_1_3":  "-4 -58 0.5 0 0 0",

    # ── Row-3 / Col-B ──────────────────────────────────────────────────────
    "indian_house_1":            "30 -46 3 2.6645352591003757e-15 0 0",
    "collapsed_house_2":         "42 -56 3 0 0 0",
    "collapsed_police_station_2":"50 -48 3 0 0 0",

    # ── Row-3 / Col-C ──────────────────────────────────────────────────────
    "collapsed_police_station_3":"70 -48 3 0 0 0",
    "bldg_office_1":             "80 -56 0 0 0 0",
    "collapsed_industrial_1_2":  "92 -48 0.5 0 0 0",

    # ── Row-3 / Col-D ──────────────────────────────────────────────────────
    "collapsed_fire_station_1":  "118 -48 3 0 0 0",
    "collapsed_fire_station_1_1":"126 -57 3 0 0 0",

    # ── Inter-loop zone (y 13–30, clear of N-S roads) ─────────────────────
    "collapsed_house_3":         "120 22 3 0 0 0",
    "city_terrain_1":            "62 22 0 0 0 0",

    # ── Other scenery ──────────────────────────────────────────────────────
    # moved above top road (y=70) so it sits in the NW open space
    "cylinder":                  "10 76 0.5 0 0 0",

    # remaining named buildings placed in available block space
    "collapsed_industrial_3":    "8 -58 0.5 0 0 0",
    "collapsed_house_3":         "120 22 3 0 0 0",   # duplicate key handled below
    "collapsed_fire_station":    "0 -10 3 0 0 0",    # duplicate for safety
    "collapsed_police_station":  "28 -8 3 0 0 0",    # duplicate for safety
}

# De-duplicate (Python keeps last assignment; already unique above, but just in case)
# Non-terrain world-space objects translated by (-5, -5). city_terrain_1 is
# explicitly pinned and never shifted, per the terrain-fixed requirement.
BUILDING_POSES = {
    "indian_house":              "-15 57 3 2.6645352591003757e-15 0 0",
    "collapsed_house_4":         "64.39 49.04 3 0 0 0",
    "collapsed_house_4_1":       "89.48 52.15 3 0 0 0",
    "house":                     "-15 23 2 2.6645352591003757e-15 0 0",
    "house_1":                   "-7 23 2 2.6645352591003757e-15 0 0",
    "house_4":                   "-7 15 2 2.6645352591003757e-15 0 0",
    "house_2":                   "1 23 2 2.6645352591003757e-15 0 0",
    "house_3":                   "-15 15 2 2.6645352591003757e-15 0 0",
    "collapsed_industrial_1_1":  "-1 47 0.5 0 0 0",
    "house_6":                   "1 15 2 2.6645352591003757e-15 0 0",
    "indian_house_4":            "117 -8.68 3 2.6645352591003757e-15 0 0",
    "collapsed_industrial":      "67.79 -13.77 0.5 0 0 0",
    "collapsed_police_station":  "29.54 47 3 0 0 0",
    "indian_house_1_1":          "116.42 -29.13 3 2.6645352591003757e-15 0 0",
    "collapsed_industrial_1":    "71 20.77 0.5 0 0 0",
    "collapsed_industrial_2":    "84.94 -25.40 0.5 0 0 0",
    "indian_house_2":            "116.6 -18.86 3 2.6645352591003757e-15 0 0",
    "collapsed_police_station_1":"115.27 47 3 0 0 0",
    "indian_house_3":            "40.6 7 3 2.6645352591003757e-15 0 0",
    "indian_house_3_1":          "26.15 7.26 3 2.6645352591003757e-15 0 0",
    "indian_house_1_2":          "21.65 -10.18 3 2.6645352591003757e-15 0 0",
    "indian_house_1_2_1":        "33.51 -9.58 3 2.6645352591003757e-15 0 0",
    "indian_house_1_2_1_1":      "45.52 -10.08 3 2.6645352591003757e-15 0 0",
    "collapsed_house":           "-1 -46.7 3 0 0 0",
    "collapsed_industrial_1_3":  "-14.81 -63.06 0.5 0 0 0",
    "indian_house_1":            "21.89 -27.85 3 2.6645352591003757e-15 0 0",
    "indian_house_1_3":          "33.77 -26.56 3 2.6645352591003757e-15 0 0",
    "indian_house_1_3_1":        "46.22 -26.84 3 2.6645352591003757e-15 0 0",
    "collapsed_house_2":         "121 15 3 0 0 0",
    "collapsed_police_station_2":"29 -59 3 0 0 0",
    "collapsed_police_station_3":"-4.38 -23.36 3 0 0 0",
    "bldg_office_1":             "119 -57 0 0 0 0",
    "collapsed_industrial_1_2":  "87 7 0.5 0 0 0",
    "collapsed_fire_station_1":  "33.04 21.88 3 0 0 0",
    "collapsed_fire_station_1_1":"79 -59 3 0 0 0",
    "collapsed_house_3":         "79 23 3 0 0 0",
    # city_terrain_1 kept fixed — NOT shifted with the -5/-5 translation.
    "city_terrain_1":            "28 46 0 0 0 0",
    "cylinder":                  "5 71 0.5 0 0 0",
    "collapsed_industrial_3":    "113.65 -55.65 0.5 0 0 0",
    # Hub pads and drone spawns — shifted to match runtime hub anchors.
    "charging_center_nw":        "-35 85 2 0 0 0",
    "charging_center_ne":        "150 85 2 0 0 0",
    "charging_center_se":        "150 -100 2 0 0 0",
    "charging_center_sw":        "-35 -100 2 0 0 0",
    "drone_nw":                  "-35 85 2.4869992329768795 -8.5445062012855555e-11 1.0395143568046034e-09 -0.0099999999999387228",
    "drone_ne":                  "150 85 2.4869998863227787 -7.3285799014430422e-11 3.6894771916582323e-10 -3.2726802546189201e-16",
    "drone_se":                  "150 -100 2.4869991567483529 -9.133450425035478e-11 7.3671019782729224e-10 -0.010000000000007758",
    "drone_sw":                  "-35 -100 2.4869992251862918 -8.5086104463878623e-11 1.0829261714452053e-09 0.030000000000117957",
}

# Create duplicate indian_house instances each time from the source world template.
MODEL_CLONES: list[tuple[str, str, str]] = [
    ("indian_house", "indian_house_3_1", BUILDING_POSES["indian_house_3_1"]),
    ("indian_house", "indian_house_1_2", BUILDING_POSES["indian_house_1_2"]),
    ("indian_house", "indian_house_1_2_1", BUILDING_POSES["indian_house_1_2_1"]),
    ("indian_house", "indian_house_1_2_1_1", BUILDING_POSES["indian_house_1_2_1_1"]),
    ("indian_house", "indian_house_1_3", BUILDING_POSES["indian_house_1_3"]),
    ("indian_house", "indian_house_1_3_1", BUILDING_POSES["indian_house_1_3_1"]),
    ("collapsed_house", "collapsed_house_4_1", BUILDING_POSES["collapsed_house_4_1"]),
]

# Remove these models from the generated world output.
MODELS_TO_DELETE = [
    "house_5",
    "collapsed_fire_station",
]


# ── 20 survivors: 12 on-road (z=2.62), 8 inside-building ────────────────
#
# Sector split (from README / lawnmower sectors): NW, NE, SW, SE.
#   - 3 road survivors per sector at z=2.62
#   - 2 inside-building survivors per sector with building-tuned z
NEW_SURVIVORS = """\
    <include>
      <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
      <name>survivor_model</name>
            <pose>-25 65 2.62 0 0 0</pose>
    </include>
    <include>
      <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
      <name>survivor_model_1</name>
            <pose>13 33 2.62 0 0 0</pose>
    </include>
    <include>
      <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
      <name>survivor_model_2</name>
            <pose>55 0 2.62 0 0 0</pose>
    </include>
    <include>
      <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
      <name>survivor_model_3</name>
            <pose>103 65 2.62 0 0 0</pose>
    </include>
    <include>
      <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
      <name>survivor_model_4</name>
            <pose>133 33 2.62 0 0 0</pose>
    </include>
    <include>
      <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
      <name>survivor_model_5</name>
            <pose>75 0 2.62 0 0 0</pose>
    </include>
    <include>
      <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
      <name>survivor_model_6</name>
            <pose>-25 -35 2.62 0 0 0</pose>
    </include>
    <include>
      <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
      <name>survivor_model_7</name>
            <pose>13 -43 2.62 0 0 0</pose>
    </include>
    <include>
      <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
      <name>survivor_model_8</name>
            <pose>55 -73 2.62 0 0 0</pose>
    </include>
    <include>
      <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
      <name>survivor_model_9</name>
            <pose>103 -35 2.62 0 0 0</pose>
        </include>
        <include>
            <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
            <name>survivor_model_10</name>
            <pose>133 -43 2.62 0 0 0</pose>
        </include>
        <include>
            <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
            <name>survivor_model_11</name>
            <pose>75 -73 2.62 0 0 0</pose>
        </include>
        <include>
            <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
            <name>survivor_model_12</name>
            <pose>-7 23 4 0 0 0</pose>
        </include>
        <include>
            <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
            <name>survivor_model_13</name>
            <pose>29.54 47 5 0 0 0</pose>
        </include>
        <include>
            <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
            <name>survivor_model_14</name>
            <pose>64.39 49.04 5 0 0 0</pose>
        </include>
        <include>
            <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
            <name>survivor_model_15</name>
            <pose>115.27 47 5 0 0 0</pose>
        </include>
        <include>
            <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
            <name>survivor_model_16</name>
            <pose>-1 -46.7 5 0 0 0</pose>
        </include>
        <include>
            <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
            <name>survivor_model_17</name>
            <pose>-4.38 -23.36 5 0 0 0</pose>
        </include>
        <include>
            <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
            <name>survivor_model_18</name>
            <pose>116.6 -18.86 5 0 0 0</pose>
        </include>
        <include>
            <uri>file:///home/user/godeye-drone/models/survivor_person</uri>
            <name>survivor_model_19</name>
            <pose>79 -59 5 0 0 0</pose>
    </include>"""


# ── helpers ────────────────────────────────────────────────────────────────

def find_model_bounds(text: str, model_name: str) -> tuple[int, int]:
    """Return (start, end) character positions of the named <model> element."""
    start_tag = f"<model name='{model_name}'>"
    start = text.find(start_tag)
    if start == -1:
        return -1, -1

    pos = start + len(start_tag)
    depth = 1
    while pos < len(text) and depth > 0:
        mo = text.find("<model", pos)
        mc = text.find("</model>", pos)
        if mc == -1:
            return start, -1
        if mo != -1 and mo < mc:
            depth += 1
            pos = mo + 6
        else:
            depth -= 1
            pos = mc + 8
    return start, pos  # pos is right after </model>


def find_model_level_pose(model_block: str) -> tuple[int, int]:
    """Return (start, end) of the model-level <pose>…</pose> inside model_block.

    We skip over every child element to track depth; the pose we want is the
    first one directly inside the <model> element (depth == 0 relative to
    the model's children).
    """
    # Advance past the opening <model ...> tag
    after_open = model_block.find(">") + 1
    inner = model_block[after_open:]

    depth = 0
    i = 0
    while i < len(inner):
        # Skip XML comments
        if inner[i:i + 4] == "<!--":
            end_comment = inner.find("-->", i) + 3
            i = end_comment if end_comment > i else i + 4
            continue

        t_start = inner.find("<", i)
        if t_start == -1:
            break

        t_end = inner.find(">", t_start)
        if t_end == -1:
            break

        tag_content = inner[t_start + 1:t_end].strip()

        if tag_content.startswith("/"):
            depth -= 1
            i = t_end + 1
        elif tag_content.endswith("/") or tag_content.startswith("!") or tag_content.startswith("?"):
            i = t_end + 1
        else:
            tag_name = tag_content.split()[0] if " " in tag_content else tag_content
            if tag_name == "pose" and depth == 0:
                close = inner.find("</pose>", t_end) + len("</pose>")
                return after_open + t_start, after_open + close
            depth += 1
            i = t_end + 1

    return -1, -1


def set_model_pose(text: str, model_name: str, new_pose: str) -> str:
    """Return text with the model-level pose of model_name replaced."""
    start, end = find_model_bounds(text, model_name)
    if start == -1:
        print(f"  WARNING: model '{model_name}' not found — skipping", file=sys.stderr)
        return text

    model_block = text[start:end]
    ps, pe = find_model_level_pose(model_block)

    if ps == -1:
        # No existing pose — insert one after </static>
        static_end = model_block.find("</static>") + len("</static>")
        new_block = (
            model_block[:static_end]
            + f"\n      <pose>{new_pose}</pose>"
            + model_block[static_end:]
        )
    else:
        new_block = (
            model_block[:ps]
            + f"<pose>{new_pose}</pose>"
            + model_block[pe:]
        )

    return text[:start] + new_block + text[end:]


def clone_model(text: str, source_name: str, new_name: str, new_pose: str) -> tuple[str, bool]:
    """Clone an existing model block, rename it, and set its model-level pose."""
    if find_model_bounds(text, new_name)[0] != -1:
        # Already present in source: just enforce the requested pose.
        return set_model_pose(text, new_name, new_pose), False

    start, end = find_model_bounds(text, source_name)
    if start == -1:
        print(f"  WARNING: source model '{source_name}' not found — cannot clone '{new_name}'", file=sys.stderr)
        return text, False

    model_block = text[start:end]
    source_tag = f"<model name='{source_name}'>"
    new_tag = f"<model name='{new_name}'>"
    clone_block = model_block.replace(source_tag, new_tag, 1)

    ps, pe = find_model_level_pose(clone_block)
    if ps == -1:
        static_end = clone_block.find("</static>") + len("</static>")
        clone_block = (
            clone_block[:static_end]
            + f"\n      <pose>{new_pose}</pose>"
            + clone_block[static_end:]
        )
    else:
        clone_block = (
            clone_block[:ps]
            + f"<pose>{new_pose}</pose>"
            + clone_block[pe:]
        )

    return text[:end] + "\n" + clone_block + text[end:], True


def remove_model(text: str, model_name: str) -> tuple[str, bool]:
    """Remove a named model block from the world text."""
    start, end = find_model_bounds(text, model_name)
    if start == -1:
        return text, False

    line_start = text.rfind("\n", 0, start) + 1
    if text[line_start:start].strip() == "":
        start = line_start

    return text[:start] + text[end:], True


# ── main ───────────────────────────────────────────────────────────────────

def main() -> None:
    print(f"Reading {SRC}")
    text = SRC.read_text(encoding="utf-8")

    # 1. Rename world
    old_name = "name='disaster_zone_newest'"
    new_name = "name='disaster_zone_new'"
    if old_name not in text:
        print("WARNING: world name not found; skipping rename", file=sys.stderr)
    else:
        text = text.replace(old_name, new_name, 1)
        print("  World renamed → disaster_zone_new")

    # 2. Clone requested template models
    print("Cloning template models …")
    n_cloned = 0
    for source_name, new_name, pose_str in MODEL_CLONES:
        text, created = clone_model(text, source_name, new_name, pose_str)
        if created:
            n_cloned += 1
    print(f"  Created {n_cloned} new model clones")

    # 3. Reposition buildings and scenery
    print("Repositioning buildings …")
    for model_name, pose_str in BUILDING_POSES.items():
        text = set_model_pose(text, model_name, pose_str)
    print(f"  Applied poses for {len(BUILDING_POSES)} models")

    # 4. Delete models requested for removal
    if MODELS_TO_DELETE:
        print("Deleting requested models …")
        n_deleted = 0
        for model_name in MODELS_TO_DELETE:
            text, removed = remove_model(text, model_name)
            if removed:
                n_deleted += 1
        print(f"  Deleted {n_deleted}/{len(MODELS_TO_DELETE)} models")

    # 5. Replace ALL survivor <include> blocks
    #    Strategy: remove every <include> that contains "survivor" in its URI or name,
    #    then insert configured survivors just before the first drone_nw model.
    print("Replacing survivor includes …")

    # Remove ALL existing survivor includes (they appear in two places)
    survivor_include_pat = re.compile(
        r'\s*<include>\s*<uri>[^<]*survivor[^<]*</uri>.*?</include>',
        re.DOTALL,
    )
    text, n_removed = survivor_include_pat.subn("", text)
    print(f"  Removed {n_removed} existing survivor includes")

    # Insert configured survivors just before <model name='drone_nw'>
    drone_nw_tag = "<model name='drone_nw'>"
    if drone_nw_tag not in text:
        print("ERROR: drone_nw model not found — cannot insert survivors", file=sys.stderr)
        sys.exit(1)

    insert_pos = text.find(drone_nw_tag)
    text = text[:insert_pos] + NEW_SURVIVORS + "\n    " + text[insert_pos:]
    n_new_survivors = NEW_SURVIVORS.count("<include>")
    print(f"  Inserted {n_new_survivors} survivors before drone_nw")

    # 6. Replace road section with new generated roads
    print("Replacing road models …")

    road_comment = "<!-- ============================================================"
    road_start = text.find(road_comment)
    if road_start == -1:
        # Fall back: find first road_curve model
        road_start = text.find("<model name=\"road_curve_")

    # The road section ends just before the <light> or </world> closing
    light_tag = "\n    <light name='sun'"
    road_end = text.find(light_tag, road_start if road_start != -1 else 0)
    if road_end == -1:
        road_end = text.rfind("</world>")

    if road_start == -1:
        print("  WARNING: road section start not found; appending roads before </world>")
        road_start = text.rfind("</world>")
        road_end = road_start

    new_roads = INC.read_text(encoding="utf-8")
    road_block = (
        "\n    <!-- ============================================================\n"
        "         Road network  –  Curved segmented lanes (auto-generated)\n"
        "         Built from short Street2 slabs to approximate spline arcs\n"
        "         ============================================================ -->\n\n"
        + new_roads
    )

    text = text[:road_start] + road_block + text[road_end:]
    print(f"  Road section replaced ({len(new_roads):,} bytes of new roads)")

    # 7. Write output
    DST.write_text(text, encoding="utf-8")
    print(f"\nWritten → {DST}")
    print(f"  File size: {DST.stat().st_size:,} bytes / {DST.read_text().count(chr(10)):,} lines")


if __name__ == "__main__":
    main()
