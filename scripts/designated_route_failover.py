#!/usr/bin/env python3
"""
Designated-route mission with simulated thrust loss on drone_se and an
automatic sector-SE handoff to drone_ne, orchestrated by an AI Commander.

Drop-in replacement for `scripts/designated_route.py`: supports the same
CLI flags (`--skip-lawnmower`, `--speed`, `--drones`,
`--allow-standalone-fallback`, `--preflight-only`,
`--require-stable-mavsdk-s`, and every `--recharge-*` flag) and
environment variables (`MISSION_UI_STATE_PATH`,
`MISSION_OFFBOARD_KEEPALIVE_HZ`). Every low-level helper — MAVSDK
connect / arm / takeoff / offboard fly-to, z-aware survivor tracking,
RTL, the recharge battery monitor, the dashboard UI-state signal, the
preflight validator, even the argparse parser — is imported directly
from `designated_route` so the only behavioural delta is the mission
orchestration.

Failure scenario
----------------
drone_se flies
    charging_center_se
    -> collapsed_industrial_3
    -> bldg_office_1
    -> collapsed_fire_station_1_1
    -> collapsed_industrial_2
On arrival at the **collapsed_industrial_2** approach point drone_se
calls `drone.action.kill()`. Motors stop, the airframe falls to the
ground in Gazebo, and the dashboard sees the hard-disarm event. The
mission logs:

    drone_se is offline, CRITICAL: Potential Thrust Loss

An AI Commander coroutine then:
  1. identifies `drone_ne` as the drone pre-assigned to cover sector SE
     (its route carries the sector-SE tail as a normal extension);
  2. asks the Database Agent for drone_se's covered buildings and
     remaining path;
  3. announces `Transferring data from drone_se to drone_ne`,
     sleeps 5 s, then announces
     `Data transferring complete, assigning drone_ne to sector SE`.

drone_ne's route is pre-extended at startup so after its own final
inspect (collapsed_house_2, with descend/ascend) it continues directly
on to

    indian_house_4
    -> indian_house_2
    -> indian_house_1_1
    -> collapsed_industrial_2
    -> collapsed_industrial
    -> charging_center_ne

using the same approach / descend-to-3-m / ascend inspect maneuver as
its original route. drone_nw and drone_sw behave unchanged — drone_sw
flies its original route and returns to charging_center_sw immediately
after inspecting collapsed_police_station_2.

Dashboard signalling
--------------------
When drone_se's motors are killed the script writes a per-drone status
override into `logs/mission_ui_state.json`:

    {
      "disable_scan_overlay": true,
      "drone_status_overrides": {
        "drone_se": {"damaged": true, "image": "drone_fail.png",
                     "label": "DAMAGED"}
      },
      ...
    }

The dashboard backend forwards the whitelisted overrides on every fleet
frame and the right-panel renders `drone_fail.png` with a blinking
DAMAGED badge for that drone.
"""
import asyncio
import atexit
import json
import logging
import math
import os
import subprocess
import sys
import tempfile
import time
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from mavsdk import System
from mavsdk.offboard import OffboardError, PositionNedYaw

# The production script is imported whole so every shared helper and
# constant stays authoritative to one place. `dr.` is used for a handful
# of module-level functions we reach through (e.g. `_any_dashboard_port_open`).
import designated_route as dr
from designated_route import (
    CLUSTER_WP_HOUSE,
    CLUSTER_WP_INDIAN,
    DRONE_NAME_TO_ID,
    DRONE_PROFILES,
    HOUSE_CLUSTER_MEMBERS,
    INDIAN_HOUSE_CLUSTER_MEMBERS,
    INSPECT_ABOVE_HOME_M,
    INSPECT_DISCOVERY_PAUSE_S,
    MISSION_UI_STATE_PATH,
    ROUTES,
    DroneProfile,
    ResolvedWaypoint,
    _ARM_RETRIES,
    _LAUNCH_STAGGER_S,
    _ROUTE_RETRIES,
    _RTL_RETRIES,
    _assert_no_server_contention,
    _fly_to,
    _is_grpc_transient,
    _keepalive_loop,
    _read_current_ned,
    _reconnect_backoff_s,
    _report_server_status,
    _require_stable_dashboard_servers,
    _set_param_best_effort,
    _z_aware_fly_to,
    arm_and_takeoff,
    cluster_clearance,
    compute_cluster_center,
    connect_drone,
    load_building_coords,
    parse_args,
    preflight_validate,
    resolve_route,
    return_to_hub_and_land,
    wait_connected,
)

