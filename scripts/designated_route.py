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
    - Descends to world z = 3.0 m for close inspection.
    - Ascends back to cruise altitude.
    - Continues to the next waypoint.

BATTERY SEMANTICS (authoritative):
    Battery percentage is DASHBOARD-VISUALIZATION ONLY. This script NEVER
    reads, checks, or acts on battery percentage. Drones complete their full
    designated route regardless of the displayed battery level.

Usage:
    python scripts/designated_route.py [options]

    --speed FLOAT                 Mission speed in m/s (default: 12)
    --drones NAME [NAME ...]      Subset of drones to run
    --allow-standalone-fallback   Allow standalone MAVSDK servers
    --preflight-only              Resolve waypoints and validate, then exit
    --skip-lawnmower              Skip the lawnmower phase (for debugging)
"""
import argparse
import asyncio
import json
import logging
import math
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from mavsdk import System
from mavsdk.offboard import OffboardError, PositionNedYaw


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

# Inspect altitude — drones descend to world z = 3.0 at each non-charging
# waypoint.  Converted to NED relative to the shared home altitude.
INSPECT_WORLD_Z = 3.0
_HOME_WORLD_Z = 2.49  # World z of all drone spawn positions

# Building footprint safety margin added beyond clearance radius
SAFETY_MARGIN_M = 3.0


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
    "drone_nw": DroneProfile("drone_nw", 33.0, -25.0,  85.0),
    "drone_sw": DroneProfile("drone_sw", 36.0, -25.0, -90.0),
    "drone_se": DroneProfile("drone_se", 39.0, 150.0, -90.0),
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

        resolved.append(ResolvedWaypoint(
            wp_name, wx, wy, wz, ax, ay, standoff, False, is_clust, members,
        ))

    return resolved


# ---------------------------------------------------------------------------
# MAVSDK connection helpers (pattern from lawnmower_search.py)
# ---------------------------------------------------------------------------

_PORT_PROBE_RETRIES = 15
_PORT_PROBE_INTERVAL_S = 1.0


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


async def connect_drone(
    name: str, drone_id: int, allow_standalone: bool,
) -> System:
    """
    Connect to a running mavsdk_server instance.

    Prefers dashboard gRPC ports (50051-50054).  Retries the port probe up
    to _PORT_PROBE_RETRIES times.  Falls back to standalone (50061-50064)
    only when --allow-standalone-fallback is set.
    """
    dash_port = dashboard_port(drone_id)

    for attempt in range(1, _PORT_PROBE_RETRIES + 1):
        if _port_open(dash_port):
            log.info(
                f"{name}: attaching to dashboard mavsdk_server :{dash_port} "
                f"(probe attempt {attempt})"
            )
            drone = System(mavsdk_server_address="localhost", port=dash_port)
            await drone.connect()
            return drone
        log.warning(
            f"{name}: :{dash_port} not ready "
            f"(attempt {attempt}/{_PORT_PROBE_RETRIES})"
        )
        await asyncio.sleep(_PORT_PROBE_INTERVAL_S)

    if not allow_standalone:
        raise RuntimeError(
            f"{name}: dashboard mavsdk_server :{dash_port} not reachable after "
            f"{_PORT_PROBE_RETRIES} attempts.  Start the dashboard first, or "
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

_OFFBOARD_KEEPALIVE_HZ = 5.0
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


# ---------------------------------------------------------------------------
# Route flight with vertical inspect
# ---------------------------------------------------------------------------


async def fly_route(
    drone: System,
    profile: DroneProfile,
    waypoints: List[ResolvedWaypoint],
    speed_mps: float,
) -> None:
    """
    Fly the designated route in offboard mode.

    At each non-charging waypoint, perform a vertical inspect maneuver:
    descend to world z = 3.0, then ascend back to cruise altitude, keeping
    horizontal position fixed.

    NOTE: This function never reads or acts on battery percentage.
    """
    name = profile.name
    alt_down = -profile.altitude_m
    inspect_down = -(INSPECT_WORLD_Z - _HOME_WORLD_Z)

    # PX4 envelope params (safe profile from lawnmower)
    await _set_param_best_effort(drone, name, "MPC_XY_VEL_MAX", 12.0)
    await _set_param_best_effort(drone, name, "MPC_ACC_HOR", 3.0)
    await drone.action.set_maximum_speed(speed_mps)

    # Seed offboard with current position
    init_n, init_e = 0.0, 0.0

    async def _get_pos():
        nonlocal init_n, init_e
        async for pv in drone.telemetry.position_velocity_ned():
            init_n = pv.position.north_m
            init_e = pv.position.east_m
            return

    try:
        await asyncio.wait_for(_get_pos(), timeout=10.0)
    except asyncio.TimeoutError:
        log.warning(f"{name}: initial position read timed out — seeding at NED(0,0)")

    init_sp = PositionNedYaw(init_n, init_e, alt_down, 0.0)
    target_ref: List[PositionNedYaw] = [init_sp]
    await drone.offboard.set_position_ned(init_sp)

    try:
        await drone.offboard.start()
    except OffboardError as exc:
        raise RuntimeError(f"{name}: cannot enter offboard mode: {exc}")

    stop_event = asyncio.Event()
    keepalive = asyncio.create_task(_keepalive_loop(drone, target_ref, stop_event))

    try:
        log.info(f"{name}: route start — {len(waypoints)} waypoints")
        for idx, wp in enumerate(waypoints):
            # Convert approach point from world frame to NED
            target_n = wp.approach_y - profile.hub_y
            target_e = wp.approach_x - profile.hub_x

            tag = "charging" if wp.is_charging else (
                "cluster" if wp.is_cluster else "building"
            )
            log.info(
                f"{name}: wp {idx + 1}/{len(waypoints)} [{tag}] '{wp.name}' "
                f"approach=({wp.approach_x:.1f}, {wp.approach_y:.1f}) "
                f"NED({target_n:.1f}N, {target_e:.1f}E)"
            )

            # Fly to approach point at cruise altitude
            await _fly_to(drone, name, target_n, target_e, alt_down, target_ref)

            # Vertical inspect maneuver at non-charging waypoints
            if not wp.is_charging:
                log.info(
                    f"{name}: inspect descend -> world z={INSPECT_WORLD_Z}"
                )
                await _fly_to(
                    drone, name, target_n, target_e, inspect_down, target_ref,
                )
                log.info(
                    f"{name}: inspect ascend -> {profile.altitude_m:.1f} m"
                )
                await _fly_to(
                    drone, name, target_n, target_e, alt_down, target_ref,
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
) -> None:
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
                    log.warning(
                        f"{name}: transient gRPC during arm "
                        f"(attempt {attempt}/{_ARM_RETRIES}): {exc!r}"
                    )
                    await asyncio.sleep(2.0)
                    drone = await connect_drone(name, drone_id, allow_standalone)
                    await wait_connected(drone, name)
                else:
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
        for attempt in range(1, _ROUTE_RETRIES + 1):
            try:
                await fly_route(drone, profile, waypoints, speed_mps)
                break
            except Exception as exc:
                if _is_grpc_transient(exc) and attempt < _ROUTE_RETRIES:
                    log.warning(
                        f"{name}: transient gRPC during route "
                        f"(attempt {attempt}/{_ROUTE_RETRIES}): {exc!r}"
                    )
                    await asyncio.sleep(2.0)
                    drone = await connect_drone(name, drone_id, allow_standalone)
                    await wait_connected(drone, name)
                else:
                    raise

        for attempt in range(1, _RTL_RETRIES + 1):
            try:
                await return_to_hub_and_land(drone, profile, speed_mps)
                break
            except Exception as exc:
                if _is_grpc_transient(exc) and attempt < _RTL_RETRIES:
                    log.warning(
                        f"{name}: transient gRPC during RTL "
                        f"(attempt {attempt}/{_RTL_RETRIES}): {exc!r}"
                    )
                    await asyncio.sleep(2.0)
                    drone = await connect_drone(name, drone_id, allow_standalone)
                    await wait_connected(drone, name)
                else:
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


def _report_server_status(drone_names: List[str]) -> None:
    rows = []
    any_down = False
    for name in drone_names:
        did = DRONE_NAME_TO_ID[name]
        port = dashboard_port(did)
        up = _port_open(port)
        if not up:
            any_down = True
        rows.append((name, port, "UP" if up else "DOWN"))

    log.info("── dashboard mavsdk_server status ──────────────────────")
    for name, port, status in rows:
        log.info(f"  {name:<12} :{port}  {status}")
    if any_down:
        log.warning(
            "One or more mavsdk_server instances are DOWN. "
            "Restart start_dashboard.sh or pass --allow-standalone-fallback."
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
) -> None:
    _report_server_status(drone_names)
    log.info(f"mission speed: {speed_mps:.2f} m/s")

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
            )
        )

    results = await asyncio.gather(*coros, return_exceptions=True)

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
    return p.parse_args()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    args = parse_args()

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

    # ── Run lawnmower search first ───────────────────────────────────────
    if not args.skip_lawnmower:
        lawnmower_script = Path(__file__).resolve().parent / "lawnmower_search.py"
        log.info(f"Starting lawnmower search: {lawnmower_script}")

        lm_cmd = [sys.executable, str(lawnmower_script)]
        if args.allow_standalone_fallback:
            lm_cmd.append("--allow-standalone-fallback")
        if len(args.drones) < len(DRONE_NAME_TO_ID):
            lm_cmd.extend(["--drones"] + args.drones)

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
    asyncio.run(
        run(args.drones, args.speed, args.allow_standalone_fallback, all_resolved)
    )


if __name__ == "__main__":
    main()
