#!/usr/bin/env python3
"""
Designated-route building inspection mission.

Critical sequencing:
    1. Run lawnmower_search.py and wait for completion.
    2. Rest for 10 seconds (drones assumed at charging hubs).
    3. All 4 drones take off concurrently with a takeoff barrier.
    4. After barrier release, each drone follows its assigned inspection route.

At each non-charging waypoint the drone:
    - Approaches from the front (outside the building footprint).
    - Descends to 3.0 m above home (NED down = -3.0) for close inspection.
    - Ascends back to cruise altitude.
    - Continues to the next waypoint.

BATTERY SEMANTICS:
    Battery percentage comes from the dashboard's virtual battery model
    (dashboard_backend.py) and is read via the telemetry WebSocket. When
    --recharge-threshold is active (default on, for drone_nw/drone_ne/
    drone_se), a drone that drops to the threshold returns to its hub,
    waits for the full threshold, then resumes its designated route from
    the saved waypoint. drone_sw is excluded from auto-recharge by default.

Usage:
    python scripts/designated_route.py [options]

    --speed FLOAT                 Mission speed in m/s (default: 12)
    --drones NAME [NAME ...]      Subset of drones to run
    --allow-standalone-fallback   Allow standalone MAVSDK servers
    --preflight-only              Resolve waypoints and validate, then exit
    --skip-lawnmower              Skip the lawnmower phase (for debugging)
    --recharge-threshold FLOAT    Battery % for RTL trigger (default 20)
    --recharge-full-threshold FLOAT  Full % needed to resume (default 100)
    --recharge-drones NAME [...]  Eligible drones (default excludes drone_sw)
    --disable-auto-recharge       Disable the auto-recharge cycle
    --dashboard-ws-url URL        Telemetry WS URL
"""
import argparse
import asyncio
import atexit
import json
import logging
import math
import os
import random
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from mavsdk import System
from mavsdk.offboard import OffboardError, PositionNedYaw

from recharge import (
    BatteryMonitor,
    RechargeConfig,
    RechargeRequested,
    add_recharge_cli_args,
    build_recharge_config,
    recharge_args_for_subprocess,
)
from survivor_state import (
    SPAWN_Z_M,
    SurvivorCatalog,
    SurvivorState,
    SurvivorTracker,
    initialize_mission_state,
    initialize_mission_state_skip_lawnmower,
)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log = logging.getLogger("designated_route")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Inspect altitude — drones descend to 3.0 m above home (NED down = -3.0)
# at each non-charging waypoint, regardless of world z of the home origin.
INSPECT_ABOVE_HOME_M = 3.0

# Building footprint safety margin added beyond clearance radius
SAFETY_MARGIN_M = 3.0


# ---------------------------------------------------------------------------
# Mission UI state file
# ---------------------------------------------------------------------------
#
# Lightweight one-shot signal so the dashboard can know when this script is
# running in a mode where the scan-cover overlay should be hidden (currently:
# `--skip-lawnmower`, where there is no exploratory sweep to reveal). The
# dashboard backend reads this file each broadcast tick and embeds the flag
# into every fleet frame; the frontend store mirrors it.
#
# Default state when the file is missing or unparsable: overlay enabled.
# This keeps the normal lawnmower flow unchanged for older operator setups
# that haven't picked up the new dashboard frontend yet.
_MISSION_UI_STATE_FILE_DEFAULT = (
    Path(__file__).resolve().parent.parent / "logs" / "mission_ui_state.json"
)
MISSION_UI_STATE_PATH = Path(
    os.environ.get("MISSION_UI_STATE_PATH", str(_MISSION_UI_STATE_FILE_DEFAULT))
)


def write_mission_ui_state(disable_scan_overlay: bool, source: str = "designated_route") -> None:
    """Atomically write the mission UI state file.

    Atomic write (tempfile + os.replace) so the dashboard backend never reads
    a torn JSON document if it polls mid-write. Any IO failure is logged but
    swallowed — this signal is best-effort and must not abort the mission.
    """
    payload = {
        "disable_scan_overlay": bool(disable_scan_overlay),
        "source": source,
        "ts": time.time(),
    }
    try:
        MISSION_UI_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        # NamedTemporaryFile in the same dir → os.replace is atomic on POSIX.
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=str(MISSION_UI_STATE_PATH.parent),
            prefix=".mission_ui_state.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(payload, fh)
        os.replace(str(tmp_path), str(MISSION_UI_STATE_PATH))
    except Exception as exc:  # noqa: BLE001 — best-effort signal
        log.warning(f"mission UI state write failed: {exc!r}")


def _clear_mission_ui_state_atexit() -> None:
    """Reset the overlay-disable flag on process exit (covers SIGINT / crashes
    that bypass try/finally in main).
    """
    try:
        write_mission_ui_state(disable_scan_overlay=False, source="designated_route_atexit")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Drone identity / port mapping (mirrors dashboard_backend.py)
# ---------------------------------------------------------------------------

DRONE_NAME_TO_ID: Dict[str, int] = {
    "drone_nw": 0,
    "drone_ne": 1,
    "drone_se": 2,
    "drone_sw": 3,
}


def dashboard_port(drone_id: int) -> int:
    """gRPC port of the mavsdk_server started by start_dashboard.sh."""
    return 50051 + drone_id


def standalone_port(drone_id: int) -> int:
    """Fallback gRPC port when dashboard servers are absent."""
    return 50061 + drone_id


def udp_port(drone_id: int) -> int:
    return 14540 + drone_id


# ---------------------------------------------------------------------------
# Per-drone profile
# ---------------------------------------------------------------------------


@dataclass
class DroneProfile:
    name: str
    altitude_m: float
    hub_x: float
    hub_y: float


DRONE_PROFILES: Dict[str, DroneProfile] = {
    "drone_ne": DroneProfile("drone_ne", 30.0, 150.0,  85.0),
    "drone_nw": DroneProfile("drone_nw", 33.0, -35.0,  85.0),
    "drone_sw": DroneProfile("drone_sw", 36.0, -35.0, -100.0),
    "drone_se": DroneProfile("drone_se", 39.0, 150.0, -100.0),
}


# ---------------------------------------------------------------------------
# Building geometry — category sizes from dashboard/lib/buildings.ts
# ---------------------------------------------------------------------------