from recharge import (
    BatteryMonitor,
    RechargeConfig,
    RechargeRequested,
    build_recharge_config,
    recharge_args_for_subprocess,
)
from survivor_state import (
    SurvivorCatalog,
    SurvivorState,
    SurvivorTracker,
    initialize_mission_state,
    initialize_mission_state_skip_lawnmower,
)


log = logging.getLogger("designated_route_failover")


# ---------------------------------------------------------------------------
# Failover mission configuration
# ---------------------------------------------------------------------------

FAIL_DRONE = "drone_se"
FAIL_WAYPOINT = "collapsed_industrial_2"
HANDOFF_TARGET = "drone_ne"

# Sector-SE tail appended directly to drone_ne's normal route so drone_ne
# flies one continuous mission that covers drone_se's remaining buildings
# after its own `collapsed_house_2` inspect. Inserted BEFORE the final
# `charging_center_ne` so drone_ne still lands on its own pad.
DRONE_NE_HANDOFF_TAIL: List[str] = [
    "indian_house_4",
    "indian_house_2",
    "indian_house_1_1",
    "collapsed_industrial_2",
    "collapsed_industrial",
]

# AI Commander data-transfer dwell (spec: "wait 5 seconds").
TRANSFER_WAIT_S = 5.0


# ---------------------------------------------------------------------------
# Mission UI state writer (extends the designated_route version with a
# per-drone status override block consumed by the dashboard RightSidebar).
#
# The whole payload is mirrored in a module-level dict so partial writes
# (e.g. drone_se flagged DAMAGED while the --skip-lawnmower flag is still
# active) keep every previously-set field intact. Atomic tempfile +
# os.replace guarantees the dashboard backend never reads a torn JSON.
# ---------------------------------------------------------------------------

_MISSION_UI_STATE_LOCK = threading.Lock()
_MISSION_UI_STATE: Dict[str, object] = {
    "disable_scan_overlay": False,
    "drone_status_overrides": {},
    "source": "designated_route_failover",
}


def _flush_mission_ui_state_locked() -> None:
    payload = dict(_MISSION_UI_STATE)
    payload["ts"] = time.time()
    try:
        MISSION_UI_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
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


def set_disable_scan_overlay(flag: bool) -> None:
    with _MISSION_UI_STATE_LOCK:
        _MISSION_UI_STATE["disable_scan_overlay"] = bool(flag)
        _flush_mission_ui_state_locked()


def set_drone_status_override(
    drone_id: str, override: Optional[Dict[str, object]],
) -> None:
    with _MISSION_UI_STATE_LOCK:
        overrides = _MISSION_UI_STATE.setdefault("drone_status_overrides", {})
        assert isinstance(overrides, dict)
        if override is None:
            overrides.pop(drone_id, None)
        else:
            overrides[drone_id] = dict(override)
        _flush_mission_ui_state_locked()


def clear_failover_mission_ui_state() -> None:
    with _MISSION_UI_STATE_LOCK:
        _MISSION_UI_STATE["disable_scan_overlay"] = False
        _MISSION_UI_STATE["drone_status_overrides"] = {}
        _flush_mission_ui_state_locked()


def _clear_mission_ui_state_atexit_failover() -> None:
    try:
        clear_failover_mission_ui_state()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Control-flow signal raised by fly_route when drone_se arrives at
