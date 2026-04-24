#!/usr/bin/env python3
"""
Concurrent 4-drone lawnmower sector search mission.

BATTERY SEMANTICS:
    The virtual battery model in dashboard_backend.py drains while airborne
    and charges while a drone rests near its charging pad. This battery is
    still dashboard-generated and does NOT affect MAVSDK flight commands or
    Gazebo physics. However, when --recharge-threshold is active (default
    on, for drone_nw/drone_ne/drone_se), this script reads the dashboard
    battery via the telemetry WebSocket and returns the triggering drone
    to its hub, waits for recharge, and resumes the mission from the saved
    waypoint. drone_sw is excluded from auto-recharge by default.

Usage:
    python scripts/lawnmower_search.py [options]

    --step FLOAT                  Y-axis stepover in metres (default: 10)
    --speed FLOAT                 Mission speed in m/s (default: 20)
    --drones NAME [NAME ...]      Subset of drones to run
    --allow-standalone-fallback   Allow standalone MAVSDK servers when
                                  dashboard servers are absent
    --preflight-only              Validate waypoints and exit without flying
    --recharge-threshold FLOAT    Battery % for RTL trigger (default 20)
    --recharge-full-threshold FLOAT  Full % needed to resume (default 100)
    --recharge-drones NAME [...]  Eligible drones (default excludes drone_sw)
    --disable-auto-recharge       Disable the auto-recharge cycle
    --dashboard-ws-url URL        Telemetry WS URL
"""
import argparse
import asyncio
import inspect
import json
import logging
import math
import os
import socket
import sys
import tempfile
import time
from dataclasses import dataclass, fields as dc_fields, replace as dc_replace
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
)
from survivor_state import (
    SurvivorCatalog,
    SurvivorState,
    SurvivorTracker,
    initialize_mission_state,
)


# ---------------------------------------------------------------------------
# Motion profile — mission pacing / tuning (performance vs. safety)
# ---------------------------------------------------------------------------
#
# Presets balance mission duration against margin for telemetry stalls,
# downwash interference at takeoff, and PX4 auto-mode stability. The `safe`
# profile exactly reproduces the pre-tuning behaviour. `balanced` and `fast`
# shorten the whole mission by raising climb rate, relaxing the waypoint
# arrival radius (so the drone doesn't brake to a crawl at each corner),
# and raising the PX4 XY velocity ceiling.
#
# Every field can be overridden independently on the CLI (e.g.
# `--motion-profile fast --arrival-radius-m 5.0`).
#
# PX4 params written best-effort; if the firmware rejects one, we log a
# warning and continue — the mission never aborts on a param failure.


@dataclass
class MotionProfile:
    name: str = "safe"
    # Takeoff pacing
    takeoff_duration_s: float = 10.0       # target seconds to reach full altitude
    takeoff_min_speed: float = 2.0         # MPC_TKO_SPEED floor (m/s)
    takeoff_max_speed: float = 8.0         # MPC_TKO_SPEED ceiling (m/s)
    altitude_ready_fraction: float = 0.92  # proceed to sweep when >= fraction of target alt
    launch_stagger_s: float = 0.30         # per-drone offset before arm (downwash spacing)
    # Sweep pacing
    arrival_radius_m: float = 4.0          # waypoint considered reached within this radius
    # Horizontal velocity / acceleration envelope (None = leave PX4 default)
    xy_vel_max: Optional[float] = None     # MPC_XY_VEL_MAX
    xy_cruise: Optional[float] = None      # MPC_XY_CRUISE (overrides --speed)
    xy_acc_hor: Optional[float] = None     # MPC_ACC_HOR
    # Descent / landing (None = leave PX4 default)
    rtl_descend_speed: Optional[float] = None  # MPC_Z_VEL_MAX_DN
    land_speed: Optional[float] = None         # MPC_LAND_SPEED

    def summary(self) -> str:
        def _fmt(v):
            return f"{v:.2f}" if isinstance(v, (int, float)) else str(v)
        return (
            f"profile={self.name} "
            f"tko_dur={_fmt(self.takeoff_duration_s)}s "
            f"tko_spd=[{_fmt(self.takeoff_min_speed)}..{_fmt(self.takeoff_max_speed)}] "
            f"alt_ready={_fmt(self.altitude_ready_fraction)} "
            f"stagger={_fmt(self.launch_stagger_s)}s "
            f"arr_r={_fmt(self.arrival_radius_m)}m "
            f"xy_vel_max={self.xy_vel_max} "
            f"xy_cruise={self.xy_cruise} "
            f"acc_hor={self.xy_acc_hor} "
            f"descend={self.rtl_descend_speed} "
            f"land={self.land_speed}"
        )


# Preset table. Numbers chosen so `balanced` and `fast` stay inside PX4's
# stable envelope for the IRIS-class quad model used in this sim.
MOTION_PROFILES: Dict[str, MotionProfile] = {
    "safe": MotionProfile(
        name="safe",
        takeoff_duration_s=10.0,
        takeoff_min_speed=2.0,
        takeoff_max_speed=8.0,
        altitude_ready_fraction=0.92,
        launch_stagger_s=0.30,
        arrival_radius_m=4.0,
        # Explicit velocity ceiling and acceleration cap so that stale PX4
        # params from previous scripts (e.g. arm_takeoff_20m.py which writes
        # MPC_XY_VEL_MAX=30 and MPC_ACC_HOR=10) cannot cause RTL overshoot.
        # At MPC_XY_VEL_MAX=30 with a ~88 m RTL path the drone cannot brake
        # in time and blows past the hub — setting an explicit ceiling here
        # prevents that regardless of what previous scripts left in PX4 state.
        xy_vel_max=12.0,   # caps absolute horizontal speed during sweep & RTL
        xy_acc_hor=3.0,    # PX4 default; prevents inherited high-accel state
        rtl_descend_speed=1.5,   # safe, deliberate descent
        land_speed=0.7,          # gentle final touchdown
    ),
    "balanced": MotionProfile(
        name="balanced",
        takeoff_duration_s=7.0,
        takeoff_min_speed=2.5,
        takeoff_max_speed=10.0,
        altitude_ready_fraction=0.90,
        launch_stagger_s=0.12,
        arrival_radius_m=5.0,
        xy_vel_max=20.0,
        xy_acc_hor=4.0,
        rtl_descend_speed=2.2,
        land_speed=1.0,
    ),
    "fast": MotionProfile(
        name="fast",
        takeoff_duration_s=5.5,
        takeoff_min_speed=3.5,
        takeoff_max_speed=12.0,
        altitude_ready_fraction=0.88,
        launch_stagger_s=0.08,
        arrival_radius_m=6.0,
        xy_vel_max=28.0,
        xy_acc_hor=5.0,
        rtl_descend_speed=2.8,
        land_speed=1.2,
    ),
}

# Module-level active config, populated in main() before run() starts.
CFG: MotionProfile = MOTION_PROFILES["safe"]


async def _set_param_best_effort(
    drone: System, tag: str, param: str, value: float
) -> None:
    """
    Write a PX4 float parameter, log success or a warning on failure.
    A single param failure must never abort the mission — some firmware
    builds rename or drop parameters between versions.
    """
    try:
        await drone.param.set_param_float(param, float(value))
        log.info(f"{tag}: param {param}={value}")
    except Exception as exc:
        log.warning(f"{tag}: could not set {param}={value}: {exc!r}")

log = logging.getLogger("lawnmower")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)