# (prefix, (width, depth)) in metres
_CATEGORY_SIZES = [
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


def building_size(name: str) -> Tuple[float, float]:
    """Return (width, depth) for a building name using prefix matching."""
    for prefix, size in _CATEGORY_SIZES:
        if name.startswith(prefix):
            return size
    if name == "house" or name.startswith("house_"):
        return _HOUSE_SIZE
    return _DEFAULT_SIZE


def clearance_radius(name: str) -> float:
    """Conservative circular clearance = half diagonal of the footprint."""
    w, d = building_size(name)
    return math.hypot(w, d) / 2.0


# ---------------------------------------------------------------------------
# Load building coordinates from target_buildings.json
# ---------------------------------------------------------------------------


def _find_json() -> Path:
    candidates = [
        Path(__file__).resolve().parent.parent / "world" / "target_buildings.json",
        Path.cwd() / "world" / "target_buildings.json",
    ]
    for p in candidates:
        if p.exists():
            return p
    raise FileNotFoundError(
        "Cannot find world/target_buildings.json — run from godeye-drone root."
    )


def load_building_coords() -> Dict[str, Tuple[float, float, float]]:
    """Return {name: (x, y, z)} from building_models in target_buildings.json."""
    data = json.loads(_find_json().read_text())
    return {
        bm["name"]: (bm["coordinates"][0], bm["coordinates"][1], bm["coordinates"][2])
        for bm in data["building_models"]
    }


# ---------------------------------------------------------------------------
# Cluster definitions and computation
# ---------------------------------------------------------------------------

HOUSE_CLUSTER_MEMBERS = [
    "house", "house_1", "house_2", "house_3", "house_4", "house_6",
]
INDIAN_HOUSE_CLUSTER_MEMBERS = [
    "indian_house_1_3", "indian_house_1_3_1",
    "indian_house_1_2", "indian_house_1_2_1", "indian_house_1_2_1_1",
    "indian_house_1",
]

CLUSTER_WP_HOUSE = "house cluster center"
CLUSTER_WP_INDIAN = "indian_house cluster center"


def compute_cluster_center(
    members: List[str], coords: Dict[str, Tuple[float, float, float]],
) -> Tuple[float, float, float]:
    """Arithmetic mean of member world coordinates."""
    xs, ys, zs = zip(*(coords[m] for m in members))
    n = len(members)
    return (sum(xs) / n, sum(ys) / n, sum(zs) / n)


def cluster_clearance(
    center: Tuple[float, float, float],
    members: List[str],
    coords: Dict[str, Tuple[float, float, float]],
) -> float:
    """Max distance from cluster center to any member's outer edge."""
    cx, cy = center[0], center[1]
    return max(
        math.hypot(coords[m][0] - cx, coords[m][1] - cy) + clearance_radius(m)
        for m in members
    )


# ---------------------------------------------------------------------------
# Route definitions
# ---------------------------------------------------------------------------

ROUTES: Dict[str, List[str]] = {
    "drone_nw": [
        "charging_center_nw",
        "indian_house",
        "collapsed_police_station",
        "collapsed_industrial_1_1",
        CLUSTER_WP_HOUSE,
        "collapsed_fire_station_1",
        "indian_house_3_1",
        "indian_house_3",
        "charging_center_nw",
    ],
    "drone_ne": [
        "charging_center_ne",
        "collapsed_police_station_1",
        "collapsed_house_4_1",
        "collapsed_house_4",
        "collapsed_house_3",
        "collapsed_industrial_1",
        "collapsed_industrial_1_2",
        "collapsed_house_2",
        "charging_center_ne",
    ],
    "drone_sw": [
        "charging_center_sw",
        "collapsed_industrial_1_3",
        "collapsed_house",
        "collapsed_police_station_3",
        CLUSTER_WP_INDIAN,
        "collapsed_police_station_2",
        "charging_center_sw",
    ],
    "drone_se": [
        "charging_center_se",
        "collapsed_industrial_3",
        "bldg_office_1",
        "collapsed_fire_station_1_1",
        "collapsed_industrial_2",
        "collapsed_industrial",
        "indian_house_4",
        "indian_house_2",
        "indian_house_1_1",
        "charging_center_se",
    ],
}


# ---------------------------------------------------------------------------
# Waypoint resolution
# ---------------------------------------------------------------------------


@dataclass
class ResolvedWaypoint:
    """A waypoint with resolved world coordinates and computed approach point."""
    name: str
    world_x: float
    world_y: float
    world_z: float
    approach_x: float
    approach_y: float
    standoff_m: float
    is_charging: bool
    is_cluster: bool
    cluster_members: Optional[List[str]] = None


def _approach_point(
    prev_x: float, prev_y: float,
    cx: float, cy: float,
    standoff: float,
) -> Tuple[float, float]:
    """
    Compute front approach point outside the building footprint.
    Direction: from previous position toward building center.
    Stop point: center minus unit approach vector times standoff distance.
    """
    dx, dy = cx - prev_x, cy - prev_y
    d = math.hypot(dx, dy)
    if d < 1e-6:
        return (cx, cy - standoff)
    return (cx - dx / d * standoff, cy - dy / d * standoff)


def resolve_route(
    drone_name: str,
    bcoords: Dict[str, Tuple[float, float, float]],
    house_cc: Tuple[float, float, float],
    indian_cc: Tuple[float, float, float],
    house_cr: float,
    indian_cr: float,
) -> List[ResolvedWaypoint]:
    """Resolve all waypoint names to coordinates and compute approach points."""
    route_names = ROUTES[drone_name]
    profile = DRONE_PROFILES[drone_name]
    resolved: List[ResolvedWaypoint] = []

    for i, wp_name in enumerate(route_names):
        is_chg = wp_name.startswith("charging_center")
        is_clust = wp_name in (CLUSTER_WP_HOUSE, CLUSTER_WP_INDIAN)
        members = None

        # Resolve world coordinates
        if wp_name == CLUSTER_WP_HOUSE:
            wx, wy, wz = house_cc
            members = HOUSE_CLUSTER_MEMBERS
        elif wp_name == CLUSTER_WP_INDIAN:
            wx, wy, wz = indian_cc
            members = INDIAN_HOUSE_CLUSTER_MEMBERS
        else:
            if wp_name not in bcoords:
                raise KeyError(
                    f"Waypoint '{wp_name}' not found in building_models. "
                    f"Available: {sorted(bcoords.keys())}"
                )
            wx, wy, wz = bcoords[wp_name]

        # Charging waypoints: fly directly to center, no standoff
        if is_chg:
            resolved.append(ResolvedWaypoint(
                wp_name, wx, wy, wz, wx, wy, 0.0, True, False,
            ))
            continue

        # Previous position for approach direction
        if i == 0:
            px, py = profile.hub_x, profile.hub_y
        else:
            prev = resolved[-1]
            px, py = prev.approach_x, prev.approach_y

        # Clearance radius for this waypoint
        if is_clust:
            cr = house_cr if wp_name == CLUSTER_WP_HOUSE else indian_cr
        else:
            cr = clearance_radius(wp_name)

        # Iteratively increase standoff until the approach point is safe
        standoff = cr + SAFETY_MARGIN_M
        for _ in range(10):
            ax, ay = _approach_point(px, py, wx, wy, standoff)
            if is_clust:
                overlap = any(
                    math.hypot(ax - bcoords[m][0], ay - bcoords[m][1])
                    < clearance_radius(m)
                    for m in members
                )
            else:
                overlap = math.hypot(ax - wx, ay - wy) < cr
            if not overlap:
                break
            standoff += 2.0

        # SPECIAL_APPROACH_X75 override:
        # For drone_se on the segment collapsed_industrial_2 -> collapsed_industrial,
        # replace the approach point's world x with exactly 70.0 (no extra stop).
        # Preserve safety by shifting y only if the override would violate clearance.
        if (
            drone_name == "drone_se"
            and wp_name == "collapsed_industrial"
            and i > 0
            and route_names[i - 1] == "collapsed_industrial_2"
        ):
            ax = 70.0
            if math.hypot(ax - wx, ay - wy) < cr:
                dy_sign = 1.0 if ay >= wy else -1.0
                while math.hypot(ax - wx, ay - wy) < cr:
                    ay += dy_sign
            log.info(
                f"SPECIAL_APPROACH_X75 drone={drone_name} "
                f"prev={route_names[i - 1]} current={wp_name} "
                f"approach=({ax:.2f}, {ay:.2f})"
            )

        resolved.append(ResolvedWaypoint(
            wp_name, wx, wy, wz, ax, ay, standoff, False, is_clust, members,
        ))

    return resolved


# ---------------------------------------------------------------------------
# MAVSDK connection helpers (pattern from lawnmower_search.py)
# ---------------------------------------------------------------------------

_PORT_PROBE_RETRIES = 15
_PORT_PROBE_INTERVAL_S = 1.0
# When any dashboard port is visibly bound (start_dashboard.sh active) but
# this drone's specific port is mid-restart, extend the probe budget rather
# than fall back to standalone — a standalone server would compete with the
# dashboard-managed one for the same PX4 UDP endpoint and reproduce the
# "Socket closed / UNAVAILABLE" contention seen in recent logs.
_DASHBOARD_ACTIVE_PROBE_RETRIES = 45


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _any_dashboard_port_open() -> bool:
    """True if ANY dashboard gRPC port (50051-50054) is bound.

    Used as proof that start_dashboard.sh is currently managing
    mavsdk_server processes. In that case, a standalone fallback would
    guarantee PX4 UDP contention, so we refuse to spawn one.
    """
    return any(_port_open(dashboard_port(i)) for i in DRONE_NAME_TO_ID.values())


def _any_standalone_port_open() -> bool:
    """True if a prior standalone mavsdk_server is still bound to 50061-50064."""
    return any(_port_open(standalone_port(i)) for i in DRONE_NAME_TO_ID.values())


def _contended_drones() -> List[str]:
    """Return names of drones whose dashboard AND standalone ports are both
    bound — the deterministic root cause of 'Socket closed / UNAVAILABLE'
    during arm on prior runs.
    """
    out: List[str] = []
    for name, did in DRONE_NAME_TO_ID.items():
        if _port_open(dashboard_port(did)) and _port_open(standalone_port(did)):
            out.append(name)
    return out


_MAVSDK_LOG_SIGNATURES = (
    "User callback queue too slow",
    "status 134",
    "[mavsdk:",  # wrapper restart chatter from start_dashboard.sh
    "circuit-breaker OPEN",
)


def _tail_mavsdk_log(drone_id: int, n_bytes: int = 4000) -> str:
    """Return the last n_bytes of logs/mavsdk_server_<id>.out (best effort).

    Used to turn 'port X is DOWN' into an actionable diagnosis: if the log
    tail contains 'status 134' or 'circuit-breaker OPEN' we know the wrapper
    is thrashing and can tell the operator exactly which log to inspect.
    """
    candidates = [
        Path(__file__).resolve().parent.parent / "logs" / f"mavsdk_server_{drone_id}.out",
        Path.cwd() / "logs" / f"mavsdk_server_{drone_id}.out",
    ]
    for p in candidates:
        try:
            if not p.exists():
                continue
            with p.open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - n_bytes))
                return fh.read().decode(errors="replace")
        except Exception:
            continue
    return ""


def _mavsdk_log_hint(drone_id: int) -> Optional[str]:
    tail = _tail_mavsdk_log(drone_id)
    if not tail:
        return None
    hits = [sig for sig in _MAVSDK_LOG_SIGNATURES if sig in tail]
    if not hits:
        return None
    return (
        f"logs/mavsdk_server_{drone_id}.out tail contains "
        f"{hits} — the wrapper is likely restarting"
    )