# FAIL_WAYPOINT. The enclosing per-drone runner catches it, calls
# drone.action.kill(), and kicks off the AI Commander handoff.
# ---------------------------------------------------------------------------


class ThrustLossInjected(Exception):
    def __init__(
        self,
        waypoint_idx: int,
        covered: List[str],
        remaining: List[str],
    ) -> None:
        super().__init__(f"thrust loss injected at wp_idx={waypoint_idx}")
        self.waypoint_idx = waypoint_idx
        self.covered = covered
        self.remaining = remaining


# ---------------------------------------------------------------------------
# Handoff coordinator and mocked "agent" layer.
#
# The Drone Agent and Database Agent are lightweight query objects that
# read the coordinator's fleet state. The AI Commander is a coroutine
# that ties them together and narrates the handoff to HANDOFF_TARGET
# (drone_ne), which has the sector-SE tail pre-loaded into its route.
# The dashboard / Gazebo integration lives in the drones themselves
# (real MAVSDK calls); these classes only carry the messaging layer.
# ---------------------------------------------------------------------------


@dataclass
class DroneRuntimeState:
    name: str
    alive: bool = True
    covered: List[str] = field(default_factory=list)


class DroneAgent:
    """Answers spatial queries about the live fleet."""

    def nearest_live_drone(
        self,
        target: str,
        fleet: Dict[str, DroneRuntimeState],
    ) -> Optional[str]:
        tp = DRONE_PROFILES[target]
        best: List[Tuple[float, int, str]] = []
        for name, st in fleet.items():
            if name == target or not st.alive:
                continue
            p = DRONE_PROFILES[name]
            d = math.hypot(p.hub_x - tp.hub_x, p.hub_y - tp.hub_y)
            # In a 4-corner fleet the two adjacent corners are exactly
            # equidistant, so prefer the one sharing the failed drone's
            # N/S strip (same sign of hub_y).
            same_side = 0 if (p.hub_y * tp.hub_y) >= 0 else 1
            best.append((d, same_side, name))
        if not best:
            return None
        best.sort()
        return best[0][2]


class DatabaseAgent:
    """Answers historical queries about a drone's progress."""

    def info_for(
        self,
        failed: str,
        covered: List[str],
        remaining: List[str],
    ) -> Dict[str, List[str]]:
        return {"covered": list(covered), "remaining": list(remaining)}


class HandoffCoordinator:
    """Tracks live/dead fleet state so the AI Commander can reason about it.

    drone_ne's sector-SE tail is inlined into its normal route at startup,
    so the coordinator no longer brokers a handoff packet — it just
    publishes the commander's narration and marks the failed drone dead.
    """

    def __init__(self) -> None:
        self.fleet: Dict[str, DroneRuntimeState] = {}

    def register(self, name: str) -> None:
        self.fleet[name] = DroneRuntimeState(name=name)

    def mark_offline(self, name: str) -> None:
        st = self.fleet.get(name)
        if st is not None:
            st.alive = False

    def note_covered(self, name: str, wp_name: str) -> None:
        st = self.fleet.get(name)
        if st is not None:
            st.covered.append(wp_name)


