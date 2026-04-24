#!/usr/bin/env python3
"""
Shared survivor discovery state for the mission scripts.

Both lawnmower_search.py and designated_route.py read/write a single
atomic state file so the dashboard backend and downstream tooling see
exactly one authoritative view of "which survivors have been found".

Design goals:
    - Single file under logs/ (atomic write: tempfile + os.replace).
    - Idempotent discovery: try_discover(sid, drone, phase) is a no-op
      after the first successful mark, regardless of which drone or
      phase revisits the survivor.
    - Mission-scoped reset: a fresh mission run starts with an empty
      discovered set, but phase transitions within one run (lawnmower
      → designated_route) preserve state. This is achieved via the
      GODEYE_SURVIVOR_MISSION_ID environment variable which the parent
      process sets once and subprocess lawnmower inherits.
    - Building containment classification derived from the same category
      sizes used by dashboard/lib/buildings.ts and
      designated_route.py so the lawnmower/route split matches the UI.

Nothing in this module blocks the mission on IO failures: a broken
state file returns sensible defaults. The dashboard simply shows no
discoveries until the next successful write.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple


# ---------------------------------------------------------------------------
# Public constants & env vars
# ---------------------------------------------------------------------------

# Horizontal radius (metres) within which a lawnmower drone is considered
# to have discovered a non-building survivor directly below its path.
# Tuned against the default sweep step (10 m) so adjacent passes overlap.
LAWNMOWER_DETECTION_RADIUS_M = 8.0

# Altitude tolerance (metres) used by the designated-route z-crossing
# check. Accounts for PX4/SITL altitude jitter in sampled telemetry.
CROSSING_TOLERANCE_M = 1.0

# World spawn z of every drone (spawn pose z from dashboard_backend.DRONES).
# Used to translate NED position (down_m) to world-frame altitude.
SPAWN_Z_M = 2.49

# Env var set by the top-level mission process so subprocess phases
# (designated_route → lawnmower subprocess) share one logical run and
# do NOT reset the state file at startup.
ENV_MISSION_ID = "GODEYE_SURVIVOR_MISSION_ID"

# Explicit whitelist of survivor ids treated as "already discovered" at
# the start of a designated_route --skip-lawnmower run. In that mode
# there is no sweep phase to organically reveal outside-building
# survivors, so the dashboard should show exactly this set as found at
# mission start. Ids not present in the current catalog are silently
# dropped at seed time (see SurvivorState.seed_whitelist_baseline).
SKIP_LAWNMOWER_BASELINE_IDS: Tuple[str, ...] = (
    "survivor_model",
    "survivor_model_1",
    "survivor_model_2",
    "survivor_model_3",
    "survivor_model_4",
    "survivor_model_5",
    "survivor_model_6",
    "survivor_model_7",
    "survivor_model_8",
    "survivor_model_9",
    "survivor_model_10",
    "survivor_model_11",
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_PATH = REPO_ROOT / "logs" / "survivor_state.json"
DEFAULT_WORLD_DATA = REPO_ROOT / "world" / "target_buildings.json"


# ---------------------------------------------------------------------------
# Category sizes — mirror CATEGORY_DEFS in dashboard/lib/buildings.ts and
# _CATEGORY_SIZES in designated_route.py so footprint classification stays
# consistent across Python and the dashboard.
# ---------------------------------------------------------------------------

_CATEGORY_SIZES: List[Tuple[str, Tuple[float, float]]] = [
    ("charging_center",          (8.0,  8.0)),
    ("bldg_office",              (6.0,  8.0)),
    ("collapsed_industrial",     (18.0, 12.0)),
    ("collapsed_police_station", (12.0, 10.0)),
    ("collapsed_fire_station",   (12.0, 10.0)),
    ("collapsed_house",          (10.0,  8.0)),
    ("indian_house",             (6.0,  6.0)),
]
_HOUSE_SIZE = (8.0, 6.0)
_DEFAULT_SIZE = (6.0, 6.0)


def _building_size(name: str) -> Tuple[float, float]:
    for prefix, size in _CATEGORY_SIZES:
        if name.startswith(prefix):
            return size
    if name == "house" or name.startswith("house_"):
        return _HOUSE_SIZE
    return _DEFAULT_SIZE


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Survivor:
    id: str
    x: float
    y: float
    z: float


@dataclass(frozen=True)
class BuildingFootprint:
    name: str
    cx: float
    cy: float
    width: float
    depth: float


class SurvivorCatalog:
    """
    Static catalog derived from target_buildings.json.

    Provides the pre-computed sets/maps that the mission scripts need:
        - all survivors
        - which survivors are inside a building footprint (excluded from
          the lawnmower discovery pass)
        - per-building → survivor-id mapping (for designated-route
          inspect waypoints)
    """

    def __init__(
        self,
        survivors: List[Survivor],
        buildings: List[BuildingFootprint],
        target_survivor_by_building: Dict[str, Set[str]],
    ) -> None:
        self.survivors = {s.id: s for s in survivors}
        self.buildings = {b.name: b for b in buildings}
        self._building_for_survivor: Dict[str, Optional[str]] = {}
        for s in survivors:
            self._building_for_survivor[s.id] = _find_containing_building(
                s.x, s.y, buildings,
            )
        # merge target-building survivor links with footprint-contained
        # survivors; both are "building" survivors for route-phase discovery.
        self._by_building: Dict[str, Set[str]] = {}
        for sid, bname in self._building_for_survivor.items():
            if bname:
                self._by_building.setdefault(bname, set()).add(sid)
        for bname, sids in target_survivor_by_building.items():
            self._by_building.setdefault(bname, set()).update(sids)

    def all_ids(self) -> List[str]:
        return list(self.survivors.keys())

    def non_building_ids(self) -> Set[str]:
        """Survivors that are NOT inside any building footprint — the
        only survivors the lawnmower is allowed to discover."""
        return {
            sid for sid, bname in self._building_for_survivor.items()
            if bname is None
        }

    # Rooftop survivors sit horizontally inside a building footprint but
    # high enough above the ground floor that an overhead thermal sweep
    # can resolve them directly — no descent needed. Tuned so ground-floor
    # interior survivors (z≈3–5) stay gated to the descent phase while
    # rooftop survivors (z≥6, e.g. survivor_model_4 at z=8.24) surface
    # during the lawnmower thermal scan.
    ROOFTOP_LAWNMOWER_Z_M: float = 6.0

    def lawnmower_visible_ids(self) -> Set[str]:
        """Survivors discoverable during the lawnmower thermal sweep: the
        union of non-building survivors and rooftop survivors whose
        altitude is clearly above the ground floor."""
        visible = self.non_building_ids()
        for s in self.survivors.values():
            if s.z >= self.ROOFTOP_LAWNMOWER_Z_M:
                visible.add(s.id)
        return visible

    def survivors_for_buildings(self, names: Iterable[str]) -> Set[str]:
        """Union of survivor ids tied to any of the given buildings
        (by target-building link OR by footprint containment)."""
        out: Set[str] = set()
        for n in names:
            out.update(self._by_building.get(n, ()))
        return out

    def survivor(self, sid: str) -> Optional[Survivor]:
        return self.survivors.get(sid)

    @classmethod
    def load(cls, path: Path = DEFAULT_WORLD_DATA) -> "SurvivorCatalog":
        data = json.loads(path.read_text(encoding="utf-8"))
        survivors = [
            Survivor(
                id=sm["name"],
                x=float(sm["coordinates"][0]),
                y=float(sm["coordinates"][1]),
                z=float(sm["coordinates"][2]),
            )
            for sm in data.get("survivor_models", [])
        ]
        buildings = [
            BuildingFootprint(
                name=bm["name"],
                cx=float(bm["coordinates"][0]),
                cy=float(bm["coordinates"][1]),
                width=_building_size(bm["name"])[0],
                depth=_building_size(bm["name"])[1],
            )
            for bm in data.get("building_models", [])
        ]
        target_map: Dict[str, Set[str]] = {}
        for t in data.get("target_buildings", []):
            bname = t.get("building_name")
            sname = t.get("nearest_survivor_name")
            if isinstance(bname, str) and isinstance(sname, str):
                target_map.setdefault(bname, set()).add(sname)
        return cls(survivors, buildings, target_map)


def _find_containing_building(
    x: float, y: float, buildings: List[BuildingFootprint],
) -> Optional[str]:
    """Return the name of the building whose axis-aligned footprint
    contains (x, y), else None. Charging pads are excluded — a survivor
    landing on the pad would never be a "building survivor" in the
    rescue sense."""
    for b in buildings:
        if b.name.startswith("charging_center"):
            continue
        dx = abs(x - b.cx)
        dy = abs(y - b.cy)
        if dx <= b.width / 2.0 + 0.01 and dy <= b.depth / 2.0 + 0.01:
            return b.name
    return None


# ---------------------------------------------------------------------------
# State file (atomic, cross-process-safe)
# ---------------------------------------------------------------------------


class SurvivorState:
    """
    Atomic, cross-process-safe survivor discovery state file.

    Read-modify-write is serialized with fcntl.flock on a sidecar lock
    file so the backend and concurrent drone tasks never corrupt the
    JSON. Writes use tempfile + os.replace for atomic visibility.
    """

    def __init__(self, path: Path = DEFAULT_STATE_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self._inproc_lock = threading.Lock()

    # ---------------------------------------------------------------------
    # Low-level IO
    # ---------------------------------------------------------------------

    def _empty_payload(self, mission_id: str, catalog: SurvivorCatalog,
                       drones: Iterable[str]) -> Dict:
        survivor_ids = catalog.all_ids()
        return {
            "mission_id": mission_id,
            "total": len(survivor_ids),
            "survivor_ids": survivor_ids,
            "non_building_ids": sorted(catalog.non_building_ids()),
            "discovered": {},
            "per_drone": {d: 0 for d in drones},
            "updated_ts": time.time(),
            "source_phase": "init",
        }

    def _read_locked(self) -> Optional[Dict]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def _write_locked(self, payload: Dict) -> None:
        payload["updated_ts"] = time.time()
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=str(self.path.parent),
            prefix=".survivor_state.",
            suffix=".tmp",
            delete=False,
            encoding="utf-8",
        ) as fh:
            tmp = Path(fh.name)
            json.dump(payload, fh)
        os.replace(str(tmp), str(self.path))

    class _FileLock:
        """Context manager over an fcntl.LOCK_EX on a sidecar file."""
        def __init__(self, lock_path: Path):
            self._lock_path = lock_path
            self._fh = None

        def __enter__(self):
            self._fh = open(self._lock_path, "a+")
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
            return self

        def __exit__(self, *_a):
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()

    # ---------------------------------------------------------------------
    # Public API
    # ---------------------------------------------------------------------

    def read(self) -> Optional[Dict]:
        """Return current state payload or None if missing/corrupt.
        Safe to call from the dashboard backend without locking — the
        state file is written atomically."""
        return self._read_locked()

    def reset(
        self,
        mission_id: str,
        catalog: SurvivorCatalog,
        drones: Iterable[str],
        source_phase: str = "init",
    ) -> None:
        payload = self._empty_payload(mission_id, catalog, drones)
        payload["source_phase"] = source_phase
        with self._inproc_lock, self._FileLock(self._lock_path):
            self._write_locked(payload)

    def try_discover(
        self,
        survivor_id: str,
        drone_name: str,
        phase: str,
    ) -> bool:
        """Atomically mark survivor_id discovered by drone_name in phase.

        Returns True if this call was the first to claim the survivor.
        A no-op (returns False) when the survivor was already discovered
        by any drone in any phase."""
        with self._inproc_lock, self._FileLock(self._lock_path):
            data = self._read_locked()
            if data is None:
                # No state yet — refuse to record without a reset.
                return False
            discovered: Dict = data.setdefault("discovered", {})
            if survivor_id in discovered:
                return False
            discovered[survivor_id] = {
                "drone": drone_name,
                "phase": phase,
                "ts": time.time(),
            }
            per_drone: Dict[str, int] = data.setdefault("per_drone", {})
            per_drone[drone_name] = int(per_drone.get(drone_name, 0)) + 1
            data["source_phase"] = phase
            self._write_locked(data)
            return True

    def discovered_ids(self) -> Set[str]:
        data = self._read_locked()
        if not data:
            return set()
        return set(data.get("discovered", {}).keys())

    def seed_whitelist_baseline(
        self,
        mission_id: str,
        catalog: SurvivorCatalog,
        drones: Iterable[str],
        baseline_ids: Iterable[str],
    ) -> List[str]:
        """Write a fresh payload with `discovered` seeded from an explicit
        whitelist.

        Used by designated_route --skip-lawnmower to publish a fixed
        startup set of survivors as "already found" without ever running
        the sweep phase. The whitelist is intersected with
        catalog.all_ids() so stale ids are dropped silently — the state
        file stays coherent even if the map changes without the
        whitelist being updated.

        Per-drone counting policy: whitelist entries are synthetic (no
        physical drone found them), so they carry `drone=None,
        phase="init_skip_lawnmower"` and are NOT credited to any drone's
        per_drone count. per_drone starts at zero for every drone and
        increments only when a real drone claims a survivor via
        try_discover during the route phase. Mission-level totals still
        reflect the baseline via `len(discovered)`.

        Returns the sorted list of ids actually seeded (after the
        catalog intersection)."""
        allowed = set(catalog.all_ids())
        seeded_ids = sorted(sid for sid in baseline_ids if sid in allowed)
        ts = time.time()
        discovered = {
            sid: {
                "drone": None,
                "phase": "init_skip_lawnmower",
                "ts": ts,
            }
            for sid in seeded_ids
        }
        payload = {
            "mission_id": mission_id,
            "total": len(catalog.all_ids()),
            "survivor_ids": catalog.all_ids(),
            "non_building_ids": sorted(catalog.non_building_ids()),
            "discovered": discovered,
            "per_drone": {d: 0 for d in drones},
            "updated_ts": ts,
            "source_phase": "init_skip_lawnmower",
        }
        with self._inproc_lock, self._FileLock(self._lock_path):
            self._write_locked(payload)
        return seeded_ids


# ---------------------------------------------------------------------------
# Mission bootstrap helpers
# ---------------------------------------------------------------------------


def _new_mission_id() -> str:
    # Stable within one process tree; timestamp prefix helps log readers.
    return f"{int(time.time())}-{uuid.uuid4().hex[:8]}"


def initialize_mission_state(
    drone_names: Iterable[str],
    catalog: Optional[SurvivorCatalog] = None,
    state: Optional[SurvivorState] = None,
) -> Tuple[SurvivorState, SurvivorCatalog, str]:
    """
    Idempotent bootstrap. Called from each mission script's main().

    Behaviour:
        - If env GODEYE_SURVIVOR_MISSION_ID is set AND the state file
          carries the same mission_id, preserve state (lawnmower →
          designated-route phase continuation).
        - Otherwise (env unset, or mission_id mismatch), create a new
          mission_id, reset the state file, and export the id into the
          environment so child processes inherit it.

    Returns (state, catalog, mission_id).
    """
    catalog = catalog or SurvivorCatalog.load()
    state = state or SurvivorState()
    drones = list(drone_names)

    env_id = os.environ.get(ENV_MISSION_ID)
    if env_id:
        cur = state.read()
        if cur and cur.get("mission_id") == env_id:
            return state, catalog, env_id

    mission_id = env_id or _new_mission_id()
    os.environ[ENV_MISSION_ID] = mission_id
    state.reset(mission_id, catalog, drones)
    return state, catalog, mission_id


def initialize_mission_state_skip_lawnmower(
    drone_names: Iterable[str],
    catalog: Optional[SurvivorCatalog] = None,
    state: Optional[SurvivorState] = None,
    baseline_ids: Iterable[str] = SKIP_LAWNMOWER_BASELINE_IDS,
) -> Tuple[SurvivorState, SurvivorCatalog, str, List[str]]:
    """
    Bootstrap helper for designated_route --skip-lawnmower.

    Seeds the survivor discovery state from an explicit whitelist so the
    dashboard starts the mission with a fixed set of survivors already
    marked found — emulating what a completed lawnmower sweep would have
    revealed. Whitelist ids not in the current catalog are silently
    dropped.

    This helper ALWAYS re-seeds the state file on every call — there is
    no in-process "continuation" shortcut that could preserve a stale
    payload. That matters because the previous implementation allowed
    the function to return early when an inherited GODEYE_SURVIVOR_MISSION_ID
    happened to match the on-disk mission_id, which meant a leftover
    state file from a prior normal route could survive into a new
    skip-lawnmower run (e.g. with survivor_model_4 / survivor_model_15
    still marked discovered). Re-seeding unconditionally guarantees the
    on-disk discovered set is exactly the sanitized whitelist at mission
    start. In practice the function is called once per process, so the
    re-seed has no collateral cost.

    Mission id behaviour: if GODEYE_SURVIVOR_MISSION_ID is already set,
    we reuse that id (so operators can correlate log streams); otherwise
    we mint a fresh one. Either way the env var is exported so the
    downstream `initialize_mission_state` call inside run() preserves
    our seeded state rather than wiping it.

    Returns (state, catalog, mission_id, seeded_ids). `seeded_ids` is
    the list of ids actually written to disk (post catalog intersection).
    """
    catalog = catalog or SurvivorCatalog.load()
    state = state or SurvivorState()
    drones = list(drone_names)

    mission_id = os.environ.get(ENV_MISSION_ID) or _new_mission_id()
    os.environ[ENV_MISSION_ID] = mission_id
    seeded_ids = state.seed_whitelist_baseline(
        mission_id, catalog, drones, baseline_ids,
    )
    return state, catalog, mission_id, seeded_ids


# ---------------------------------------------------------------------------
# Per-drone tracker used by the lawnmower & designated-route loops
# ---------------------------------------------------------------------------


class SurvivorTracker:
    """
    Thin per-drone view over a SurvivorState + SurvivorCatalog.

    Caches the undiscovered candidate set in-process so the hot
    movement loop does not stat/read the state file on every telemetry
    sample. The state file is still the source of truth; try_discover
    writes through immediately under a cross-process lock.
    """

    def __init__(
        self,
        drone_name: str,
        catalog: SurvivorCatalog,
        state: SurvivorState,
        phase: str,
        detection_radius_m: float = LAWNMOWER_DETECTION_RADIUS_M,
    ) -> None:
        self.drone_name = drone_name
        self.catalog = catalog
        self.state = state
        self.phase = phase
        self.detection_radius_m = detection_radius_m

    # ------------------------------------------------------------------
    # Lawnmower (horizontal-only)
    # ------------------------------------------------------------------

    def check_lawnmower(self, world_x: float, world_y: float) -> List[str]:
        """Call during drone movement in the sweep phase.

        Marks any lawnmower-visible survivor (non-building OR rooftop)
        within detection_radius_m of (world_x, world_y) as discovered by
        this drone. Returns the list of newly-discovered ids (usually
        empty — cheap fast path)."""
        visible = self.catalog.lawnmower_visible_ids()
        already = self.state.discovered_ids()
        candidates = visible - already
        if not candidates:
            return []
        newly: List[str] = []
        r = self.detection_radius_m
        for sid in candidates:
            s = self.catalog.survivor(sid)
            if s is None:
                continue
            if math.hypot(world_x - s.x, world_y - s.y) <= r:
                if self.state.try_discover(sid, self.drone_name, self.phase):
                    newly.append(sid)
        return newly

    # ------------------------------------------------------------------
    # Designated-route (z-crossing / lowest-point fallback)
    # ------------------------------------------------------------------

    def candidates_for_waypoint(
        self,
        wp_name: str,
        cluster_members: Optional[Iterable[str]] = None,
    ) -> List[Survivor]:
        """Return undiscovered survivors tied to the waypoint's building
        (and its cluster members, when the waypoint is a cluster)."""
        names = [wp_name]
        if cluster_members:
            names.extend(cluster_members)
        sid_set = self.catalog.survivors_for_buildings(names)
        sid_set -= self.state.discovered_ids()
        out: List[Survivor] = []
        for sid in sid_set:
            s = self.catalog.survivor(sid)
            if s is not None:
                out.append(s)
        return out

    def check_z_crossing(
        self,
        world_z_prev: Optional[float],
        world_z_now: float,
        candidates: List[Survivor],
        direction: str,  # "descend" or "ascend"
        tolerance_m: float = CROSSING_TOLERANCE_M,
    ) -> List[str]:
        """Return newly-discovered survivor ids whose altitude was
        crossed (within tolerance) between world_z_prev and world_z_now.

        A first sample (prev is None) treats the current position as an
        immediate crossing when |now - sz| <= tolerance."""
        newly: List[str] = []
        for s in list(candidates):
            within = abs(world_z_now - s.z) <= tolerance_m
            crossed = False
            if world_z_prev is not None:
                if direction == "descend":
                    # prev above survivor, now at or below (+tol)
                    crossed = (
                        world_z_prev > s.z + tolerance_m
                        and world_z_now <= s.z + tolerance_m
                    )
                elif direction == "ascend":
                    crossed = (
                        world_z_prev < s.z - tolerance_m
                        and world_z_now >= s.z - tolerance_m
                    )
            if within or crossed:
                if self.state.try_discover(s.id, self.drone_name, self.phase):
                    newly.append(s.id)
        return newly

    def claim_below_lowest(
        self,
        lowest_world_z: float,
        candidates: List[Survivor],
        tolerance_m: float = CROSSING_TOLERANCE_M,
    ) -> List[str]:
        """Fallback: at the lowest inspect point, claim any candidate
        whose altitude is strictly below the drone's current altitude
        (minus tolerance). These survivors can never be crossed during
        descent because the drone stops above them."""
        newly: List[str] = []
        for s in list(candidates):
            if s.z < lowest_world_z - tolerance_m:
                if self.state.try_discover(s.id, self.drone_name, self.phase):
                    newly.append(s.id)
        return newly