async def connect_drone(
    name: str, drone_id: int, allow_standalone: bool,
) -> System:
    """
    Connect to a running mavsdk_server instance.

    Prefers the dashboard gRPC servers on ports 50051-50054 (started by
    start_dashboard.sh). Retries the port probe up to _PORT_PROBE_RETRIES
    times (or _DASHBOARD_ACTIVE_PROBE_RETRIES when the dashboard is
    visibly up) to handle the case where one mavsdk_server is mid-restart.

    Falls back to standalone (50061-50064) ONLY when:
        - --allow-standalone-fallback is explicitly set, AND
        - no dashboard port on the machine is currently bound.
    This prevents a common failure mode where a transient dashboard
    mavsdk_server crash would spawn a competing standalone server that
    fights the dashboard one for the same PX4 UDP endpoint.
    """
    dash_port = dashboard_port(drone_id)

    dashboard_is_up = _any_dashboard_port_open()
    max_probes = (
        _DASHBOARD_ACTIVE_PROBE_RETRIES if dashboard_is_up else _PORT_PROBE_RETRIES
    )
    if dashboard_is_up:
        log.info(
            f"{name}: dashboard detected as active — probing :{dash_port} "
            f"with extended budget ({max_probes} attempts)"
        )

    for attempt in range(1, max_probes + 1):
        if _port_open(dash_port):
            log.info(
                f"{name}: attaching to dashboard mavsdk_server :{dash_port} "
                f"(probe attempt {attempt})"
            )
            drone = System(mavsdk_server_address="localhost", port=dash_port)
            await drone.connect()
            return drone
        if attempt == 1 or attempt % 5 == 0 or attempt == max_probes:
            log.warning(
                f"{name}: :{dash_port} not ready "
                f"(attempt {attempt}/{max_probes}) — retrying in "
                f"{_PORT_PROBE_INTERVAL_S:.0f}s"
            )
        await asyncio.sleep(_PORT_PROBE_INTERVAL_S)

    # After the probe budget is exhausted, the dashboard status decides
    # whether we can safely fall back to standalone.
    dashboard_still_up = _any_dashboard_port_open()

    if dashboard_still_up:
        raise RuntimeError(
            f"{name}: dashboard is active (other mavsdk_server ports are "
            f"bound) but :{dash_port} never came back after {max_probes} "
            f"probes. Refusing to spawn a standalone fallback because it "
            f"would compete with the dashboard-managed server for this "
            f"drone's PX4 UDP endpoint. Check logs/mavsdk_server_"
            f"{drone_id}.out for a persistent crash, or restart "
            f"./scripts/start_dashboard.sh to rebind the port."
        )

    if not allow_standalone:
        raise RuntimeError(
            f"{name}: dashboard mavsdk_server :{dash_port} not reachable after "
            f"{max_probes} attempts.  Start the dashboard first, or "
            "pass --allow-standalone-fallback."
        )

    sp = standalone_port(drone_id)
    udp = udp_port(drone_id)
    log.info(f"{name}: standalone fallback gRPC :{sp}  UDP :{udp}")
    drone = System(port=sp)
    await drone.connect(system_address=f"udp://:{udp}")
    return drone


async def wait_connected(
    drone: System, name: str, timeout_s: float = 40.0,
) -> None:
    """Wait for the first MAVLink heartbeat (connected=True edge)."""
    async def _inner():
        async for state in drone.core.connection_state():
            if state.is_connected:
                log.info(f"{name}: MAVLink connected")
                return
    await asyncio.wait_for(_inner(), timeout=timeout_s)


# ---------------------------------------------------------------------------
# PX4 param helper
# ---------------------------------------------------------------------------


async def _set_param_best_effort(
    drone: System, tag: str, param: str, value: float,
) -> None:
    """Write a PX4 float parameter, log success or warning on failure."""
    try:
        await drone.param.set_param_float(param, float(value))
        log.info(f"{tag}: param {param}={value}")
    except Exception as exc:
        log.warning(f"{tag}: could not set {param}={value}: {exc!r}")


# ---------------------------------------------------------------------------
# Arm and takeoff (pattern from lawnmower_search.py)
# ---------------------------------------------------------------------------

_TAKEOFF_DURATION_S = 10.0
_TAKEOFF_MIN_SPEED = 2.0
_TAKEOFF_MAX_SPEED = 8.0
_ALTITUDE_READY_FRAC = 0.92
_LAUNCH_STAGGER_S = 0.30


async def arm_and_takeoff(drone: System, profile: DroneProfile) -> bool:
    """
    Arm and takeoff.  Returns True if altitude telemetry stalled (caller
    should reconnect for a fresh gRPC channel).
    """
    name = profile.name
    tko_speed = max(
        _TAKEOFF_MIN_SPEED,
        min(_TAKEOFF_MAX_SPEED,
            profile.altitude_m / max(0.5, _TAKEOFF_DURATION_S)),
    )
    await _set_param_best_effort(drone, name, "MPC_TKO_SPEED", tko_speed)

    log.info(f"{name}: arming")
    await drone.action.arm()
    await asyncio.sleep(0.5)

    log.info(f"{name}: takeoff -> {profile.altitude_m:.1f} m")
    await drone.action.set_takeoff_altitude(profile.altitude_m)
    await drone.action.takeoff()

    climb_timeout = _TAKEOFF_DURATION_S * 2.0 + 5.0
    target_alt = profile.altitude_m * _ALTITUDE_READY_FRAC

    async def _wait_alt():
        async for pv in drone.telemetry.position_velocity_ned():
            if -pv.position.down_m >= target_alt:
                return

    try:
        await asyncio.wait_for(_wait_alt(), timeout=climb_timeout)
        log.info(f"{name}: at altitude — ready")
        return False
    except asyncio.TimeoutError:
        log.warning(
            f"{name}: altitude telemetry timed out — "
            f"waiting {_TAKEOFF_DURATION_S:.1f}s for PX4 takeoff"
        )
        await asyncio.sleep(_TAKEOFF_DURATION_S)
        return True


# ---------------------------------------------------------------------------
# Offboard flight helpers (pattern from lawnmower_search.py)
# ---------------------------------------------------------------------------

# Offboard setpoint keepalive rate. Each running drone adds this many extra
# gRPC round-trips per second on top of sweep/arrival telemetry, so keeping
# it low reduces mavsdk_server callback-queue pressure during long missions
# while still preventing PX4 from falling out of offboard mode (PX4 times
# out offboard after ~500 ms of silence; 2 Hz ≈ 500 ms period gives margin).
# Override with MISSION_OFFBOARD_KEEPALIVE_HZ if needed.
def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        v = float(raw)
    except ValueError:
        log.warning(f"{name}={raw!r} is not a number — using default {default}")
        return default
    if not (lo <= v <= hi):
        log.warning(
            f"{name}={v} out of range [{lo}, {hi}] — clamping"
        )
        v = max(lo, min(hi, v))
    return v


_OFFBOARD_KEEPALIVE_HZ = _env_float(
    "MISSION_OFFBOARD_KEEPALIVE_HZ", 2.0, 0.5, 10.0,
)
_WAYPOINT_TIMEOUT_S = 90.0
_ARRIVAL_RADIUS_M = 4.0


async def _keepalive_loop(
    drone: System,
    target_ref: List[PositionNedYaw],
    stop_event: asyncio.Event,
) -> None:
    """Resend current setpoint to keep offboard mode alive."""
    period = 1.0 / _OFFBOARD_KEEPALIVE_HZ
    while not stop_event.is_set():
        try:
            await drone.offboard.set_position_ned(target_ref[0])
        except Exception:
            pass
        await asyncio.sleep(period)


async def _fly_to(
    drone: System, name: str,
    north: float, east: float, down: float,
    target_ref: List[PositionNedYaw],
) -> None:
    """Send position setpoint and wait for arrival within _ARRIVAL_RADIUS_M."""
    sp = PositionNedYaw(north, east, down, 0.0)
    target_ref[0] = sp
    await drone.offboard.set_position_ned(sp)

    async def _wait():
        async for pv in drone.telemetry.position_velocity_ned():
            dn = pv.position.north_m - north
            de = pv.position.east_m - east
            dd = pv.position.down_m - down
            if math.sqrt(dn * dn + de * de + dd * dd) <= _ARRIVAL_RADIUS_M:
                return

    try:
        await asyncio.wait_for(_wait(), timeout=_WAYPOINT_TIMEOUT_S)
    except asyncio.TimeoutError:
        log.warning(
            f"{name}: waypoint arrival timed out after "
            f"{_WAYPOINT_TIMEOUT_S:.0f}s — proceeding"
        )


# Pause held at the descended inspect point when a survivor is first
# discovered during the descend leg. Keepalive keeps offboard active so
# the drone holds position while it "looks" at the survivor.
INSPECT_DISCOVERY_PAUSE_S = 7.0