class AICommander:
    def __init__(
        self,
        drone_agent: DroneAgent,
        database_agent: DatabaseAgent,
        coordinator: HandoffCoordinator,
    ) -> None:
        self.drone_agent = drone_agent
        self.database_agent = database_agent
        self.coordinator = coordinator

    async def on_failure(
        self,
        failed: str,
        covered: List[str],
        remaining: List[str],
    ) -> None:
        log.info(f"AI Commander: loss of {failed} detected — initiating handoff")

        # The sector-SE tail is pre-wired onto HANDOFF_TARGET's route at
        # startup, so the commander delegates to that specific drone rather
        # than re-running a geographic nearest-neighbour query.
        nearest_info = self.drone_agent.nearest_live_drone(
            failed, self.coordinator.fleet,
        )
        log.info(f"Drone Agent -> AI Commander (spatial nearest): {nearest_info}")

        target_state = self.coordinator.fleet.get(HANDOFF_TARGET)
        if target_state is None or not target_state.alive:
            log.error(
                f"AI Commander: pre-assigned handoff target {HANDOFF_TARGET} "
                f"is not available — cannot complete handoff"
            )
            return
        nearest = HANDOFF_TARGET

        log.info(f"AI Commander -> Database Agent: info on {failed}?")
        info = self.database_agent.info_for(failed, covered, remaining)
        log.info(
            f"Database Agent -> AI Commander: "
            f"covered={info['covered']} remaining={info['remaining']}"
        )

        log.info(f"AI Commander: Transferring data from {failed} to {nearest}")
        await asyncio.sleep(TRANSFER_WAIT_S)
        log.info(
            f"AI Commander: Data transferring complete, "
            f"assigning {nearest} to sector SE"
        )
        log.info(
            f"AI Commander: {nearest} is already en route — its sector-SE "
            f"tail was pre-loaded into the mission plan at startup"
        )