# ---------------------------------------------------------------------------
# Drone identity mapping (matches dashboard_backend.py DRONES list order)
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
# Per-drone mission profile
# ---------------------------------------------------------------------------


@dataclass
class DroneProfile:
    name: str
    altitude_m: float    # flight altitude (AGL, metres)
    x_min: float
    x_max: float
    y_min: float
    y_max: float
    start_x: float       # sector start corner (world frame)
    start_y: float
    hub_x: float         # charging pad centre == NED home origin (world frame)
    hub_y: float

    def clamp(self, x: float, y: float) -> Tuple[float, float]:
        """Clamp (x, y) to strict sector bounds."""
        return (
            max(self.x_min, min(self.x_max, x)),
            max(self.y_min, min(self.y_max, y)),
        )

    def validate(self, x: float, y: float) -> None:
        """Fail fast if (x, y) violates the assigned sector boundary."""
        if not (self.x_min - 1e-6 <= x <= self.x_max + 1e-6):
            raise ValueError(
                f"[{self.name}] BOUNDARY VIOLATION: "
                f"x={x:.3f} not in [{self.x_min}, {self.x_max}]"
            )
        if not (self.y_min - 1e-6 <= y <= self.y_max + 1e-6):
            raise ValueError(
                f"[{self.name}] BOUNDARY VIOLATION: "
                f"y={y:.3f} not in [{self.y_min}, {self.y_max}]"
            )


# Hub positions match the DRONES spawn entries in dashboard_backend.py:
#   drone_nw → server 50051, spawn (-35,  85)
#   drone_ne → server 50052, spawn (150,  85)
#   drone_se → server 50053, spawn (150, -100)
#   drone_sw → server 50054, spawn (-35, -100)
# The hub is also the MAVSDK/PX4 home origin (NED 0,0) for each drone.
DRONE_PROFILES: Dict[str, DroneProfile] = {
    "drone_ne": DroneProfile(
        name="drone_ne", altitude_m=30.0,
        x_min=57.5,  x_max=150.0, y_min=-7.5, y_max=85.0,
        start_x=150.0, start_y=85.0,
        hub_x=150.0,  hub_y=85.0,
    ),
    "drone_nw": DroneProfile(
        name="drone_nw", altitude_m=33.0,
        x_min=-35.0, x_max=57.5,  y_min=-7.5, y_max=85.0,
        start_x=-35.0, start_y=85.0,
        hub_x=-35.0,  hub_y=85.0,
    ),
    "drone_sw": DroneProfile(
        name="drone_sw", altitude_m=36.0,
        x_min=-35.0, x_max=57.5,  y_min=-100.0, y_max=-7.5,
        start_x=-35.0, start_y=-7.5,
        hub_x=-35.0,  hub_y=-100.0,
    ),
    "drone_se": DroneProfile(
        name="drone_se", altitude_m=39.0,
        x_min=57.5,  x_max=150.0, y_min=-100.0, y_max=-7.5,
        start_x=150.0, start_y=-7.5,
        hub_x=150.0,  hub_y=-100.0,
    ),
}

# ---------------------------------------------------------------------------
# Waypoint generation
# ---------------------------------------------------------------------------


def generate_lawnmower_waypoints(
    profile: DroneProfile,
    step_m: float,
) -> List[Tuple[float, float]]:
    """
    Build S-shaped lawnmower waypoints for the drone's sector.

    The sweep starts at start_corner, crosses the full x-range, then steps
    Y by -step_m (southward) and reverses x direction. This produces the
    classic S/boustrophedon path.

    Every waypoint is first clamped to sector bounds, then validated with a
    strict boundary assertion. If any clamped point fails validation the
    function raises ValueError immediately so the mission aborts before
    any drone arms.

    Returns list of (x, y) world-frame tuples.
    """
    p = profile
    eps = 1e-6

    # Build list of y-values from start_y down to y_min
    y_values: List[float] = []
    y = p.start_y
    while y >= p.y_min - eps:
        y_values.append(max(p.y_min, min(p.y_max, y)))
        y -= step_m

    # First-pass x direction: determined by which x-edge start_x is on.
    start_on_right = (p.start_x >= p.x_max - eps)

    waypoints: List[Tuple[float, float]] = []
    for i, y_val in enumerate(y_values):
        if start_on_right:
            # Even passes go right→left, odd passes left→right
            xs = [p.x_max, p.x_min] if i % 2 == 0 else [p.x_min, p.x_max]
        else:
            # Even passes go left→right, odd passes right→left
            xs = [p.x_min, p.x_max] if i % 2 == 0 else [p.x_max, p.x_min]

        for raw_x in xs:
            cx, cy = p.clamp(raw_x, y_val)
            # Strict assertion — mission fails fast if any point is out of bounds
            p.validate(cx, cy)
            waypoints.append((cx, cy))

    return waypoints


# ---------------------------------------------------------------------------
# MAVSDK connection helpers
# ---------------------------------------------------------------------------


_PORT_PROBE_RETRIES = 15      # attempts to find the dashboard port before giving up
_PORT_PROBE_INTERVAL_S = 1.0  # seconds between port probe retries
# When the dashboard is clearly UP but this specific drone's port is
# momentarily dark (mavsdk_server mid-restart), extend the probe budget
# rather than fall back to a standalone server. A standalone spawn would
# bind a second mavsdk_server to the same PX4 UDP endpoint and create the
# "Socket closed / UNAVAILABLE" control-channel contention seen for drone_sw.
_DASHBOARD_ACTIVE_PROBE_RETRIES = 45


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _any_dashboard_port_open() -> bool:
    """True if ANY of the dashboard gRPC ports (50051-50054) is bound.

    We treat this as proof that start_dashboard.sh is currently managing
    mavsdk_server processes, even if one specific drone's port happens to
    be mid-restart. In that situation spawning a standalone server for the
    dark drone is guaranteed to cause contention with the dashboard
    wrapper, so we never fall back to standalone while any dashboard port
    is alive.
    """
    return any(_port_open(dashboard_port(i)) for i in DRONE_NAME_TO_ID.values())


def _any_standalone_port_open() -> bool:
    """True if a prior standalone mavsdk_server is still bound to 50061-50064."""
    return any(_port_open(standalone_port(i)) for i in DRONE_NAME_TO_ID.values())