async def _z_aware_fly_to(
    drone: System, name: str,
    north: float, east: float, down: float,
    target_ref: List[PositionNedYaw],
    survivor_tracker: Optional[SurvivorTracker],
    candidates: List,  # List[Survivor] — deliberately un-typed to avoid import noise
    direction: str,    # "descend" or "ascend"
    pause_on_find_s: float = 0.0,
) -> Tuple[float, float]:
    """
    Like `_fly_to`, but samples world-z during the arrival wait and runs
    the survivor z-crossing detection each sample. Returns
    (lowest_world_z, highest_world_z) observed during the wait — the
    caller uses the lowest value for the claim-below-lowest fallback.

    When `direction == "descend"` and any new survivor is claimed on a
    sample, the drone holds at the current setpoint for `pause_on_find_s`
    seconds (once per descend leg).
    """
    sp = PositionNedYaw(north, east, down, 0.0)
    target_ref[0] = sp
    await drone.offboard.set_position_ned(sp)

    state = {
        "prev_z": None,  # type: Optional[float]
        "lowest_z": math.inf,
        "highest_z": -math.inf,
        "paused_once": False,
    }

    async def _wait():
        async for pv in drone.telemetry.position_velocity_ned():
            world_z_now = SPAWN_Z_M + (-pv.position.down_m)
            if survivor_tracker is not None and candidates:
                try:
                    found = survivor_tracker.check_z_crossing(
                        state["prev_z"], world_z_now, candidates, direction,
                    )
                except Exception as exc:
                    log.warning(f"{name}: z-crossing check error: {exc!r}")
                    found = []
                for sid in found:
                    log.info(
                        f"{name}: SURVIVOR_FOUND id={sid} phase=designated "
                        f"direction={direction} z={world_z_now:.2f}"
                    )
                if (
                    found
                    and direction == "descend"
                    and pause_on_find_s > 0.0
                    and not state["paused_once"]
                ):
                    state["paused_once"] = True
                    log.info(
                        f"{name}: holding {pause_on_find_s:.1f}s after "
                        f"descend discovery — keepalive retains setpoint"
                    )
                    await asyncio.sleep(pause_on_find_s)
            state["prev_z"] = world_z_now
            if world_z_now < state["lowest_z"]:
                state["lowest_z"] = world_z_now
            if world_z_now > state["highest_z"]:
                state["highest_z"] = world_z_now
            dn = pv.position.north_m - north
            de = pv.position.east_m - east
            dd = pv.position.down_m - down
            if math.sqrt(dn * dn + de * de + dd * dd) <= _ARRIVAL_RADIUS_M:
                return

    try:
        await asyncio.wait_for(_wait(), timeout=_WAYPOINT_TIMEOUT_S)
    except asyncio.TimeoutError:
        log.warning(
            f"{name}: waypoint arrival timed out after "
            f"{_WAYPOINT_TIMEOUT_S:.0f}s — proceeding"
        )
    lo = state["lowest_z"] if state["lowest_z"] != math.inf else SPAWN_Z_M
    hi = state["highest_z"] if state["highest_z"] != -math.inf else SPAWN_Z_M
    return lo, hi


# ---------------------------------------------------------------------------
# Route flight with vertical inspect
# ---------------------------------------------------------------------------


async def _read_current_ned(drone: System, name: str) -> Tuple[float, float]:
    """Read current NED (north, east) once with a short timeout."""
    result: List[Tuple[float, float]] = []
    async def _one():
        async for pv in drone.telemetry.position_velocity_ned():
            result.append((pv.position.north_m, pv.position.east_m))
            return
    try:
        await asyncio.wait_for(_one(), timeout=3.0)
    except asyncio.TimeoutError:
        log.warning(f"{name}: NED position read timed out — using (0, 0)")
    return result[0] if result else (0.0, 0.0)


async def fly_route(
    drone: System,
    profile: DroneProfile,
    waypoints: List[ResolvedWaypoint],
    speed_mps: float,
    start_idx: int = 0,
    resume_pos_ned: Optional[Tuple[float, float]] = None,
    recharge_cfg: Optional[RechargeConfig] = None,
    battery_monitor: Optional[BatteryMonitor] = None,
    survivor_tracker: Optional[SurvivorTracker] = None,
) -> None:
    """
    Fly the designated route in offboard mode.

    At each non-charging waypoint, perform a vertical inspect maneuver:
    descend to 3.0 m above home (NED down = -3.0), then ascend back to
    cruise altitude, keeping horizontal position fixed.

    If `recharge_cfg` + `battery_monitor` are provided and the drone is
    eligible, battery is checked between waypoints. A drop at or below the
    threshold raises RechargeRequested with the current waypoint index and
    NED position so the caller can RTL, charge, and resume.
    """
    name = profile.name
    alt_down = -profile.altitude_m
    inspect_down = -INSPECT_ABOVE_HOME_M

    # PX4 envelope params (safe profile from lawnmower)
    await _set_param_best_effort(drone, name, "MPC_XY_VEL_MAX", 12.0)
    await _set_param_best_effort(drone, name, "MPC_ACC_HOR", 3.0)
    await drone.action.set_maximum_speed(speed_mps)

    # Seed offboard with current position
    init_n, init_e = await _read_current_ned(drone, name)

    init_sp = PositionNedYaw(init_n, init_e, alt_down, 0.0)
    target_ref: List[PositionNedYaw] = [init_sp]
    await drone.offboard.set_position_ned(init_sp)

    try:
        await drone.offboard.start()
    except OffboardError as exc:
        raise RuntimeError(f"{name}: cannot enter offboard mode: {exc}")

    stop_event = asyncio.Event()
    keepalive = asyncio.create_task(_keepalive_loop(drone, target_ref, stop_event))

    recharge_active = (
        recharge_cfg is not None
        and battery_monitor is not None
        and recharge_cfg.eligible(name)
    )

    def _battery_check(current_idx: int) -> None:
        if not recharge_active:
            return
        pct = battery_monitor.get(name)
        if pct is None:
            return
        if pct <= recharge_cfg.threshold:
            cur_sp = target_ref[0]
            log.info(
                f"{name}: RECHARGE_TRIGGER battery={pct:.1f}% "
                f"threshold={recharge_cfg.threshold:.1f}% "
                f"wp_idx={current_idx} NED=({cur_sp.north_m:.1f}, {cur_sp.east_m:.1f})"
            )
            raise RechargeRequested(
                battery=pct,
                waypoint_idx=current_idx,
                ned_n=cur_sp.north_m,
                ned_e=cur_sp.east_m,
            )

    try:
        total = len(waypoints)
        if start_idx == 0:
            log.info(f"{name}: route start — {total} waypoints")
        else:
            log.info(
                f"{name}: route RESUME from wp_idx={start_idx}/{total} "
                f"(after recharge)"
            )

        # If resuming, fly back to the saved NED position first.
        if resume_pos_ned is not None:
            rn, re_ = resume_pos_ned
            log.info(
                f"{name}: resume fly-to saved NED=({rn:.1f}, {re_:.1f}) "
                f"at {profile.altitude_m:.1f} m"
            )
            await _fly_to(drone, name, rn, re_, alt_down, target_ref)

        for idx in range(start_idx, total):
            _battery_check(idx)

            wp = waypoints[idx]
            # Convert approach point from world frame to NED
            target_n = wp.approach_y - profile.hub_y
            target_e = wp.approach_x - profile.hub_x

            tag = "charging" if wp.is_charging else (
                "cluster" if wp.is_cluster else "building"
            )
            log.info(
                f"{name}: wp {idx + 1}/{total} [{tag}] '{wp.name}' "
                f"approach=({wp.approach_x:.1f}, {wp.approach_y:.1f}) "
                f"NED({target_n:.1f}N, {target_e:.1f}E)"
            )

            # Fly to approach point at cruise altitude
            await _fly_to(drone, name, target_n, target_e, alt_down, target_ref)

            # Vertical inspect maneuver at non-charging waypoints.
            # During descend/ascend the z-aware helper samples world z each
            # telemetry frame and runs the survivor z-crossing detection so
            # in-building survivors are marked discovered as the drone passes
            # their altitude (with a lowest-point fallback for survivors the
            # descend never reaches).
            if not wp.is_charging:
                candidates = (
                    survivor_tracker.candidates_for_waypoint(
                        wp.name, wp.cluster_members,
                    )
                    if survivor_tracker is not None else []
                )
                log.info(
                    f"{name}: inspect descend -> {INSPECT_ABOVE_HOME_M:.1f} m "
                    f"above home (NED down={inspect_down:.1f}) "
                    f"candidates={[c.id for c in candidates]}"
                )
                lowest_z, _ = await _z_aware_fly_to(
                    drone, name, target_n, target_e, inspect_down, target_ref,
                    survivor_tracker=survivor_tracker,
                    candidates=candidates,
                    direction="descend",
                    pause_on_find_s=INSPECT_DISCOVERY_PAUSE_S,
                )
                # Fallback: any candidate whose z is below the drone's
                # lowest observed altitude can never be crossed, so claim
                # them here at the lowest inspect point.
                if survivor_tracker is not None:
                    remaining = survivor_tracker.candidates_for_waypoint(
                        wp.name, wp.cluster_members,
                    )
                    if remaining:
                        claimed = survivor_tracker.claim_below_lowest(
                            lowest_z, remaining,
                        )
                        for sid in claimed:
                            log.info(
                                f"{name}: SURVIVOR_FOUND id={sid} "
                                f"phase=designated direction=lowest-fallback "
                                f"lowest_z={lowest_z:.2f}"
                            )
                log.info(
                    f"{name}: inspect ascend -> {profile.altitude_m:.1f} m "
                    f"(ascend discovery disabled)"
                )
                # Ascend intentionally skips survivor discovery. Policy:
                # only the descend leg (and its lowest-point fallback
                # above) can promote a survivor into the discovered set;
                # the ascend back to cruise altitude must never add new
                # finds. Passing candidates=[] short-circuits the
                # z-crossing check inside _z_aware_fly_to.
                await _z_aware_fly_to(
                    drone, name, target_n, target_e, alt_down, target_ref,
                    survivor_tracker=survivor_tracker,
                    candidates=[],
                    direction="ascend",
                )

        log.info(f"{name}: route complete")
    finally:
        stop_event.set()
        await keepalive

    await drone.offboard.stop()