# ---------------------------------------------------------------------------
# fly_route — behaviourally identical to designated_route.fly_route, with
# two extra hooks:
#   * `fail_at_waypoint_name` — after arriving at that waypoint's approach
#     point (but before the inspect descent), raise ThrustLossInjected
#     so the caller can kill() the drone. The keepalive + offboard are
#     torn down cleanly in the finally block.
#   * `on_covered(name)` — fired after each successful non-charging
#     waypoint inspect so the coordinator can track live drones' progress.
# Everything else (PX4 param profile, offboard keepalive, z-aware
# survivor tracking with the descend-lowest fallback, ascend-discovery
# disabled, SPECIAL_APPROACH_X75 override from resolve_route) is
# preserved bit-for-bit from the production script.
# ---------------------------------------------------------------------------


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
    fail_at_waypoint_name: Optional[str] = None,
    on_covered: Optional[Callable[[str], None]] = None,
) -> None:
    name = profile.name
    alt_down = -profile.altitude_m
    inspect_down = -INSPECT_ABOVE_HOME_M

    await _set_param_best_effort(drone, name, "MPC_XY_VEL_MAX", 12.0)
    await _set_param_best_effort(drone, name, "MPC_ACC_HOR", 3.0)
    await drone.action.set_maximum_speed(speed_mps)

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
                f"wp_idx={current_idx} "
                f"NED=({cur_sp.north_m:.1f}, {cur_sp.east_m:.1f})"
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

            await _fly_to(drone, name, target_n, target_e, alt_down, target_ref)

            # Failure injection AFTER arriving at the approach point but
            # BEFORE the inspect descent. Lets the dashboard show the
            # drone crossing the sector-SE fence before the motors cut.
            if (
                fail_at_waypoint_name is not None
                and wp.name == fail_at_waypoint_name
                and not wp.is_charging
            ):
                covered = [
                    waypoints[i].name
                    for i in range(idx)
                    if not waypoints[i].is_charging
                ]
                remaining = [
                    waypoints[i].name for i in range(idx + 1, total)
                ]
                raise ThrustLossInjected(
                    waypoint_idx=idx,
                    covered=covered,
                    remaining=remaining,
                )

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
                if survivor_tracker is not None:
                    remaining_c = survivor_tracker.candidates_for_waypoint(
                        wp.name, wp.cluster_members,
                    )
                    if remaining_c:
                        claimed = survivor_tracker.claim_below_lowest(
                            lowest_z, remaining_c,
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
                await _z_aware_fly_to(
                    drone, name, target_n, target_e, alt_down, target_ref,
                    survivor_tracker=survivor_tracker,
                    candidates=[],
                    direction="ascend",
                )

            if on_covered is not None and not wp.is_charging:
                try:
                    on_covered(wp.name)
                except Exception:
                    pass

        log.info(f"{name}: route complete")
    finally:
        stop_event.set()
        await keepalive

    await drone.offboard.stop()


# ---------------------------------------------------------------------------
# Per-drone mission task with failover and handoff handling.
# ---------------------------------------------------------------------------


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
    coordinator: HandoffCoordinator,
    commander: AICommander,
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
                    drone = await connect_drone(
                        name, drone_id, allow_standalone,
                    )
                    await wait_connected(drone, name)
                else:
                    log.error(
                        f"{name}: giving up arm after {attempt} attempts "
                        f"— reason: {exc!r}"
                    )
                    raise
    except Exception:
        abort_event.set()
        barrier_event.set()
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

    fail_at = FAIL_WAYPOINT if name == FAIL_DRONE else None

    def _covered_cb(wp_name: str) -> None:
        coordinator.note_covered(name, wp_name)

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
                        fail_at_waypoint_name=fail_at,
                        on_covered=_covered_cb,
                    )
                    route_done = True
                    break
                except ThrustLossInjected as tli:
                    # Kill motors so the airframe falls in Gazebo. The
                    # dashboard sees a hard disarm on the MAVLink bus;
                    # PX4 land detector will log the crash. Do NOT RTL —
                    # this drone is dead by design.
                    log.critical(
                        f"{name} is offline, CRITICAL: Potential Thrust Loss"
                    )
                    # Publish the DAMAGED overlay BEFORE killing motors
                    # so the dashboard right-panel swaps the condition
                    # image the instant the airframe starts falling.
                    try:
                        set_drone_status_override(
                            name,
                            {
                                "damaged": True,
                                "image": "drone_fail.png",
                                "label": "DAMAGED",
                                "reason": "thrust_loss",
                                "ts": time.time(),
                            },
                        )
                    except Exception as ui_exc:
                        log.warning(
                            f"{name}: mission UI override write failed: "
                            f"{ui_exc!r}"
                        )
                    try:
                        await drone.offboard.stop()
                    except Exception:
                        pass
                    try:
                        await drone.action.kill()
                        log.warning(
                            f"{name}: motors killed — airframe is "
                            f"ballistic (Gazebo will render the fall)"
                        )
                    except Exception as kill_exc:
                        log.warning(
                            f"{name}: action.kill() failed: {kill_exc!r} "
                            f"— attempting action.terminate()"
                        )
                        try:
                            await drone.action.terminate()
                        except Exception as term_exc:
                            log.error(
                                f"{name}: terminate() also failed: "
                                f"{term_exc!r} — PX4 failsafe is on its own"
                            )
                    coordinator.mark_offline(name)
                    # Fire the commander as a background task. It sleeps
                    # 5 s inside — awaiting inline would block the event
                    # loop's progress on the other drones' routes.
                    asyncio.create_task(
                        commander.on_failure(
                            failed=name,
                            covered=tli.covered,
                            remaining=tli.remaining,
                        )
                    )
                    return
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
                        name, drone_id, allow_standalone,
                    )
                    await wait_connected(drone, name)
                    for re_attempt in range(1, _ARM_RETRIES + 1):
                        try:
                            stalled = await arm_and_takeoff(drone, profile)
                            if stalled:
                                drone = await connect_drone(
                                    name, drone_id, allow_standalone,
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
                                    f"re-arm ({re_attempt}/{_ARM_RETRIES}): "
                                    f"{re_exc!r} — reconnecting in {delay:.2f}s"
                                )
                                await asyncio.sleep(delay)
                                drone = await connect_drone(
                                    name, drone_id, allow_standalone,
                                )
                                await wait_connected(drone, name)
                            else:
                                log.error(
                                    f"{name}: giving up recharge re-arm after "
                                    f"{re_attempt} attempts — reason: {re_exc!r}"
                                )
                                raise
                    break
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
                            name, drone_id, allow_standalone,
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
                    drone = await connect_drone(
                        name, drone_id, allow_standalone,
                    )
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
# Route extension for drone_ne — inlines the sector-SE tail into the
# normal route (before the final charging_center_ne) so drone_ne flies
# one continuous mission that covers drone_se's remainder after its own
# `collapsed_house_2` inspect. Uses ROUTES[drone_ne] in place so the
# production `resolve_route` machinery (SPECIAL_APPROACH_X75, cluster
# geometry, approach-point math) stays authoritative.
# ---------------------------------------------------------------------------