async def connect_drone(
    name: str, drone_id: int, allow_standalone: bool
) -> System:
    """
    Connect to a running mavsdk_server instance.

    Prefers the dashboard gRPC servers on ports 50051-50054 (started by
    start_dashboard.sh). Retries the port probe up to _PORT_PROBE_RETRIES
    times (or _DASHBOARD_ACTIVE_PROBE_RETRIES when the dashboard is
    visibly up) to handle the case where one mavsdk_server is mid-restart.

    Falls back to standalone servers on 50061-50064 ONLY when:
        - --allow-standalone-fallback is explicitly set, AND
        - no dashboard port on the machine is currently bound.
    This prevents a common failure mode where a short-lived dashboard
    mavsdk_server crash would spawn a competing standalone server, and
    the two would fight over the same PX4 UDP endpoint (visible as
    repeated 'Socket closed' / UNAVAILABLE during arm for drone_sw).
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
                f"{name}: attaching to dashboard mavsdk_server on :{dash_port} "
                f"(probe attempt {attempt})"
            )
            drone = System(mavsdk_server_address="localhost", port=dash_port)
            await drone.connect()
            return drone
        if attempt == 1 or attempt % 5 == 0 or attempt == max_probes:
            log.warning(
                f"{name}: dashboard server :{dash_port} not ready "
                f"(attempt {attempt}/{max_probes}) — retrying in "
                f"{_PORT_PROBE_INTERVAL_S:.0f}s"
            )
        await asyncio.sleep(_PORT_PROBE_INTERVAL_S)

    # After the probe budget is exhausted, the dashboard status decides
    # whether we can safely fall back to standalone.
    dashboard_still_up = _any_dashboard_port_open()

    if dashboard_still_up:
        # Standalone fallback is UNSAFE here: start_dashboard.sh will keep
        # restarting mavsdk_server for this drone, so a standalone server
        # we spawn will contend with it for the PX4 MAVLink UDP socket.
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
            f"{max_probes} attempts. "
            "Start the dashboard first (`./scripts/start_dashboard.sh`), or "
            "pass --allow-standalone-fallback to allow non-dashboard runs."
        )

    stand_port = standalone_port(drone_id)
    udp = udp_port(drone_id)
    log.info(
        f"{name}: dashboard server absent after retries; standalone fallback "
        f"gRPC :{stand_port}  UDP :{udp}"
    )
    drone = System(port=stand_port)
    await drone.connect(system_address=f"udp://:{udp}")
    return drone


async def wait_connected(drone: System, name: str, timeout_s: float = 40.0) -> None:
    """
    Wait until the underlying MAVLink heartbeat is received (first true edge).

    NOTE: MAVSDK's 3-second hardcoded heartbeat watchdog will flip this back
    to False whenever PX4 SITL's bursty heartbeats have a gap — this is
    cosmetic. gRPC RPC calls still succeed as long as the mavsdk_server
    process is alive (which start_dashboard.sh's restart loop guarantees).
    So we only wait for the first connected=True edge and then proceed.
    """
    async def _inner() -> None:
        async for state in drone.core.connection_state():
            if state.is_connected:
                log.info(f"{name}: MAVLink connected")
                return

    await asyncio.wait_for(_inner(), timeout=timeout_s)


# ---------------------------------------------------------------------------
# Arm and takeoff
# ---------------------------------------------------------------------------

def _takeoff_speed(altitude_m: float) -> float:
    """
    Compute MPC_TKO_SPEED so the drone reaches altitude_m in the
    profile's takeoff_duration_s. Clamped to the profile's min/max speed.
    """
    raw = altitude_m / max(0.5, CFG.takeoff_duration_s)
    return max(CFG.takeoff_min_speed, min(CFG.takeoff_max_speed, raw))


async def arm_and_takeoff(drone: System, profile: DroneProfile) -> bool:
    """Arm and takeoff. Returns True if the altitude telemetry stream stalled
    (in which case the caller should reconnect the System to get a fresh
    gRPC channel before issuing further RPCs)."""
    name = profile.name

    # Set vertical climb rate so the drone reaches target altitude in
    # CFG.takeoff_duration_s seconds. MPC_TKO_SPEED is a PX4 float parameter
    # (m/s) and must be set before arm.
    tko_speed = _takeoff_speed(profile.altitude_m)
    log.info(
        f"{name}: MPC_TKO_SPEED={tko_speed:.2f} m/s "
        f"(target {profile.altitude_m:.1f} m in ~{CFG.takeoff_duration_s:.1f} s)"
    )
    await _set_param_best_effort(drone, name, "MPC_TKO_SPEED", tko_speed)

    log.info(f"{name}: arming")
    await drone.action.arm()
    await asyncio.sleep(0.5)

    log.info(f"{name}: takeoff → {profile.altitude_m:.1f} m")
    await drone.action.set_takeoff_altitude(profile.altitude_m)
    await drone.action.takeoff()

    # Wait until the drone reaches at least altitude_ready_fraction of target
    # altitude, but do not hang forever if the telemetry stream stalls during
    # a heartbeat gap. Outer timeout: 2× expected climb duration + 5 s margin.
    climb_timeout = CFG.takeoff_duration_s * 2.0 + 5.0
    target = profile.altitude_m * CFG.altitude_ready_fraction

    async def _wait_for_altitude() -> None:
        async for pv in drone.telemetry.position_velocity_ned():
            current_alt = -pv.position.down_m
            if current_alt >= target:
                return

    try:
        await asyncio.wait_for(_wait_for_altitude(), timeout=climb_timeout)
        log.info(f"{name}: at altitude — ready for sweep")
        return False
    except asyncio.TimeoutError:
        # Telemetry didn't confirm altitude in time. PX4 is still flying the
        # takeoff (it's an autopilot action, not a streaming command), so
        # sleep long enough for PX4 to finish the takeoff, then tell the
        # caller to reconnect — cancelling the position_velocity_ned stream
        # via wait_for leaves the gRPC channel in a state where the next RPC
        # reliably returns UNAVAILABLE / Connection reset by peer.
        log.warning(
            f"{name}: altitude telemetry timed out after {climb_timeout:.0f}s — "
            f"waiting {CFG.takeoff_duration_s:.1f}s for PX4 takeoff to finish"
        )
        await asyncio.sleep(CFG.takeoff_duration_s)
        return True


# ---------------------------------------------------------------------------
# Offboard sweep helpers
# ---------------------------------------------------------------------------

# Offboard setpoint keepalive rate. 4 drones × 5 Hz was enough to overload
# mavsdk_server's callback queue during long runs (visible in the
# "User callback queue too slow" warning). 2 Hz (500 ms period) still keeps
# PX4 offboard alive since PX4's offboard timeout is ~500 ms of silence
# before it exits offboard mode — well above our retry budget. Override via
# MISSION_OFFBOARD_KEEPALIVE_HZ for tuning.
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
        log.warning(f"{name}={v} out of range [{lo}, {hi}] — clamping")
        v = max(lo, min(hi, v))
    return v


OFFBOARD_KEEPALIVE_HZ = _env_float(
    "MISSION_OFFBOARD_KEEPALIVE_HZ", 2.0, 0.5, 10.0,
)  # setpoint resend rate to keep offboard mode alive


async def _keepalive_loop(
    drone: System,
    target_ref: List[PositionNedYaw],
    stop_event: asyncio.Event,
) -> None:
    """Continuously resend the current position setpoint so offboard stays active."""
    period = 1.0 / OFFBOARD_KEEPALIVE_HZ
    while not stop_event.is_set():
        try:
            await drone.offboard.set_position_ned(target_ref[0])
        except Exception:
            pass
        await asyncio.sleep(period)


_WAYPOINT_TIMEOUT_S = 90.0  # per-waypoint arrival watchdog


async def _fly_to(
    drone: System,
    name: str,
    north: float,
    east: float,
    down: float,
    target_ref: List[PositionNedYaw],
    profile: Optional[DroneProfile] = None,
    survivor_tracker: Optional[SurvivorTracker] = None,
) -> None:
    """
    Send a new position setpoint and block until the drone arrives within
    CFG.arrival_radius_m. A _WAYPOINT_TIMEOUT_S watchdog prevents the mission
    from hanging if the telemetry stream stalls during a heartbeat gap.

    If `survivor_tracker` and `profile` are provided, each telemetry sample
    during the arrival wait also drives a horizontal-only lawnmower survivor
    detection pass (non-building survivors only).
    """
    sp = PositionNedYaw(north, east, down, 0.0)
    target_ref[0] = sp
    await drone.offboard.set_position_ned(sp)

    arrival_r = CFG.arrival_radius_m

    async def _wait_arrival() -> None:
        async for pv in drone.telemetry.position_velocity_ned():
            if survivor_tracker is not None and profile is not None:
                wx = profile.hub_x + pv.position.east_m
                wy = profile.hub_y + pv.position.north_m
                try:
                    found = survivor_tracker.check_lawnmower(wx, wy)
                except Exception as exc:
                    log.warning(f"{name}: survivor check error (ignored): {exc!r}")
                    found = []
                for sid in found:
                    log.info(
                        f"{name}: SURVIVOR_FOUND id={sid} phase=lawnmower "
                        f"at world=({wx:.1f}, {wy:.1f})"
                    )
            dn = pv.position.north_m - north
            de = pv.position.east_m - east
            dd = pv.position.down_m - down
            if math.sqrt(dn * dn + de * de + dd * dd) <= arrival_r:
                return

    try:
        await asyncio.wait_for(_wait_arrival(), timeout=_WAYPOINT_TIMEOUT_S)
    except asyncio.TimeoutError:
        log.warning(
            f"{name}: waypoint arrival telemetry stalled after "
            f"{_WAYPOINT_TIMEOUT_S:.0f}s — proceeding to next waypoint"
        )


# ---------------------------------------------------------------------------
# Sector sweep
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


async def sweep_sector(
    drone: System,
    profile: DroneProfile,
    waypoints: List[Tuple[float, float]],
    speed_mps: float,
    start_idx: int = 0,
    resume_pos_ned: Optional[Tuple[float, float]] = None,
    recharge_cfg: Optional[RechargeConfig] = None,
    battery_monitor: Optional[BatteryMonitor] = None,
    survivor_tracker: Optional[SurvivorTracker] = None,
) -> None:
    """
    Fly the lawnmower sweep in offboard mode.

    If `recharge_cfg` + `battery_monitor` are provided and the drone is
    eligible, the battery is checked between waypoints; a drop at or below
    the threshold raises RechargeRequested with the current waypoint index
    and NED position so the caller can RTL, charge, and resume.

    When resuming (start_idx > 0 or resume_pos_ned set), the sweep first
    flies to the saved NED position at cruise altitude, then continues from
    waypoint `start_idx`.
    """
    name = profile.name
    alt_down = -profile.altitude_m  # NED: negative down = positive altitude

    # Apply horizontal envelope params (best-effort — older firmware may
    # reject any of these, which we treat as a warning, not a failure).
    if CFG.xy_vel_max is not None:
        await _set_param_best_effort(drone, name, "MPC_XY_VEL_MAX", CFG.xy_vel_max)
    if CFG.xy_acc_hor is not None:
        await _set_param_best_effort(drone, name, "MPC_ACC_HOR", CFG.xy_acc_hor)

    cruise_mps = CFG.xy_cruise if CFG.xy_cruise is not None else speed_mps
    await drone.action.set_maximum_speed(cruise_mps)

    # Capture current position for the initial hold-in-place setpoint.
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

    def _battery_check(current_idx: int, cur_n: float, cur_e: float) -> None:
        if not recharge_active:
            return
        pct = battery_monitor.get(name)
        if pct is None:
            return
        if pct <= recharge_cfg.threshold:
            log.info(
                f"{name}: RECHARGE_TRIGGER battery={pct:.1f}% "
                f"threshold={recharge_cfg.threshold:.1f}% "
                f"wp_idx={current_idx} NED=({cur_n:.1f}, {cur_e:.1f})"
            )
            raise RechargeRequested(
                battery=pct,
                waypoint_idx=current_idx,
                ned_n=cur_n,
                ned_e=cur_e,
            )

    try:
        total = len(waypoints)
        if start_idx == 0:
            log.info(f"{name}: sweep start — {total} waypoints")
        else:
            log.info(
                f"{name}: sweep RESUME from wp_idx={start_idx}/{total} "
                f"(after recharge)"
            )

        # If resuming, first fly back to the saved NED position.
        if resume_pos_ned is not None:
            rn, re = resume_pos_ned
            log.info(
                f"{name}: resume fly-to saved NED=({rn:.1f}, {re:.1f}) "
                f"at {profile.altitude_m:.1f} m"
            )
            await _fly_to(
                drone, name, rn, re, alt_down, target_ref,
                profile=profile, survivor_tracker=survivor_tracker,
            )

        for idx in range(start_idx, total):
            # Battery check before each waypoint. We use the most recent
            # NED we know about (the setpoint we're holding) so the resume
            # flight targets a close, already-safe location.
            cur_sp = target_ref[0]
            _battery_check(idx, cur_sp.north_m, cur_sp.east_m)

            wx, wy = waypoints[idx]
            # Convert world-frame target to NED (origin = hub = PX4 home)
            target_north = wy - profile.hub_y
            target_east = wx - profile.hub_x

            log.info(
                f"{name}: wp {idx + 1}/{total} "
                f"world({wx:.1f}, {wy:.1f}) "
                f"NED({target_north:.1f}N, {target_east:.1f}E)"
            )
            await _fly_to(
                drone, name,
                target_north, target_east, alt_down,
                target_ref,
                profile=profile,
                survivor_tracker=survivor_tracker,
            )

        log.info(f"{name}: sector sweep complete")
    finally:
        stop_event.set()
        await keepalive

    await drone.offboard.stop()


# ---------------------------------------------------------------------------
# Return to hub and land
# ---------------------------------------------------------------------------


async def return_to_hub_and_land(
    drone: System, profile: DroneProfile, speed_mps: float
) -> None:
    """
    Navigate to the charging hub and land using PX4's native RTL action.

    Rationale: the previous offboard-based RTL depended on
    telemetry.position_velocity_ned() to detect hub arrival, and on
    telemetry.in_air() to detect touchdown. On WSL+PX4 SITL those streams
    routinely stall mid-flight — _fly_to would time out 90s later and the
    caller would issue land() while the drone was still cruising, causing
    it to touch down well past the hub (or not return at all if offboard
    never engaged cleanly).

    PX4's RTL is authoritative: one action.return_to_launch() call tells
    PX4 to fly home (= arm position = charging hub), descend, and land.
    No client-side streaming telemetry is required in the control loop,
    so telemetry stalls can no longer redirect the mission.
    """
    name = profile.name

    # Stop any offboard mode left over from the sweep so PX4 can accept an
    # RTL command. offboard.stop() transitions the vehicle to HOLD.
    try:
        await drone.offboard.stop()
    except OffboardError:
        pass
    except Exception as exc:
        log.warning(f"{name}: offboard.stop before RTL ignored: {exc!r}")

    # Configure RTL to cruise at the drone's sweep altitude instead of
    # PX4's default RTL_RETURN_ALT. This keeps the user-requested behaviour:
    # "remain at altitude, fly back, then descend at the hub".
    try:
        await drone.action.set_return_to_launch_altitude(profile.altitude_m)
    except Exception as exc:
        log.warning(
            f"{name}: could not set RTL return altitude: {exc!r} — "
            f"using PX4 default RTL_RETURN_ALT"
        )

    # Descent & touchdown pacing — best-effort param writes.
    if CFG.rtl_descend_speed is not None:
        await _set_param_best_effort(drone, name, "MPC_Z_VEL_MAX_DN", CFG.rtl_descend_speed)
    if CFG.land_speed is not None:
        await _set_param_best_effort(drone, name, "MPC_LAND_SPEED", CFG.land_speed)

    cruise_mps = CFG.xy_cruise if CFG.xy_cruise is not None else speed_mps
    try:
        await drone.action.set_maximum_speed(cruise_mps)
    except Exception as exc:
        log.warning(f"{name}: set_maximum_speed before RTL ignored: {exc!r}")

    log.info(
        f"{name}: commanding RTL → hub world({profile.hub_x}, {profile.hub_y}) "
        f"at cruise {profile.altitude_m:.1f} m"
    )
    await drone.action.return_to_launch()

    # Wait for touchdown. PX4 will land on its own; we just need to know
    # when it's done so the script can exit cleanly. telemetry.in_air()
    # can stall for tens of seconds on WSL, so we restart the stream on
    # every stall and give up only after a generous wall-clock budget.
    total_budget_s = 180.0   # hub distance + descent worst case
    per_read_budget_s = 10.0  # restart stream if no sample within this window
    deadline = asyncio.get_event_loop().time() + total_budget_s

    async def _one_in_air_sample() -> bool:
        async for in_air in drone.telemetry.in_air():
            return bool(in_air)
        return True  # stream closed without yielding — assume still airborne

    landed = False
    while asyncio.get_event_loop().time() < deadline:
        try:
            in_air = await asyncio.wait_for(
                _one_in_air_sample(), timeout=per_read_budget_s
            )
        except asyncio.TimeoutError:
            continue  # stream stalled this cycle — restart it and try again
        except Exception as exc:
            log.warning(f"{name}: in_air read error: {exc!r} — retrying")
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
            f"RTL command was accepted by PX4, exiting anyway"
        )


# ---------------------------------------------------------------------------
# Per-drone mission task
# ---------------------------------------------------------------------------


class MissionAborted(RuntimeError):
    """Raised when the mission is aborted because another drone failed
    pre-ready. This drone did nothing wrong; it landed safely and exits."""


class ReadyGate:
    """Coordinates the pre-ready barrier and propagates abort across drones.

    Each drone must call either `mark_ready(name)` once all its pre-flight
    steps succeed, or `mark_failed(name, stage, reason)` at the first
    unrecoverable error. The gate then resolves for every drone waiting
    on `wait_proceed()`:

        - PROCEED: every drone has marked itself ready.
        - ABORT:   at least one drone has marked itself failed.

    Abort is sticky: once any drone fails, the gate will never return
    PROCEED even if other drones later mark themselves ready. This is
    what the user wants ("either all selected drones proceed, or mission
    aborts safely").
    """

    def __init__(self, total_drones: int) -> None:
        self._total = total_drones
        self._ready_count = 0
        self._failures: Dict[str, Tuple[str, str]] = {}
        self._proceed_event = asyncio.Event()
        self._aborted = False
        self._lock = asyncio.Lock()

    async def mark_ready(self, name: str) -> None:
        async with self._lock:
            if self._aborted:
                return
            self._ready_count += 1
            log.info(
                f"ready-gate: {name} READY "
                f"({self._ready_count}/{self._total})"
            )
            if self._ready_count >= self._total:
                log.info(
                    f"ready-gate: all {self._total} drones ready — "
                    f"releasing sweep barrier"
                )
                self._proceed_event.set()

    async def mark_failed(self, name: str, stage: str, reason: str) -> None:
        async with self._lock:
            self._failures[name] = (stage, reason)
            if self._aborted:
                return
            self._aborted = True
            log.error(
                f"ready-gate: {name} FAILED during {stage} — {reason}. "
                f"Aborting mission for all drones."
            )
            self._proceed_event.set()

    async def wait_proceed(self) -> bool:
        """Block until the gate resolves. Returns True to proceed, False to abort."""
        await self._proceed_event.wait()
        return not self._aborted

    @property
    def aborted(self) -> bool:
        return self._aborted

    @property
    def failures(self) -> Dict[str, Tuple[str, str]]:
        return dict(self._failures)

    def abort_summary(self) -> str:
        if not self._failures:
            return "<no failures recorded>"
        return "; ".join(
            f"{n}[{stage}]: {reason}"
            for n, (stage, reason) in sorted(self._failures.items())
        )


def _is_grpc_transient(exc: BaseException) -> bool:
    s = str(exc)
    return (
        "Socket closed" in s
        or "UNAVAILABLE" in s
        or "StatusCode.UNAVAILABLE" in s
        or "Connection reset by peer" in s
    )


async def _run_one_drone(
    name: str,
    drone_id: int,
    profile: DroneProfile,
    waypoints: List[Tuple[float, float]],
    speed_mps: float,
    allow_standalone: bool,
    stagger_delay: float,
    ready_gate: ReadyGate,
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
            phase="lawnmower",
        )
    drone: Optional[System] = None
    stage = "connect"
    try:
        drone = await connect_drone(name, drone_id, allow_standalone)

        # Wait for the first MAVLink heartbeat. We do NOT wait for a long
        # stable window — MAVSDK's 3s watchdog will flip the connection
        # state back and forth because PX4 SITL on WSL delivers heartbeats
        # in bursts, but gRPC commands still succeed against the underlying
        # mavsdk_server process (which is kept alive by start_dashboard.sh's
        # restart loop).
        stage = "wait_connected"
        await wait_connected(drone, name)

        # Staggered takeoff — tiny offset between drones for downwash safety
        await asyncio.sleep(stagger_delay)

        # Retry arm+takeoff on transient gRPC socket errors. If
        # mavsdk_server restarts mid-call (e.g. during a PX4 heartbeat
        # gap), the client-side gRPC stub returns UNAVAILABLE — we
        # reconnect and try again.
        stage = "arm_takeoff"
        _ARM_RETRIES = 4
        takeoff_stalled = False
        for attempt in range(1, _ARM_RETRIES + 1):
            try:
                takeoff_stalled = await arm_and_takeoff(drone, profile)
                break
            except Exception as exc:
                if _is_grpc_transient(exc) and attempt < _ARM_RETRIES:
                    log.warning(
                        f"{name}: transient gRPC error during arm "
                        f"(attempt {attempt}/{_ARM_RETRIES}): {exc!r} — "
                        f"reconnecting"
                    )
                    await asyncio.sleep(2.0)
                    drone = await connect_drone(
                        name, drone_id, allow_standalone
                    )
                    await wait_connected(drone, name)
                else:
                    raise

        # If the altitude wait stalled, the gRPC channel may be poisoned
        # by the cancelled telemetry generator. Drop the old System and
        # open a fresh gRPC channel to the same mavsdk_server before
        # issuing sweep RPCs.
        if takeoff_stalled:
            stage = "post_takeoff_reconnect"
            log.info(
                f"{name}: reconnecting to mavsdk_server for fresh gRPC channel"
            )
            drone = await connect_drone(name, drone_id, allow_standalone)
            await wait_connected(drone, name)
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        log.error(
            f"{name}: PRE-READY FAILURE at stage='{stage}' — {reason}"
        )
        await ready_gate.mark_failed(name, stage, reason)
        # Best-effort disarm/land if we got airborne before failing.
        if drone is not None:
            try:
                await drone.action.land()
            except Exception:
                pass
        raise

    # ---- Pre-ready barrier with abort propagation ----
    await ready_gate.mark_ready(name)
    cleared = await ready_gate.wait_proceed()
    if not cleared:
        log.warning(
            f"{name}: mission aborted by pre-ready failure elsewhere "
            f"({ready_gate.abort_summary()}) — landing safely"
        )
        assert drone is not None
        try:
            await return_to_hub_and_land(drone, profile, speed_mps)
        except Exception as exc:
            log.warning(
                f"{name}: safe RTL during abort failed: {exc!r} — "
                f"attempting bare land()"
            )
            try:
                await drone.action.land()
            except Exception:
                pass
        raise MissionAborted(
            f"{name}: aborted — {ready_gate.abort_summary()}"
        )
    log.info(f"{name}: sweep barrier released — beginning sector sweep")

    _SWEEP_ENTRY_RETRIES = 3
    resume_idx = 0
    resume_pos: Optional[Tuple[float, float]] = None
    recharge_cycle = 0
    while True:
        sweep_done = False
        for attempt in range(1, _SWEEP_ENTRY_RETRIES + 1):
            try:
                await sweep_sector(
                    drone, profile, waypoints, speed_mps,
                    start_idx=resume_idx,
                    resume_pos_ned=resume_pos,
                    recharge_cfg=recharge_cfg,
                    battery_monitor=battery_monitor,
                    survivor_tracker=survivor_tracker,
                )
                sweep_done = True
                break
            except RechargeRequested as rr:
                # Save state, do RTL+charge, re-arm, and retry the while loop
                recharge_cycle += 1
                log.info(
                    f"{name}: RECHARGE_SAVE cycle={recharge_cycle} "
                    f"wp_idx={rr.waypoint_idx} "
                    f"saved_NED=({rr.ned_n:.1f}, {rr.ned_e:.1f}) "
                    f"battery={rr.battery:.1f}%"
                )
                resume_idx = rr.waypoint_idx
                resume_pos = (rr.ned_n, rr.ned_e)
                log.info(f"{name}: RECHARGE_RTL start (cycle {recharge_cycle})")
                try:
                    await return_to_hub_and_land(drone, profile, speed_mps)
                except Exception as exc:
                    log.warning(
                        f"{name}: RTL during recharge failed ({exc!r}) — "
                        f"attempting bare land()"
                    )
                    try:
                        await drone.action.land()
                    except Exception:
                        pass
                # Wait for dashboard battery to reach full threshold
                assert battery_monitor is not None
                await battery_monitor.wait_full(
                    name, recharge_cfg.full_threshold if recharge_cfg else None
                )
                # Reconnect and re-arm for a fresh gRPC channel
                log.info(f"{name}: RECHARGE_RESUME re-arming for new cycle")
                drone = await connect_drone(name, drone_id, allow_standalone)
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
                        grpc_transient = (
                            "Socket closed" in str(re_exc)
                            or "UNAVAILABLE" in str(re_exc)
                            or "StatusCode.UNAVAILABLE" in str(re_exc)
                        )
                        if grpc_transient and re_attempt < _ARM_RETRIES:
                            log.warning(
                                f"{name}: transient gRPC during recharge "
                                f"re-arm ({re_attempt}/{_ARM_RETRIES}): {re_exc!r}"
                            )
                            await asyncio.sleep(2.0)
                            drone = await connect_drone(
                                name, drone_id, allow_standalone
                            )
                            await wait_connected(drone, name)
                        else:
                            raise
                # Fall through to retry the sweep from resume_idx/resume_pos
                break
            except Exception as exc:
                grpc_transient = (
                    "Socket closed" in str(exc)
                    or "UNAVAILABLE" in str(exc)
                    or "StatusCode.UNAVAILABLE" in str(exc)
                    or "Connection reset by peer" in str(exc)
                )
                if grpc_transient and attempt < _SWEEP_ENTRY_RETRIES:
                    log.warning(
                        f"{name}: transient gRPC error entering sweep "
                        f"(attempt {attempt}/{_SWEEP_ENTRY_RETRIES}): {exc!r} — reconnecting"
                    )
                    await asyncio.sleep(2.0)
                    drone = await connect_drone(name, drone_id, allow_standalone)
                    await wait_connected(drone, name)
                else:
                    raise
        if sweep_done:
            break

    _RTL_RETRIES = 3
    for attempt in range(1, _RTL_RETRIES + 1):
        try:
            await return_to_hub_and_land(drone, profile, speed_mps)
            break
        except Exception as exc:
            grpc_transient = (
                "Socket closed" in str(exc)
                or "UNAVAILABLE" in str(exc)
                or "StatusCode.UNAVAILABLE" in str(exc)
                or "Connection reset by peer" in str(exc)
            )
            if grpc_transient and attempt < _RTL_RETRIES:
                log.warning(
                    f"{name}: transient gRPC error during RTL "
                    f"(attempt {attempt}/{_RTL_RETRIES}): {exc!r} — reconnecting"
                )
                await asyncio.sleep(2.0)
                drone = await connect_drone(name, drone_id, allow_standalone)
                await wait_connected(drone, name)
            else:
                raise


# ---------------------------------------------------------------------------
# Top-level orchestrator
# ---------------------------------------------------------------------------


def _report_server_status(drone_names: List[str]) -> None:
    """
    Probe all dashboard gRPC ports and log a one-shot status table before the
    per-drone retry loops start. Makes it immediately obvious if a specific
    mavsdk_server crashed (e.g. due to a PX4 heartbeat timeout) so you can
    restart start_dashboard.sh without waiting through 15 retries per drone.
    """
    rows = []
    any_down = False
    for name in drone_names:
        did = DRONE_NAME_TO_ID[name]
        port = dashboard_port(did)
        up = _port_open(port)
        if not up:
            any_down = True
        rows.append((name, port, "UP  ✓" if up else "DOWN ✗"))

    log.info("── dashboard mavsdk_server status ──────────────────────")
    for name, port, status in rows:
        log.info(f"  {name:<12} :{port}  {status}")
    if any_down:
        log.warning(
            "One or more mavsdk_server instances are DOWN. "
            "Likely cause: PX4 heartbeat timeout crashed the server process. "
            "Fix: restart start_dashboard.sh (the restart loop will rebind the port). "
            "Or: pass --allow-standalone-fallback to use a fresh standalone server."
        )
    log.info("────────────────────────────────────────────────────────")


def _assert_no_server_contention(allow_standalone: bool) -> None:
    """Refuse to run if dashboard AND standalone mavsdk_server ports are
    both bound at mission start.

    Two mavsdk_server processes sharing the same PX4 MAVLink UDP endpoint
    deterministically cause "Socket closed" / UNAVAILABLE during arm —
    exactly the drone_sw symptom from the recent mission logs. Fail fast
    with a precise diagnosis rather than let the per-drone retry loops
    mask it as a transient.
    """
    dash_up = _any_dashboard_port_open()
    stand_up = _any_standalone_port_open()
    if dash_up and stand_up:
        raise RuntimeError(
            "MAVSDK server contention detected at startup: both dashboard "
            "ports (50051-50054) AND standalone fallback ports (50061-50064) "
            "are bound. Two mavsdk_server instances sharing the same PX4 "
            "UDP endpoint will cause repeated 'Socket closed' / UNAVAILABLE "
            "errors during arm (typical drone_sw failure mode). "
            "Kill the stale standalone processes "
            "(`pkill -f mavsdk_server`) or shut down the dashboard before "
            "retrying."
        )
    if stand_up and not allow_standalone:
        log.warning(
            "Stale standalone mavsdk_server detected on 50061-50064 but "
            "--allow-standalone-fallback not set. The dashboard path is "
            "authoritative; if control-channel errors appear, kill the "
            "stale standalone server with `pkill -f mavsdk_server`."
        )


async def run(
    drone_names: List[str],
    step_m: float,
    speed_mps: float,
    allow_standalone: bool,
    recharge_cfg: Optional[RechargeConfig] = None,
) -> None:
    # Refuse to start if two mavsdk_server instances are competing over the
    # same PX4 UDP endpoints — that would deterministically reproduce the
    # drone_sw arm-loop failure from recent logs.
    _assert_no_server_contention(allow_standalone)

    # Upfront port scan — shows which mavsdk_server instances are alive
    # before the per-drone connection retry loops begin.
    _report_server_status(drone_names)

    log.info(f"motion config: {CFG.summary()}")
    log.info(f"mission speed (--speed): {speed_mps:.2f} m/s   step: {step_m:.2f} m")
    log.info(
        f"offboard keepalive: {OFFBOARD_KEEPALIVE_HZ:.2f} Hz "
        f"(env MISSION_OFFBOARD_KEEPALIVE_HZ)"
    )

    # Generate and validate all waypoints before any drone arms.
    # A boundary violation here aborts the mission cleanly with no drones armed.
    all_waypoints: Dict[str, List[Tuple[float, float]]] = {}
    for name in drone_names:
        profile = DRONE_PROFILES[name]
        wps = generate_lawnmower_waypoints(profile, step_m)
        log.info(f"{name}: {len(wps)} waypoints generated — boundary check PASS")
        all_waypoints[name] = wps

    # Start the dashboard battery monitor if auto-recharge is enabled.
    # This must succeed BEFORE any drone arms so a missing dashboard causes
    # a clean preflight-style failure, not a mid-flight surprise.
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

    # Shared survivor discovery state (atomic file under logs/).
    # initialize_mission_state preserves state across a parent→child phase
    # continuation (via GODEYE_SURVIVOR_MISSION_ID env var), and resets the
    # file on a fresh mission. Failures here are non-fatal — we fall back to
    # no survivor tracking rather than abort the flight mission.
    survivor_state: Optional[SurvivorState] = None
    survivor_catalog: Optional[SurvivorCatalog] = None
    try:
        survivor_state, survivor_catalog, mission_id = initialize_mission_state(
            drone_names,
        )
        log.info(
            f"survivor-state: mission_id={mission_id} "
            f"total={len(survivor_catalog.all_ids())} "
            f"non_building={len(survivor_catalog.non_building_ids())}"
        )
    except Exception as exc:
        log.warning(
            f"survivor-state: init failed ({exc!r}) — lawnmower will run "
            f"without survivor discovery"
        )

    # Shared ready-gate. A pre-ready failure on any drone aborts the whole
    # mission; other drones land safely instead of hanging at the barrier.
    ready_gate = ReadyGate(total_drones=len(drone_names))

    coros = []
    for i, name in enumerate(drone_names):
        coros.append(
            _run_one_drone(
                name=name,
                drone_id=DRONE_NAME_TO_ID[name],
                profile=DRONE_PROFILES[name],
                waypoints=all_waypoints[name],
                speed_mps=speed_mps,
                allow_standalone=allow_standalone,
                stagger_delay=i * CFG.launch_stagger_s,
                ready_gate=ready_gate,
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

    # Classify failures:
    #   pre_ready:  drone failed before barrier (root cause — must be surfaced)
    #   aborted:    drone landed safely after a peer failed pre-ready
    #   mid_flight: any other exception (sweep/RTL errors, etc.)
    pre_ready_failures = ready_gate.failures
    aborted: List[str] = []
    mid_flight_failures: List[Tuple[str, Exception]] = []
    successes: List[str] = []
    for name, exc in zip(drone_names, results):
        if isinstance(exc, Exception):
            if name in pre_ready_failures:
                continue  # already catalogued
            if isinstance(exc, MissionAborted):
                aborted.append(name)
            else:
                mid_flight_failures.append((name, exc))
        else:
            successes.append(name)

    log.info("── mission summary ─────────────────────────────────────")
    for name in drone_names:
        if name in pre_ready_failures:
            stage, reason = pre_ready_failures[name]
            log.error(
                f"  {name:<12} PRE-READY FAIL  stage={stage}  {reason}"
            )
        elif name in aborted:
            log.warning(f"  {name:<12} ABORTED (peer failed pre-ready, landed safely)")
        elif any(name == n for n, _ in mid_flight_failures):
            exc = next(e for n, e in mid_flight_failures if n == name)
            log.error(f"  {name:<12} MID-FLIGHT FAIL — {type(exc).__name__}: {exc}")
        else:
            log.info(f"  {name:<12} OK (sector sweep complete, landed)")
    log.info("────────────────────────────────────────────────────────")

    if pre_ready_failures:
        raise RuntimeError(
            f"Mission aborted: pre-ready failure for "
            f"{ready_gate.abort_summary()}. "
            f"Other drones landed safely; no partial silent continuation."
        )
    if mid_flight_failures:
        raise RuntimeError(
            "Mission failed mid-flight for: "
            + ", ".join(n for n, _ in mid_flight_failures)
        )

    log.info("All drones completed sector sweep and landed at charging hubs.")


# ---------------------------------------------------------------------------
# Preflight validation (dry-run, no MAVSDK connections)
# ---------------------------------------------------------------------------


def preflight_validate(drone_names: List[str], step_m: float) -> bool:
    """
    Validate all waypoints and cross-check acceptance criteria.
    Returns True if all checks pass.
    """
    print("\n=== PREFLIGHT VALIDATION ===")
    all_pass = True

    # 1. Boundary compliance
    print("\n[1] Boundary compliance:")
    for name in drone_names:
        profile = DRONE_PROFILES[name]
        try:
            wps = generate_lawnmower_waypoints(profile, step_m)
            for x, y in wps:
                profile.validate(x, y)
            print(f"    {name}: PASS  ({len(wps)} waypoints, all in bounds)")
        except (ValueError, AssertionError) as exc:
            print(f"    {name}: FAIL  — {exc}")
            all_pass = False

    # 2. Per-drone altitude assignment
    print("\n[2] Per-drone altitude assignment:")
    expected_altitudes = {
        "drone_ne": 30.0, "drone_nw": 33.0,
        "drone_sw": 36.0, "drone_se": 39.0,
    }
    for name in drone_names:
        p = DRONE_PROFILES[name]
        exp = expected_altitudes[name]
        ok = abs(p.altitude_m - exp) < 1e-6
        status = "PASS" if ok else "FAIL"
        print(f"    {name}: altitude={p.altitude_m:.1f} m  expected={exp:.1f} m  [{status}]")
        if not ok:
            all_pass = False

    # 3. Simultaneous start logic (abort-aware ready gate present)
    print("\n[3] Simultaneous start logic:")
    params = inspect.signature(_run_one_drone).parameters
    gate_in_signature = "ready_gate" in params
    src = inspect.getsource(_run_one_drone)
    gate_awaited = "ready_gate.wait_proceed" in src and "ready_gate.mark_ready" in src
    ok = gate_in_signature and gate_awaited
    print(
        f"    abort-aware ReadyGate wired into _run_one_drone: "
        f"{'PASS' if ok else 'FAIL'}"
    )
    if not ok:
        all_pass = False

    # 4. Return-to-hub and land logic
    print("\n[4] Return-to-hub and land logic:")
    has_rtl_fn = "return_to_hub_and_land" in dir(sys.modules[__name__])
    rtl_src = inspect.getsource(return_to_hub_and_land)
    # PX4's native RTL action lands at home (= hub) on its own, so we accept
    # either an explicit action.land() call or an action.return_to_launch().
    has_land_call = (
        "drone.action.land()" in rtl_src
        or "drone.action.return_to_launch()" in rtl_src
    )
    rtl_called = "return_to_hub_and_land" in inspect.getsource(_run_one_drone)
    print(f"    return_to_hub_and_land() defined:          {'PASS' if has_rtl_fn else 'FAIL'}")
    print(f"    PX4 land/RTL action invoked inside it:     {'PASS' if has_land_call else 'FAIL'}")
    print(f"    called from _run_one_drone after sweep:    {'PASS' if rtl_called else 'FAIL'}")
    if not (has_rtl_fn and has_land_call and rtl_called):
        all_pass = False

    # 5. Dashboard-only battery semantics
    print("\n[5] Dashboard-only battery semantics:")
    sweep_src = inspect.getsource(sweep_sector)
    rtl_src2 = inspect.getsource(return_to_hub_and_land)
    one_src = inspect.getsource(_run_one_drone)
    run_src = inspect.getsource(run)
    mission_code = sweep_src + rtl_src2 + one_src + run_src
    # Look for any battery-reading access — the mission must never consult it
    battery_refs = [
        kw for kw in ("battery_pct", "remaining_percent", "telemetry.battery")
        if kw in mission_code
    ]
    ok = len(battery_refs) == 0
    print(
        f"    Mission code free of battery reads: {'PASS' if ok else 'FAIL'}"
        + (f"  (found: {battery_refs})" if not ok else "")
    )
    if not ok:
        all_pass = False

    print(f"\n=== RESULT: {'ALL PASS ✓' if all_pass else 'FAILURES — see above'} ===\n")
    return all_pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=(
            "Concurrent 4-drone lawnmower sector search. "
            "Each drone uses a per-drone altitude (ne=30m, nw=33m, sw=36m, se=39m). "
            "Battery display is dashboard-visualization only and does not affect "
            "mission decisions or Gazebo physics."
        )
    )
    p.add_argument(
        "--step", type=float, default=10.0,
        help="Y-axis stepover between sweep passes in metres (default: 10)",
    )
    p.add_argument(
        "--speed", type=float, default=20.0,
        help="Mission flight speed in m/s (default: 20)",
    )
    p.add_argument(
        "--drones", nargs="+",
        choices=list(DRONE_NAME_TO_ID.keys()),
        default=list(DRONE_NAME_TO_ID.keys()),
        help="Drone name subset to run (default: all four)",
    )
    p.add_argument(
        "--allow-standalone-fallback", action="store_true",
        help=(
            "Allow standalone MAVSDK servers (50061-50064) when dashboard "
            "servers (50051-50054) are absent. Only use for non-dashboard runs."
        ),
    )
    p.add_argument(
        "--preflight-only", action="store_true",
        help="Run boundary validation and print acceptance summary, then exit.",
    )

    # ── Motion profile / performance tuning ────────────────────────────────
    p.add_argument(
        "--motion-profile", choices=list(MOTION_PROFILES.keys()), default="safe",
        help=(
            "Mission pacing preset. `safe` matches the original fixed timings; "
            "`balanced` shortens the mission with conservative margins; "
            "`fast` is aggressive but still bounded. Any individual field can "
            "be overridden with the flags below."
        ),
    )
    # Per-field overrides — all default to None so the profile value is used.
    p.add_argument("--takeoff-duration-s", type=float, default=None,
                   help="Target seconds to climb to full altitude (override).")
    p.add_argument("--takeoff-min-speed", type=float, default=None,
                   help="MPC_TKO_SPEED floor in m/s (override).")
    p.add_argument("--takeoff-max-speed", type=float, default=None,
                   help="MPC_TKO_SPEED ceiling in m/s (override).")
    p.add_argument("--altitude-ready-fraction", type=float, default=None,
                   help="Fraction of target altitude required to leave takeoff (override).")
    p.add_argument("--launch-stagger-s", type=float, default=None,
                   help="Per-drone arm offset in seconds for downwash spacing (override).")
    p.add_argument("--arrival-radius-m", type=float, default=None,
                   help="Waypoint arrival tolerance in metres (override).")
    p.add_argument("--rtl-descend-speed", type=float, default=None,
                   help="MPC_Z_VEL_MAX_DN descent ceiling in m/s (override).")
    p.add_argument("--land-speed", type=float, default=None,
                   help="MPC_LAND_SPEED final touchdown speed in m/s (override).")
    p.add_argument("--xy-vel-max", type=float, default=None,
                   help="MPC_XY_VEL_MAX horizontal velocity ceiling in m/s (override).")
    p.add_argument("--xy-cruise", type=float, default=None,
                   help="MPC_XY_CRUISE cruise speed in m/s; overrides --speed if set.")
    p.add_argument("--xy-acc-hor", type=float, default=None,
                   help="MPC_ACC_HOR horizontal acceleration in m/s^2 (override).")

    # Auto-recharge flags (shared with designated_route.py)
    add_recharge_cli_args(p)

    return p.parse_args()


def _build_motion_profile(args: argparse.Namespace) -> MotionProfile:
    """
    Start from the chosen preset, then overlay any explicit CLI overrides.
    Any field whose argparse value is None is left at the preset value.
    """
    base = dc_replace(MOTION_PROFILES[args.motion_profile])
    for f in dc_fields(base):
        if f.name == "name":
            continue
        override = getattr(args, f.name, None)
        if override is not None:
            setattr(base, f.name, override)
    return base


_MISSION_UI_STATE_PATH = Path(
    os.environ.get(
        "MISSION_UI_STATE_PATH",
        str(Path(__file__).resolve().parent.parent / "logs" / "mission_ui_state.json"),
    )
)


def _reset_mission_ui_state() -> None:
    # Clear any stale disable_scan_overlay=true left by a killed
    # `designated_route --skip-lawnmower` run whose atexit never fired. A
    # real lawnmower sweep must show the scan-cover overlay, so we force the
    # flag off at startup. Atomic write mirrors designated_route.py.
    payload = {
        "disable_scan_overlay": False,
        "source": "lawnmower_search",
        "ts": time.time(),
    }
    try:
        _MISSION_UI_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=str(_MISSION_UI_STATE_PATH.parent),
            prefix=".mission_ui_state.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(payload, fh)
        os.replace(str(tmp_path), str(_MISSION_UI_STATE_PATH))
    except Exception as exc:  # noqa: BLE001 — best-effort signal
        log.warning(f"mission UI state reset failed: {exc!r}")


def main() -> None:
    global CFG
    args = parse_args()
    _reset_mission_ui_state()
    CFG = _build_motion_profile(args)
    recharge_cfg = build_recharge_config(args)
    ok = preflight_validate(args.drones, args.step)
    if args.preflight_only:
        sys.exit(0 if ok else 1)
    if not ok:
        log.error("Preflight validation failed — aborting mission.")
        sys.exit(1)
    asyncio.run(run(
        args.drones, args.step, args.speed,
        args.allow_standalone_fallback,
        recharge_cfg=recharge_cfg,
    ))


if __name__ == "__main__":
    main()