# ---------------------------------------------------------------------------
# Return to hub and land (pattern from lawnmower_search.py)
# ---------------------------------------------------------------------------


async def return_to_hub_and_land(
    drone: System, profile: DroneProfile, speed_mps: float,
) -> None:
    """Use PX4 native RTL to fly home and land."""
    name = profile.name

    try:
        await drone.offboard.stop()
    except OffboardError:
        pass
    except Exception as exc:
        log.warning(f"{name}: offboard.stop before RTL: {exc!r}")

    try:
        await drone.action.set_return_to_launch_altitude(profile.altitude_m)
    except Exception as exc:
        log.warning(f"{name}: could not set RTL altitude: {exc!r}")

    await _set_param_best_effort(drone, name, "MPC_Z_VEL_MAX_DN", 1.5)
    await _set_param_best_effort(drone, name, "MPC_LAND_SPEED", 0.7)

    try:
        await drone.action.set_maximum_speed(speed_mps)
    except Exception as exc:
        log.warning(f"{name}: set_maximum_speed before RTL: {exc!r}")

    log.info(
        f"{name}: RTL -> hub ({profile.hub_x}, {profile.hub_y}) "
        f"at {profile.altitude_m:.1f} m"
    )
    await drone.action.return_to_launch()

    # Wait for touchdown with stream-restart resilience
    total_budget_s = 180.0
    per_read_s = 10.0
    deadline = asyncio.get_event_loop().time() + total_budget_s

    async def _one_in_air() -> bool:
        async for in_air in drone.telemetry.in_air():
            return bool(in_air)
        return True

    landed = False
    while asyncio.get_event_loop().time() < deadline:
        try:
            in_air = await asyncio.wait_for(
                _one_in_air(), timeout=per_read_s,
            )
        except asyncio.TimeoutError:
            continue
        except Exception as exc:
            log.warning(f"{name}: in_air read error: {exc!r}")
            await asyncio.sleep(1.0)
            continue
        if not in_air:
            landed = True
            break
        await asyncio.sleep(1.0)

    if landed:
        log.info(f"{name}: landed at charging hub")
    else:
        log.warning(
            f"{name}: touchdown not confirmed within {total_budget_s:.0f}s — "
            "exiting anyway"
        )


# ---------------------------------------------------------------------------
# gRPC transient error detection
# ---------------------------------------------------------------------------


def _is_grpc_transient(exc: Exception) -> bool:
    msg = str(exc)
    return any(kw in msg for kw in (
        "Socket closed", "UNAVAILABLE", "StatusCode.UNAVAILABLE",
        "Connection reset by peer",
    ))


# Reconnect backoff: exponential with cap + small jitter to avoid the
# four drone tasks all retrying at exactly the same instant and stacking
# load on a just-restarted mavsdk_server.
_RECONNECT_BASE_BACKOFF_S = 1.0
_RECONNECT_MAX_BACKOFF_S = 10.0
_RECONNECT_JITTER_FRAC = 0.25


def _reconnect_backoff_s(attempt: int) -> float:
    """Bounded exponential backoff with ±25% jitter. `attempt` is 1-based."""
    base = _RECONNECT_BASE_BACKOFF_S * (2 ** max(0, attempt - 1))
    capped = min(base, _RECONNECT_MAX_BACKOFF_S)
    jitter = capped * _RECONNECT_JITTER_FRAC
    return max(0.0, capped + random.uniform(-jitter, jitter))


# ---------------------------------------------------------------------------
# Per-drone mission task
# ---------------------------------------------------------------------------

_ARM_RETRIES = 4
_ROUTE_RETRIES = 3
_RTL_RETRIES = 3


async def _run_one_drone(
    name: str,
    drone_id: int,
    profile: DroneProfile,
    waypoints: List[ResolvedWaypoint],
    speed_mps: float,
    allow_standalone: bool,
    stagger_delay: float,
    barrier_count: List[int],
    barrier_lock: asyncio.Lock,
    barrier_event: asyncio.Event,
    abort_event: asyncio.Event,
    active_drones: int,
    recharge_cfg: Optional[RechargeConfig] = None,
    battery_monitor: Optional[BatteryMonitor] = None,
    survivor_catalog: Optional[SurvivorCatalog] = None,
    survivor_state: Optional[SurvivorState] = None,
) -> None:
    survivor_tracker: Optional[SurvivorTracker] = None
    if survivor_catalog is not None and survivor_state is not None:
        survivor_tracker = SurvivorTracker(
            drone_name=name,
            catalog=survivor_catalog,
            state=survivor_state,
            phase="designated",
        )
    drone = await connect_drone(name, drone_id, allow_standalone)
    await wait_connected(drone, name)

    await asyncio.sleep(stagger_delay)

    # ── Arm and takeoff with gRPC retry ──────────────────────────────────
    takeoff_stalled = False
    try:
        for attempt in range(1, _ARM_RETRIES + 1):
            try:
                takeoff_stalled = await arm_and_takeoff(drone, profile)
                break
            except Exception as exc:
                if _is_grpc_transient(exc) and attempt < _ARM_RETRIES:
                    delay = _reconnect_backoff_s(attempt)
                    log.warning(
                        f"{name}: transient gRPC during arm "
                        f"(attempt {attempt}/{_ARM_RETRIES}): {exc!r} "
                        f"— reconnecting in {delay:.2f}s"
                    )
                    await asyncio.sleep(delay)
                    drone = await connect_drone(name, drone_id, allow_standalone)
                    await wait_connected(drone, name)
                else:
                    log.error(
                        f"{name}: giving up arm after {attempt} attempts "
                        f"— reason: {exc!r}"
                    )
                    raise
    except Exception:
        # Pre-barrier failure — abort route phase for all drones
        abort_event.set()
        barrier_event.set()  # unblock drones waiting on barrier
        raise

    if takeoff_stalled:
        log.info(f"{name}: reconnecting for fresh gRPC channel")
        drone = await connect_drone(name, drone_id, allow_standalone)
        await wait_connected(drone, name)

    # ── Takeoff barrier ──────────────────────────────────────────────────
    async with barrier_lock:
        barrier_count[0] += 1
        if barrier_count[0] >= active_drones:
            log.info(
                f"{name}: last drone ready — releasing barrier "
                f"({active_drones} drones)"
            )
            barrier_event.set()

    await barrier_event.wait()

    if abort_event.is_set():
        log.error(f"{name}: pre-barrier abort — landing safely")
        try:
            await drone.action.land()
        except Exception:
            pass
        return

    log.info(f"{name}: barrier released — starting route")

    # ── Route phase + RTL ────────────────────────────────────────────────
    try:
        resume_idx = 0
        resume_pos: Optional[Tuple[float, float]] = None
        recharge_cycle = 0
        while True:
            route_done = False
            for attempt in range(1, _ROUTE_RETRIES + 1):
                try:
                    await fly_route(
                        drone, profile, waypoints, speed_mps,
                        start_idx=resume_idx,
                        resume_pos_ned=resume_pos,
                        recharge_cfg=recharge_cfg,
                        battery_monitor=battery_monitor,
                        survivor_tracker=survivor_tracker,
                    )
                    route_done = True
                    break
                except RechargeRequested as rr:
                    recharge_cycle += 1
                    log.info(
                        f"{name}: RECHARGE_SAVE cycle={recharge_cycle} "
                        f"wp_idx={rr.waypoint_idx} "
                        f"saved_NED=({rr.ned_n:.1f}, {rr.ned_e:.1f}) "
                        f"battery={rr.battery:.1f}%"
                    )
                    resume_idx = rr.waypoint_idx
                    resume_pos = (rr.ned_n, rr.ned_e)
                    log.info(
                        f"{name}: RECHARGE_RTL start (cycle {recharge_cycle})"
                    )
                    try:
                        await return_to_hub_and_land(drone, profile, speed_mps)
                    except Exception as exc:
                        log.warning(
                            f"{name}: RTL during recharge failed ({exc!r}) "
                            f"— attempting bare land()"
                        )
                        try:
                            await drone.action.land()
                        except Exception:
                            pass
                    assert battery_monitor is not None
                    await battery_monitor.wait_full(
                        name,
                        recharge_cfg.full_threshold if recharge_cfg else None,
                    )
                    log.info(
                        f"{name}: RECHARGE_RESUME re-arming for new cycle"
                    )
                    drone = await connect_drone(
                        name, drone_id, allow_standalone
                    )
                    await wait_connected(drone, name)
                    for re_attempt in range(1, _ARM_RETRIES + 1):
                        try:
                            stalled = await arm_and_takeoff(drone, profile)
                            if stalled:
                                drone = await connect_drone(
                                    name, drone_id, allow_standalone
                                )
                                await wait_connected(drone, name)
                            break
                        except Exception as re_exc:
                            if (
                                _is_grpc_transient(re_exc)
                                and re_attempt < _ARM_RETRIES
                            ):
                                delay = _reconnect_backoff_s(re_attempt)
                                log.warning(
                                    f"{name}: transient gRPC during recharge "
                                    f"re-arm "
                                    f"({re_attempt}/{_ARM_RETRIES}): {re_exc!r} "
                                    f"— reconnecting in {delay:.2f}s"
                                )
                                await asyncio.sleep(delay)
                                drone = await connect_drone(
                                    name, drone_id, allow_standalone
                                )
                                await wait_connected(drone, name)
                            else:
                                log.error(
                                    f"{name}: giving up recharge re-arm after "
                                    f"{re_attempt} attempts — reason: {re_exc!r}"
                                )
                                raise
                    break  # re-enter outer while to retry sweep with resume state
                except Exception as exc:
                    if _is_grpc_transient(exc) and attempt < _ROUTE_RETRIES:
                        delay = _reconnect_backoff_s(attempt)
                        log.warning(
                            f"{name}: transient gRPC during route "
                            f"(attempt {attempt}/{_ROUTE_RETRIES}): {exc!r} "
                            f"— reconnecting in {delay:.2f}s"
                        )
                        await asyncio.sleep(delay)
                        drone = await connect_drone(
                            name, drone_id, allow_standalone
                        )
                        await wait_connected(drone, name)
                    else:
                        log.error(
                            f"{name}: giving up route after {attempt} "
                            f"attempts — reason: {exc!r}"
                        )
                        raise
            if route_done:
                break

        for attempt in range(1, _RTL_RETRIES + 1):
            try:
                await return_to_hub_and_land(drone, profile, speed_mps)
                break
            except Exception as exc:
                if _is_grpc_transient(exc) and attempt < _RTL_RETRIES:
                    delay = _reconnect_backoff_s(attempt)
                    log.warning(
                        f"{name}: transient gRPC during RTL "
                        f"(attempt {attempt}/{_RTL_RETRIES}): {exc!r} "
                        f"— reconnecting in {delay:.2f}s"
                    )
                    await asyncio.sleep(delay)
                    drone = await connect_drone(name, drone_id, allow_standalone)
                    await wait_connected(drone, name)
                else:
                    log.error(
                        f"{name}: giving up RTL after {attempt} attempts "
                        f"— reason: {exc!r}"
                    )
                    raise
    except Exception as exc:
        log.error(f"{name}: route/RTL failed: {exc!r} — attempting safe land")
        try:
            await drone.action.land()
        except Exception:
            log.error(f"{name}: safe land also failed — PX4 failsafe will handle")
        raise