def _extended_drone_ne_route(original: List[str]) -> List[str]:
    """Insert DRONE_NE_HANDOFF_TAIL before the final charging_center_ne.

    Raises ValueError if the original route doesn't end on a charging
    waypoint — we rely on that invariant to splice the tail in place.
    """
    if not original:
        raise ValueError("drone_ne route is empty")
    tail_wp = original[-1]
    if not tail_wp.startswith("charging_center"):
        raise ValueError(
            f"drone_ne route does not end on a charging waypoint "
            f"(last={tail_wp!r}) — cannot splice handoff tail"
        )
    head = list(original[:-1])
    return head + list(DRONE_NE_HANDOFF_TAIL) + [tail_wp]


def install_drone_ne_extended_route() -> None:
    """Mutate ROUTES['drone_ne'] in place so resolve_route picks up the
    extended waypoint list. Idempotent — a second call is a no-op.
    """
    if HANDOFF_TARGET not in ROUTES:
        return
    current = ROUTES[HANDOFF_TARGET]
    if any(wp in current for wp in DRONE_NE_HANDOFF_TAIL):
        # Already spliced (e.g. re-import from a REPL).
        return
    extended = _extended_drone_ne_route(current)
    ROUTES[HANDOFF_TARGET] = extended
    log.info(
        f"{HANDOFF_TARGET}: extended route installed "
        f"({len(current)} -> {len(extended)} waypoints): "
        f"{' -> '.join(extended)}"
    )


# ---------------------------------------------------------------------------
# Top-level orchestrator — drop-in for designated_route.run
# ---------------------------------------------------------------------------


async def run(
    drone_names: List[str],
    speed_mps: float,
    allow_standalone: bool,
    all_resolved: Dict[str, List[ResolvedWaypoint]],
    recharge_cfg: Optional[RechargeConfig] = None,
    require_stable_mavsdk_s: float = 10.0,
) -> None:
    _assert_no_server_contention(allow_standalone)
    _report_server_status(drone_names)

    if require_stable_mavsdk_s > 0:
        if allow_standalone and not dr._any_dashboard_port_open():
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
        f"offboard keepalive: {dr._OFFBOARD_KEEPALIVE_HZ:.2f} Hz "
        f"(env MISSION_OFFBOARD_KEEPALIVE_HZ)"
    )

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

    # ── Handoff coordinator + AI Commander agent wiring ─────────────────
    coordinator = HandoffCoordinator()
    for nm in drone_names:
        coordinator.register(nm)

    drone_agent = DroneAgent()
    database_agent = DatabaseAgent()
    commander = AICommander(drone_agent, database_agent, coordinator)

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
                coordinator=coordinator,
                commander=commander,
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

    # drone_se is expected to raise; treat that as mission-success.
    failures = []
    for n, exc in zip(drone_names, results):
        if isinstance(exc, Exception):
            if n == FAIL_DRONE:
                log.info(
                    f"{n}: expected thrust-loss outcome — not counted as "
                    f"a mission failure"
                )
            else:
                failures.append((n, exc))
                log.error(f"{n}: FAILED — {exc}")

    if failures:
        raise RuntimeError(
            f"Route mission failed for: {', '.join(n for n, _ in failures)}"
        )

    log.info(
        "Designated route (with failover) complete: live drones landed; "
        "drone_se offline by design; drone_ne flew its extended route "
        "through the sector-SE tail."
    )


# ---------------------------------------------------------------------------
# Main — structurally identical to designated_route.main.
# ---------------------------------------------------------------------------