# ---------------------------------------------------------------------------
# Server status probe
# ---------------------------------------------------------------------------


async def _require_stable_dashboard_servers(
    drone_names: List[str], window_s: float,
) -> None:
    """
    Pre-arm MAVSDK stability gate.

    Require every selected drone's dashboard gRPC port to remain
    continuously reachable for the full `window_s` window before any
    arm attempt. If a port drops, reset the stability timer. Fail fast
    with an actionable RuntimeError if stability cannot be achieved
    within an overall budget.

    Rationale: the known failure mode is a mavsdk_server that restarts
    every few seconds (status 134 / callback-queue overload). The
    reconnect retries inside `_run_one_drone` can mask this by
    re-attaching mid-restart, which then hits the next crash at arm
    time. Forcing a sustained green window shifts the failure to
    before any drone leaves the ground.
    """
    if window_s <= 0:
        log.info("MAVSDK stability gate: disabled (--require-stable-mavsdk-s=0)")
        return
    ports = [dashboard_port(DRONE_NAME_TO_ID[n]) for n in drone_names]
    log.info(
        f"MAVSDK stability gate: requiring {window_s:.1f}s continuous "
        f"reachability on dashboard gRPC ports {ports}"
    )
    # Overall budget: give generous headroom for a clean restart to
    # settle (larger of 90 s and 6× the window).
    overall_budget = max(90.0, window_s * 6.0)
    probe_interval = 0.5
    start = time.monotonic()
    stable_since: Optional[float] = None
    last_bad: Tuple[int, ...] = ()
    while True:
        now = time.monotonic()
        if now - start > overall_budget:
            # Per-drone log evidence so the operator knows exactly which
            # mavsdk_server is unhealthy, not just "some port was bad".
            evidence_lines: List[str] = []
            for n in drone_names:
                did = DRONE_NAME_TO_ID[n]
                p = dashboard_port(did)
                hint = _mavsdk_log_hint(did)
                if hint:
                    evidence_lines.append(f"    {n} :{p} — {hint}")
            evidence = (
                "\n  Log evidence:\n" + "\n".join(evidence_lines)
                if evidence_lines
                else ""
            )
            raise RuntimeError(
                f"MAVSDK stability gate FAILED: dashboard gRPC ports did "
                f"not stay up for {window_s:.1f}s within "
                f"{overall_budget:.0f}s. Last bad ports: {list(last_bad)}."
                f"{evidence}\n"
                f"  Likely cause: a mavsdk_server is thrashing "
                f"(status 134 / 'User callback queue too slow').\n"
                f"  Remediation: wait for PX4 to finish booting, ensure "
                f"start_dashboard.sh is running and not in a circuit-breaker "
                f"cooldown, then retry. Disable this gate with "
                f"--require-stable-mavsdk-s 0."
            )
        bad = tuple(
            dashboard_port(DRONE_NAME_TO_ID[n])
            for n in drone_names
            if not _port_open(dashboard_port(DRONE_NAME_TO_ID[n]))
        )
        if bad:
            if bad != last_bad:
                log.warning(
                    f"MAVSDK stability gate: ports {list(bad)} not ready "
                    f"— resetting stability timer"
                )
            stable_since = None
            last_bad = bad
        else:
            if stable_since is None:
                stable_since = now
                last_bad = ()
                log.info(
                    "MAVSDK stability gate: all selected ports reachable "
                    "— starting stability timer"
                )
            elapsed = now - stable_since
            if elapsed >= window_s:
                log.info(
                    f"MAVSDK stability gate PASSED after {elapsed:.1f}s "
                    f"of continuous reachability"
                )
                return
        await asyncio.sleep(probe_interval)


def _assert_no_server_contention(allow_standalone: bool) -> None:
    """Refuse to run if dashboard AND standalone mavsdk_server ports are
    both bound at mission start.

    Two mavsdk_server processes sharing the same PX4 MAVLink UDP endpoint
    deterministically cause "Socket closed" / UNAVAILABLE during arm.
    Fail fast with a precise diagnosis rather than let retry loops mask it.
    """
    dash_up = _any_dashboard_port_open()
    stand_up = _any_standalone_port_open()
    if dash_up and stand_up:
        contended = _contended_drones()
        per_drone = ", ".join(
            f"{n} (dashboard :{dashboard_port(DRONE_NAME_TO_ID[n])} + "
            f"standalone :{standalone_port(DRONE_NAME_TO_ID[n])})"
            for n in contended
        ) or "(no single drone has both ports bound, but dashboard and standalone are both active on different drones)"
        raise RuntimeError(
            "MAVSDK server contention detected at startup: both dashboard "
            "ports (50051-50054) AND standalone fallback ports (50061-50064) "
            "are bound. Two mavsdk_server instances sharing the same PX4 "
            "UDP endpoint will cause repeated 'Socket closed' / UNAVAILABLE "
            "errors during arm.\n"
            f"  Contended drones: {per_drone}\n"
            "  Remediation: kill the stale standalone processes "
            "(`pkill -f mavsdk_server`) or shut down the dashboard "
            "(Ctrl+C in start_dashboard.sh) before retrying."
        )
    if stand_up and not allow_standalone:
        log.warning(
            "Stale standalone mavsdk_server detected on 50061-50064 but "
            "--allow-standalone-fallback not set. The dashboard path is "
            "authoritative; if control-channel errors appear, kill the "
            "stale standalone server with `pkill -f mavsdk_server`."
        )


def _report_server_status(drone_names: List[str]) -> None:
    rows = []
    any_down = False
    for name in drone_names:
        did = DRONE_NAME_TO_ID[name]
        port = dashboard_port(did)
        up = _port_open(port)
        hint = None if up else _mavsdk_log_hint(did)
        if not up:
            any_down = True
        rows.append((name, port, "UP" if up else "DOWN", hint))

    log.info("── dashboard mavsdk_server status ──────────────────────")
    for name, port, status, hint in rows:
        log.info(f"  {name:<12} :{port}  {status}")
        if hint:
            log.info(f"    ↳ {hint}")
    if any_down:
        log.warning(
            "One or more mavsdk_server instances are DOWN. "
            "Either start_dashboard.sh is not running, or its mavsdk_server "
            "wrapper has tripped its circuit breaker. "
            "Inspect logs/mavsdk_server_*.out and restart start_dashboard.sh, "
            "or pass --allow-standalone-fallback to spawn a one-shot server "
            "(only safe when the dashboard is fully stopped)."
        )
    log.info("────────────────────────────────────────────────────────")


# ---------------------------------------------------------------------------
# Top-level orchestrator
# ---------------------------------------------------------------------------


async def run(
    drone_names: List[str],
    speed_mps: float,
    allow_standalone: bool,
    all_resolved: Dict[str, List[ResolvedWaypoint]],
    recharge_cfg: Optional[RechargeConfig] = None,
    require_stable_mavsdk_s: float = 10.0,
) -> None:
    # Refuse to start if two mavsdk_server instances are competing over the
    # same PX4 UDP endpoints — that would deterministically reproduce the
    # "Socket closed / UNAVAILABLE" control-channel failures at arm.
    _assert_no_server_contention(allow_standalone)

    _report_server_status(drone_names)

    # Pre-arm MAVSDK stability gate. When --allow-standalone-fallback is
    # set and no dashboard port is up at all, skip the gate with a clear
    # warning — the user has explicitly opted into standalone servers.
    if require_stable_mavsdk_s > 0:
        if allow_standalone and not _any_dashboard_port_open():
            log.warning(
                "MAVSDK stability gate: skipping because "
                "--allow-standalone-fallback is set and no dashboard "
                "port is bound (standalone path will be used)."
            )
        else:
            await _require_stable_dashboard_servers(
                drone_names, require_stable_mavsdk_s,
            )
    log.info(f"mission speed: {speed_mps:.2f} m/s")
    log.info(
        f"offboard keepalive: {_OFFBOARD_KEEPALIVE_HZ:.2f} Hz "
        f"(env MISSION_OFFBOARD_KEEPALIVE_HZ)"
    )

    # Start dashboard battery monitor if auto-recharge is enabled. Fail
    # fast before any drone arms if the WS is unreachable.
    battery_monitor: Optional[BatteryMonitor] = None
    if recharge_cfg is not None and recharge_cfg.enabled:
        eligible = sorted(set(recharge_cfg.drones) & set(drone_names))
        log.info(
            f"auto-recharge ENABLED: threshold={recharge_cfg.threshold:.1f}% "
            f"full={recharge_cfg.full_threshold:.1f}% drones={eligible} "
            f"ws={recharge_cfg.ws_url}"
        )
        battery_monitor = BatteryMonitor(recharge_cfg)
        await battery_monitor.start()
    else:
        log.info("auto-recharge DISABLED — mission will not react to battery")

    # Survivor discovery state. main() already called initialize_mission_state
    # before the lawnmower subprocess so the mission_id + env var are set;
    # this second call with the same env var preserves the existing state
    # (lawnmower-phase discoveries carry forward into the route phase).
    survivor_state: Optional[SurvivorState] = None
    survivor_catalog: Optional[SurvivorCatalog] = None
    try:
        survivor_state, survivor_catalog, mission_id = initialize_mission_state(
            drone_names,
        )
        log.info(
            f"survivor-state: mission_id={mission_id} "
            f"total={len(survivor_catalog.all_ids())} "
            f"already_discovered={len(survivor_state.discovered_ids())}"
        )
    except Exception as exc:
        log.warning(
            f"survivor-state: init failed ({exc!r}) — route will run "
            f"without survivor discovery"
        )

    active = len(drone_names)
    barrier_count: List[int] = [0]
    barrier_lock = asyncio.Lock()
    barrier_event = asyncio.Event()
    abort_event = asyncio.Event()

    coros = []
    for i, name in enumerate(drone_names):
        coros.append(
            _run_one_drone(
                name=name,
                drone_id=DRONE_NAME_TO_ID[name],
                profile=DRONE_PROFILES[name],
                waypoints=all_resolved[name],
                speed_mps=speed_mps,
                allow_standalone=allow_standalone,
                stagger_delay=i * _LAUNCH_STAGGER_S,
                barrier_count=barrier_count,
                barrier_lock=barrier_lock,
                barrier_event=barrier_event,
                abort_event=abort_event,
                active_drones=active,
                recharge_cfg=recharge_cfg,
                battery_monitor=battery_monitor,
                survivor_catalog=survivor_catalog,
                survivor_state=survivor_state,
            )
        )

    try:
        results = await asyncio.gather(*coros, return_exceptions=True)
    finally:
        if battery_monitor is not None:
            await battery_monitor.stop()

    failures = [
        (name, exc)
        for name, exc in zip(drone_names, results)
        if isinstance(exc, Exception)
    ]
    for name, exc in failures:
        log.error(f"{name}: FAILED — {exc}")

    if failures:
        raise RuntimeError(
            f"Route mission failed for: {', '.join(n for n, _ in failures)}"
        )

    log.info("All drones completed designated route and landed at charging hubs.")


# ---------------------------------------------------------------------------
# Preflight validation
# ---------------------------------------------------------------------------