def main() -> None:
    args = parse_args()

    # Install the extended drone_ne route BEFORE any resolve_route call.
    # This has to be idempotent because resolve_route is called per-drone
    # below and preflight_validate may call again internally via ROUTES.
    install_drone_ne_extended_route()

    # Always register the atexit cleanup so a crash clears any damage
    # override we may have written for drone_se — otherwise the dashboard
    # would keep the blinking DAMAGED badge indefinitely.
    atexit.register(_clear_mission_ui_state_atexit_failover)

    if args.skip_lawnmower:
        set_disable_scan_overlay(True)
    else:
        set_disable_scan_overlay(False)

    bcoords = load_building_coords()
    log.info(f"Loaded {len(bcoords)} building models from target_buildings.json")

    for label, members in [
        ("house cluster", HOUSE_CLUSTER_MEMBERS),
        ("indian_house cluster", INDIAN_HOUSE_CLUSTER_MEMBERS),
    ]:
        for m in members:
            if m not in bcoords:
                log.error(f"{label} member '{m}' not found in building_models")
                sys.exit(1)

    house_cc = compute_cluster_center(HOUSE_CLUSTER_MEMBERS, bcoords)
    indian_cc = compute_cluster_center(INDIAN_HOUSE_CLUSTER_MEMBERS, bcoords)
    house_cr = cluster_clearance(house_cc, HOUSE_CLUSTER_MEMBERS, bcoords)
    indian_cr = cluster_clearance(indian_cc, INDIAN_HOUSE_CLUSTER_MEMBERS, bcoords)

    log.info(
        f"house cluster center: ({house_cc[0]:.2f}, {house_cc[1]:.2f})  "
        f"clearance={house_cr:.2f}m"
    )
    log.info(
        f"indian_house cluster center: ({indian_cc[0]:.2f}, {indian_cc[1]:.2f})"
        f"  clearance={indian_cr:.2f}m"
    )

    # Resolve main routes. ROUTES["drone_ne"] was already extended with the
    # sector-SE handoff tail (install_drone_ne_extended_route), so a single
    # resolve_route call per drone is enough — drone_ne picks up the extra
    # waypoints automatically.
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

    if HANDOFF_TARGET not in args.drones:
        log.warning(
            f"{HANDOFF_TARGET} is not in --drones; if {FAIL_DRONE} fails, "
            f"no live drone will cover the sector-SE remainder."
        )

    ok = preflight_validate(
        args.drones, all_resolved, bcoords, house_cc, indian_cc,
    )

    if args.preflight_only:
        sys.exit(0 if ok else 1)
    if not ok:
        log.error("Preflight validation failed — aborting mission.")
        sys.exit(1)

    recharge_cfg = build_recharge_config(args)

    try:
        if args.skip_lawnmower:
            _state, _catalog, _mission_id, _seeded = (
                initialize_mission_state_skip_lawnmower(args.drones)
            )
            _snap = _state.read() or {}
            _discovered = (
                _snap.get("discovered", {}) if isinstance(_snap, dict) else {}
            )
            _per_drone = (
                _snap.get("per_drone", {}) if isinstance(_snap, dict) else {}
            )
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

    if not args.skip_lawnmower:
        lawnmower_script = (
            Path(dr.__file__).resolve().parent / "lawnmower_search.py"
        )
        log.info(f"Starting lawnmower search: {lawnmower_script}")

        lm_cmd = [sys.executable, str(lawnmower_script)]
        if args.allow_standalone_fallback:
            lm_cmd.append("--allow-standalone-fallback")
        if len(args.drones) < len(DRONE_NAME_TO_ID):
            lm_cmd.extend(["--drones"] + args.drones)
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

    try:
        asyncio.run(
            run(
                args.drones, args.speed, args.allow_standalone_fallback,
                all_resolved,
                recharge_cfg=recharge_cfg,
                require_stable_mavsdk_s=args.require_stable_mavsdk_s,
            )
        )
    finally:
        # Always clear the overlay flag AND any DAMAGED overrides on
        # shutdown so a clean next-run starts with a neutral dashboard.
        clear_failover_mission_ui_state()


if __name__ == "__main__":
    main()