def preflight_validate(
    drone_names: List[str],
    all_resolved: Dict[str, List[ResolvedWaypoint]],
    bcoords: Dict[str, Tuple[float, float, float]],
    house_cc: Tuple[float, float, float],
    indian_cc: Tuple[float, float, float],
) -> bool:
    """
    Resolve and print all named waypoints, computed cluster centers,
    front approach points, and overlap safety validation status.
    Returns True if all checks pass.
    """
    print("\n=== DESIGNATED ROUTE — PREFLIGHT VALIDATION ===")
    all_pass = True

    # ── 1. Named waypoints ───────────────────────────────────────────────
    print("\n[1] Named waypoint resolution:")
    for name in drone_names:
        profile = DRONE_PROFILES[name]
        wps = all_resolved[name]
        print(
            f"\n  {name}  (altitude={profile.altitude_m}m, "
            f"hub=({profile.hub_x}, {profile.hub_y}), {len(wps)} waypoints):"
        )
        for wp in wps:
            tag = "charging" if wp.is_charging else (
                "cluster " if wp.is_cluster else "building"
            )
            print(
                f"    [{tag}] {wp.name:<35} "
                f"center=({wp.world_x:>8.2f}, {wp.world_y:>7.2f})"
            )

    # ── 2. Cluster centers ───────────────────────────────────────────────
    print(f"\n[2] Computed cluster centers:")
    print(
        f"  house cluster:        "
        f"({house_cc[0]:.2f}, {house_cc[1]:.2f}, {house_cc[2]:.2f})"
    )
    print(f"    members: {', '.join(HOUSE_CLUSTER_MEMBERS)}")
    print(
        f"  indian_house cluster: "
        f"({indian_cc[0]:.2f}, {indian_cc[1]:.2f}, {indian_cc[2]:.2f})"
    )
    print(f"    members: {', '.join(INDIAN_HOUSE_CLUSTER_MEMBERS)}")

    # ── 3. Front approach points ─────────────────────────────────────────
    print(f"\n[3] Front approach points:")
    for name in drone_names:
        print(f"\n  {name}:")
        for wp in all_resolved[name]:
            if wp.is_charging:
                print(f"    {wp.name:<35} -> direct fly-to (no standoff)")
            else:
                print(
                    f"    {wp.name:<35} -> "
                    f"approach=({wp.approach_x:>8.2f}, {wp.approach_y:>7.2f})  "
                    f"standoff={wp.standoff_m:.2f}m"
                )

    # ── 4. Overlap safety validation ─────────────────────────────────────
    print(f"\n[4] Overlap safety validation:")
    for name in drone_names:
        for wp in all_resolved[name]:
            if wp.is_charging:
                continue
            if wp.is_cluster and wp.cluster_members:
                safe = True
                for m in wp.cluster_members:
                    mx, my = bcoords[m][0], bcoords[m][1]
                    m_cr = clearance_radius(m)
                    dist = math.hypot(wp.approach_x - mx, wp.approach_y - my)
                    if dist < m_cr:
                        safe = False
                        print(
                            f"  FAIL  {name}/{wp.name}: overlaps {m} "
                            f"(dist={dist:.2f} < cr={m_cr:.2f})"
                        )
                        all_pass = False
                if safe:
                    print(f"  PASS  {name}/{wp.name}")
            else:
                cr = clearance_radius(wp.name)
                dist = math.hypot(
                    wp.approach_x - wp.world_x, wp.approach_y - wp.world_y,
                )
                if dist < cr:
                    print(
                        f"  FAIL  {name}/{wp.name}: inside footprint "
                        f"(dist={dist:.2f} < cr={cr:.2f})"
                    )
                    all_pass = False
                else:
                    print(f"  PASS  {name}/{wp.name}")

    # ── 5. Altitude assignments ──────────────────────────────────────────
    print(f"\n[5] Altitude assignments:")
    expected = {
        "drone_ne": 30.0, "drone_nw": 33.0,
        "drone_sw": 36.0, "drone_se": 39.0,
    }
    for name in drone_names:
        p = DRONE_PROFILES[name]
        ok = abs(p.altitude_m - expected[name]) < 1e-6
        status = "PASS" if ok else "FAIL"
        print(
            f"  {name}: {p.altitude_m:.1f}m  "
            f"expected={expected[name]:.1f}m  [{status}]"
        )
        if not ok:
            all_pass = False

    print(
        f"\n=== RESULT: "
        f"{'ALL PASS' if all_pass else 'FAILURES — see above'} ===\n"
    )
    return all_pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=(
            "Designated-route building inspection.  Runs lawnmower_search.py "
            "first, then sends each drone on a pre-assigned inspection route.  "
            "Battery display is dashboard-visualization only."
        )
    )
    p.add_argument(
        "--speed", type=float, default=12.0,
        help="Mission flight speed in m/s (default: 12)",
    )
    p.add_argument(
        "--drones", nargs="+",
        choices=list(DRONE_NAME_TO_ID.keys()),
        default=list(DRONE_NAME_TO_ID.keys()),
        help="Drone name subset to run (default: all four)",
    )
    p.add_argument(
        "--allow-standalone-fallback", action="store_true",
        help="Allow standalone MAVSDK servers when dashboard servers are absent.",
    )
    p.add_argument(
        "--preflight-only", action="store_true",
        help=(
            "Resolve all waypoints, compute approach points, "
            "validate overlap safety, and print results.  No flight."
        ),
    )
    p.add_argument(
        "--skip-lawnmower", action="store_true",
        help="Skip the lawnmower search phase (debugging only).",
    )
    p.add_argument(
        "--require-stable-mavsdk-s", type=float, default=10.0,
        help=(
            "Seconds that every selected drone's dashboard gRPC port "
            "(50051-50054) must stay continuously reachable before the "
            "mission is allowed to arm. Set to 0 to disable the gate. "
            "Default: 10.0"
        ),
    )
    add_recharge_cli_args(p)
    return p.parse_args()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    args = parse_args()

    # ── Mission UI state: disable scan-cover overlay for skip-lawnmower ──
    # The scan-cover overlay only makes sense during the exploratory
    # lawnmower sweep, where progressive reveal communicates "this area has
    # been scanned". A skip-lawnmower run goes straight to the designated
    # route, so we hide the overlay so operators see the real map. The
    # flag is reset in finally and again via atexit (handles SIGINT).
    if args.skip_lawnmower:
        write_mission_ui_state(disable_scan_overlay=True)
        atexit.register(_clear_mission_ui_state_atexit)
    else:
        # Defensive reset — if a prior crashed run left the flag stuck on,
        # clear it now so the normal lawnmower path always starts clean.
        write_mission_ui_state(disable_scan_overlay=False)

    # ── Load building coordinates ────────────────────────────────────────
    bcoords = load_building_coords()
    log.info(f"Loaded {len(bcoords)} building models from target_buildings.json")

    # Validate cluster members exist
    for label, members in [
        ("house cluster", HOUSE_CLUSTER_MEMBERS),
        ("indian_house cluster", INDIAN_HOUSE_CLUSTER_MEMBERS),
    ]:
        for m in members:
            if m not in bcoords:
                log.error(f"{label} member '{m}' not found in building_models")
                sys.exit(1)

    # Compute cluster centers and clearance radii
    house_cc = compute_cluster_center(HOUSE_CLUSTER_MEMBERS, bcoords)
    indian_cc = compute_cluster_center(INDIAN_HOUSE_CLUSTER_MEMBERS, bcoords)
    house_cr = cluster_clearance(house_cc, HOUSE_CLUSTER_MEMBERS, bcoords)
    indian_cr = cluster_clearance(indian_cc, INDIAN_HOUSE_CLUSTER_MEMBERS, bcoords)

    log.info(
        f"house cluster center: ({house_cc[0]:.2f}, {house_cc[1]:.2f})  "
        f"clearance={house_cr:.2f}m"
    )
    log.info(
        f"indian_house cluster center: ({indian_cc[0]:.2f}, {indian_cc[1]:.2f})  "
        f"clearance={indian_cr:.2f}m"
    )

    # ── Resolve routes ───────────────────────────────────────────────────
    all_resolved: Dict[str, List[ResolvedWaypoint]] = {}
    for name in args.drones:
        try:
            all_resolved[name] = resolve_route(
                name, bcoords, house_cc, indian_cc, house_cr, indian_cr,
            )
            log.info(f"{name}: {len(all_resolved[name])} waypoints resolved")
        except KeyError as exc:
            log.error(str(exc))
            sys.exit(1)

    # ── Preflight validation ─────────────────────────────────────────────
    ok = preflight_validate(
        args.drones, all_resolved, bcoords, house_cc, indian_cc,
    )

    if args.preflight_only:
        sys.exit(0 if ok else 1)
    if not ok:
        log.error("Preflight validation failed — aborting mission.")
        sys.exit(1)

    # Build the shared recharge config up-front so both the lawnmower
    # subprocess and the route phase use identical thresholds/drones.
    recharge_cfg = build_recharge_config(args)

    # ── Initialize survivor discovery state BEFORE spawning lawnmower ────
    # Normal path: wipe the state file for a fresh mission and export
    # GODEYE_SURVIVOR_MISSION_ID so the lawnmower subprocess inherits the
    # id and preserves state at its own startup.
    #
    # Skip-lawnmower path: seed `discovered` from the explicit whitelist
    # SKIP_LAWNMOWER_BASELINE_IDS so the dashboard starts the mission
    # with a fixed set of survivors already revealed. per_drone starts
    # at zero for every drone — the baseline is synthetic and is not
    # credited to any physical drone; only real descend-phase discoveries
    # increment per_drone counts.
    #
    # Either failure is non-fatal — the mission still flies, just without
    # survivor tracking.
    try:
        if args.skip_lawnmower:
            _state, _catalog, _mission_id, _seeded = (
                initialize_mission_state_skip_lawnmower(args.drones)
            )
            _snap = _state.read() or {}
            _discovered = _snap.get("discovered", {}) if isinstance(_snap, dict) else {}
            _per_drone = _snap.get("per_drone", {}) if isinstance(_snap, dict) else {}
            _total = _snap.get("total", len(_catalog.all_ids()))
            log.info(
                f"survivor-state: skip-lawnmower WHITELIST seeded "
                f"mission_id={_mission_id} "
                f"baseline={len(_discovered)}/{_total} "
                f"seeded_ids={_seeded} "
                f"per_drone={_per_drone}"
            )
        else:
            _state, _catalog, _mission_id = initialize_mission_state(args.drones)
            log.info(
                f"survivor-state: initialized mission_id={_mission_id} "
                f"total={len(_catalog.all_ids())} "
                f"non_building={len(_catalog.non_building_ids())}"
            )
    except Exception as exc:
        log.warning(
            f"survivor-state: initialization failed ({exc!r}) — mission will "
            f"run without survivor discovery tracking"
        )

    # ── Run lawnmower search first ───────────────────────────────────────
    if not args.skip_lawnmower:
        lawnmower_script = Path(__file__).resolve().parent / "lawnmower_search.py"
        log.info(f"Starting lawnmower search: {lawnmower_script}")

        lm_cmd = [sys.executable, str(lawnmower_script)]
        if args.allow_standalone_fallback:
            lm_cmd.append("--allow-standalone-fallback")
        if len(args.drones) < len(DRONE_NAME_TO_ID):
            lm_cmd.extend(["--drones"] + args.drones)
        # Forward recharge flags so the lawnmower subprocess shares config.
        lm_cmd.extend(recharge_args_for_subprocess(args))

        result = subprocess.run(lm_cmd)
        if result.returncode != 0:
            log.error(
                f"Lawnmower search failed (exit code {result.returncode})"
            )
            sys.exit(1)

        log.info("Lawnmower search complete — resting 10 seconds")
        time.sleep(10)
    else:
        log.info("Skipping lawnmower phase (--skip-lawnmower)")

    # ── Run designated route mission ─────────────────────────────────────
    try:
        asyncio.run(
            run(
                args.drones, args.speed, args.allow_standalone_fallback,
                all_resolved, recharge_cfg=recharge_cfg,
                require_stable_mavsdk_s=args.require_stable_mavsdk_s,
            )
        )
    finally:
        # Always clear the overlay-disable flag on normal exit; atexit also
        # covers the abnormal-exit path.
        if args.skip_lawnmower:
            write_mission_ui_state(disable_scan_overlay=False)


if __name__ == "__main__":
    main()
