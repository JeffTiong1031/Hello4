#!/usr/bin/env python3
"""FastAPI telemetry bridge for the live 2D dashboard.

Streams merged fleet telemetry over a WebSocket at 20 Hz. MAVSDK is the
primary source; if a drone's stream goes stale, a Gazebo `gz topic` echo of
dynamic_pose/info fills in as a fallback. All outgoing frames are appended
to a JSONL log so the frontend can replay them later.
"""
import argparse
import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from mavsdk import System


REPO_ROOT = Path(__file__).resolve().parent.parent
WORLD_DATA = REPO_ROOT / "world" / "target_buildings.json"
DEFAULT_LOG_DIR = REPO_ROOT / "logs" / "telemetry"
DEFAULT_WORLD_NAME = os.environ.get("DASHBOARD_WORLD_NAME", "disaster_zone_new")

# Mission UI state file. Written by designated_route.py (and any future
# orchestrator) to signal frontend-only flags such as whether the scan-cover
# overlay should be hidden. The file is intentionally tiny and best-effort:
# missing / malformed → assume defaults (overlay enabled).
MISSION_UI_STATE_PATH = Path(
    os.environ.get(
        "MISSION_UI_STATE_PATH",
        str(REPO_ROOT / "logs" / "mission_ui_state.json"),
    )
)

# Survivor discovery state file, written by scripts/survivor_state.py's
# SurvivorState class. The backend reads it with mtime caching each
# broadcast tick and embeds the payload into fleet frames so the frontend
# can show per-drone survivor counts and reveal discovered survivors.
SURVIVOR_STATE_PATH = Path(
    os.environ.get(
        "SURVIVOR_STATE_PATH",
        str(REPO_ROOT / "logs" / "survivor_state.json"),
    )
)

# Spawn poses match the drone models pre-placed in
# world/disaster_zone_newest.sdf, which sit on top of each charging pad.
# (name, mavlink_udp_port, mavsdk_server_port, spawn_pose_xyz_yaw)
DRONES: List[Dict] = [
    {"name": "drone_nw", "udp": 14540, "server": 50051, "spawn": (-35.0, 85.0, 2.49, 0.0)},
    {"name": "drone_ne", "udp": 14541, "server": 50052, "spawn": (150.0, 85.0, 2.49, 0.0)},
    {"name": "drone_se", "udp": 14542, "server": 50053, "spawn": (150.0, -100.0, 2.49, 0.0)},
    {"name": "drone_sw", "udp": 14543, "server": 50054, "spawn": (-35.0, -100.0, 2.49, 0.0)},
]

# ── Load-shaping knobs (env-configurable) ─────────────────────────────────
# During long concurrent missions, mavsdk_server can overload its callback
# queue if every drone streams position/attitude/in_air/battery at PX4's
# default high rate while the backend also broadcasts at 20 Hz and writes
# JSONL per frame. Lower defaults keep the 2D dashboard usable and prevent
# the "User callback queue too slow" warnings that precede mavsdk_server
# crashes (exit status 134) and the GUI lag regression.
#
# All of these are safe to raise if you have spare capacity.
def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        v = float(raw)
    except ValueError:
        return default
    return max(lo, min(hi, v))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


STREAM_HZ = _env_float("DASHBOARD_STREAM_HZ", 8.0, 1.0, 30.0)
STREAM_PERIOD = 1.0 / STREAM_HZ
STALE_AFTER_S = _env_float("DASHBOARD_STALE_AFTER_S", 1.5, 0.2, 10.0)

# Per-stream MAVSDK rates. Keep position + attitude at display-useful rates
# but down-sample in_air / battery which only need to move the UI occasionally.
TELEMETRY_POSITION_HZ = _env_float("DASHBOARD_TELEMETRY_POSITION_HZ", 5.0, 1.0, 30.0)
TELEMETRY_ATTITUDE_HZ = _env_float("DASHBOARD_TELEMETRY_ATTITUDE_HZ", 5.0, 1.0, 30.0)
TELEMETRY_IN_AIR_HZ = _env_float("DASHBOARD_TELEMETRY_IN_AIR_HZ", 1.0, 0.2, 10.0)
TELEMETRY_BATTERY_HZ = _env_float("DASHBOARD_TELEMETRY_BATTERY_HZ", 1.0, 0.2, 10.0)

# JSONL logging is useful for replay but dominates I/O on long runs. Disable
# via DASHBOARD_TELEMETRY_JSONL=0 during stress/soak tests.
TELEMETRY_JSONL_ENABLED = _env_bool("DASHBOARD_TELEMETRY_JSONL", True)

# ── Dashboard-only virtual battery model ────────────────────────────────────
# PURPOSE: Provides a visible battery/charging animation in the UI even when
# PX4 SITL doesn't drain its own simulated battery fast enough to be
# noticeable.
#
# AUTHORITATIVE SEMANTICS:
#   This battery is VISUALIZATION ONLY. It does NOT affect:
#     • MAVSDK flight commands sent to any drone
#     • PX4 physics or Gazebo simulation state
#     • Any decision in lawnmower_search.py (which never reads battery)
#   Drones complete their full sector sweep regardless of this value.
#   The charging animation activates when a drone lands near its pad —
#   that is a dashboard display effect, not a real charging event.
#
# PX4 telemetry battery wins when it reports a value below 99.5%; otherwise
# the virtual model keeps the UI animated.
BATTERY_DRAIN_PCT_PER_S = 0.1   # 0.1 %/s drain while airborne (~400 s to reach 60%)
BATTERY_CHARGE_PCT_PER_S = 3.0  # 3.0 %/s charge while near pad (~33 s from 0→100%)
CHARGE_PAD_RADIUS_M = 5.0       # metres; "near pad" threshold for charging state


class DroneState:
    """Latest normalized world-frame state for one drone."""

    def __init__(self, name: str, spawn):
        self.name = name
        self.spawn_x, self.spawn_y, self.spawn_z, self.spawn_yaw = spawn
        self.x: float = self.spawn_x
        self.y: float = self.spawn_y
        self.z: float = self.spawn_z
        self.heading_deg: float = 0.0
        self.speed_mps: float = 0.0
        self.source: str = "init"
        self.mav_last_update: float = 0.0
        self.gz_last_update: float = 0.0
        self.connected: bool = False
        self.in_air: bool = False
        self.battery_pct: float = 100.0          # virtual/dashboard battery
        self.mav_battery_pct: Optional[float] = None  # last value from PX4 telemetry
        self._battery_last_tick: float = 0.0

    def _tick_battery(self, now: float) -> None:
        """Integrate the virtual battery based on flight/charge state."""
        if self._battery_last_tick == 0.0:
            self._battery_last_tick = now
            return
        dt = now - self._battery_last_tick
        self._battery_last_tick = now
        if dt <= 0:
            return
        dx = self.x - self.spawn_x
        dy = self.y - self.spawn_y
        near_pad = (dx * dx + dy * dy) <= (CHARGE_PAD_RADIUS_M * CHARGE_PAD_RADIUS_M)
        # Use MAVSDK in_air flag when available; fall back to height check so
        # the battery drains correctly when only the Gazebo position source is
        # active (in_air would stay False without a live MAVSDK stream).
        is_airborne = self.in_air or (self.z > self.spawn_z + 1.5)
        if is_airborne:
            self.battery_pct = max(0.0, self.battery_pct - BATTERY_DRAIN_PCT_PER_S * dt)
        elif near_pad and self.battery_pct < 100.0:
            self.battery_pct = min(100.0, self.battery_pct + BATTERY_CHARGE_PCT_PER_S * dt)

    def _compute_status(self) -> str:
        dx = self.x - self.spawn_x
        dy = self.y - self.spawn_y
        near_pad = (dx * dx + dy * dy) <= (CHARGE_PAD_RADIUS_M * CHARGE_PAD_RADIUS_M)
        if self.in_air:
            return "flying"
        if near_pad:
            return "charging" if self.battery_pct < 99.5 else "idle"
        return "landed"

    def snapshot(self, now: float, survivors_found: int = 0) -> Dict:
        self._tick_battery(now)
        # PX4 telemetry battery wins only when it actually reports a drained
        # value (< 99.5%); otherwise stick with the virtual model so the UI
        # always has an animated battery even if SITL doesn't drain.
        display_battery = self.battery_pct
        if self.mav_battery_pct is not None and self.mav_battery_pct < 99.5:
            display_battery = min(display_battery, self.mav_battery_pct)
        status = self._compute_status()
        # Pick best source based on freshness. MAVSDK wins if recent.
        if now - self.mav_last_update <= STALE_AFTER_S and self.mav_last_update > 0:
            source = "mavsdk"
        elif now - self.gz_last_update <= STALE_AFTER_S and self.gz_last_update > 0:
            source = "gazebo"
        else:
            source = "stale"
        return {
            "id": self.name,
            "name": self.name,
            "x": round(self.x, 3),
            "y": round(self.y, 3),
            "z": round(self.z, 3),
            "heading": round(self.heading_deg, 2),
            "speed": round(self.speed_mps, 3),
            "source": source,
            "connected": self.connected,
            "in_air": self.in_air,
            "status": status,
            "battery": round(display_battery, 1),
            "survivors_found": int(survivors_found),
            "mav_age_ms": int(max(0.0, now - self.mav_last_update) * 1000) if self.mav_last_update else None,
            "gz_age_ms": int(max(0.0, now - self.gz_last_update) * 1000) if self.gz_last_update else None,
        }


class FleetRegistry:
    def __init__(self):
        self.drones: Dict[str, DroneState] = {
            d["name"]: DroneState(d["name"], d["spawn"]) for d in DRONES
        }

    def update_mavsdk(self, name: str, north: float, east: float, down: float,
                      vn: float, ve: float, vd: float, heading_deg: float) -> None:
        ds = self.drones.get(name)
        if ds is None:
            return
        # NED -> ENU world frame translation using the known spawn pose.
        ds.x = ds.spawn_x + east
        ds.y = ds.spawn_y + north
        ds.z = ds.spawn_z + (-down)
        ds.heading_deg = heading_deg
        ds.speed_mps = math.sqrt(vn * vn + ve * ve + vd * vd)
        ds.mav_last_update = time.time()

    def update_gazebo(self, name: str, x: float, y: float, z: float,
                      heading_deg: Optional[float]) -> None:
        ds = self.drones.get(name)
        if ds is None:
            return
        ds.x = x
        ds.y = y
        ds.z = z
        if heading_deg is not None:
            ds.heading_deg = heading_deg
        ds.gz_last_update = time.time()

    def snapshot(self, per_drone_survivors: Optional[Dict[str, int]] = None) -> List[Dict]:
        now = time.time()
        pds = per_drone_survivors or {}
        return [
            ds.snapshot(now, survivors_found=int(pds.get(ds.name, 0) or 0))
            for ds in self.drones.values()
        ]


class MavsdkSubscriber:
    """Subscribes to MAVSDK telemetry for one drone; writes into the registry."""

    def __init__(self, cfg: Dict, registry: FleetRegistry):
        self.cfg = cfg
        self.registry = registry
        self.system: Optional[System] = None
        self._tasks: List[asyncio.Task] = []
        self._start_task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        """Reconnect loop: attempt a session, then back off and retry on failure."""
        name = self.cfg["name"]
        backoff = 2.0
        while True:
            self.registry.drones[name].connected = False
            try:
                await self._run_session()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[mavsdk:{name}] session error: {exc}; retry in {backoff:.0f}s")
            else:
                print(f"[mavsdk:{name}] session ended; reconnecting in {backoff:.0f}s")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.5, 30.0)

    async def _run_session(self) -> None:
        """One connect + stream session. Returns when any stream exits."""
        name = self.cfg["name"]
        server_port = self.cfg["server"]
        # Attach to the already-running mavsdk_server (started by start_dashboard.sh).
        # Using mavsdk_server_address keeps _server_process=None, so System.__del__
        # never kills the process on garbage collection or reconnect.
        self.system = System(mavsdk_server_address="localhost", port=server_port)
        await self.system.connect()

        # Explicitly down-sample each telemetry stream from PX4's default.
        # Each set_rate call is best-effort — PX4 may reject a rate it
        # doesn't like (very rare) but we continue either way.
        await self._apply_telemetry_rates()

        tasks = [
            asyncio.create_task(self._watch_connection()),
            asyncio.create_task(self._stream_position_velocity()),
            asyncio.create_task(self._stream_heading()),
            asyncio.create_task(self._stream_in_air()),
            asyncio.create_task(self._stream_battery()),
        ]
        self._tasks = tasks
        try:
            # Block until the first stream task exits (error or normal return).
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._tasks = []

    async def _apply_telemetry_rates(self) -> None:
        """Best-effort: tell PX4 to throttle each stream we consume.
        A rejected rate is logged at debug level and ignored — it only
        means the drone will stream faster than we need (harmless but
        noisier)."""
        name = self.cfg["name"]
        attempts = [
            ("position_velocity_ned", TELEMETRY_POSITION_HZ,
             self.system.telemetry.set_rate_position_velocity_ned),
            ("attitude_euler", TELEMETRY_ATTITUDE_HZ,
             self.system.telemetry.set_rate_attitude_euler),
            ("in_air", TELEMETRY_IN_AIR_HZ,
             self.system.telemetry.set_rate_in_air),
            ("battery", TELEMETRY_BATTERY_HZ,
             self.system.telemetry.set_rate_battery),
        ]
        for label, hz, setter in attempts:
            try:
                await setter(hz)
            except Exception as e:
                print(f"[mavsdk:{name}] set_rate_{label}({hz}) ignored: {e}")

    async def _watch_connection(self) -> None:
        name = self.cfg["name"]
        try:
            async for state in self.system.core.connection_state():
                self.registry.drones[name].connected = bool(state.is_connected)
        except Exception as e:
            print(f"[mavsdk:{name}] connection watcher error: {e}")

    async def _stream_position_velocity(self) -> None:
        name = self.cfg["name"]
        try:
            async for pv in self.system.telemetry.position_velocity_ned():
                self.registry.update_mavsdk(
                    name,
                    pv.position.north_m,
                    pv.position.east_m,
                    pv.position.down_m,
                    pv.velocity.north_m_s,
                    pv.velocity.east_m_s,
                    pv.velocity.down_m_s,
                    self.registry.drones[name].heading_deg,
                )
        except Exception as e:
            print(f"[mavsdk:{name}] position stream error: {e}")

    async def _stream_heading(self) -> None:
        name = self.cfg["name"]
        try:
            async for att in self.system.telemetry.attitude_euler():
                self.registry.drones[name].heading_deg = att.yaw_deg
        except Exception as e:
            print(f"[mavsdk:{name}] heading stream error: {e}")

    async def _stream_in_air(self) -> None:
        name = self.cfg["name"]
        try:
            async for in_air in self.system.telemetry.in_air():
                self.registry.drones[name].in_air = bool(in_air)
        except Exception as e:
            print(f"[mavsdk:{name}] in_air stream error: {e}")

    async def _stream_battery(self) -> None:
        name = self.cfg["name"]
        try:
            async for bat in self.system.telemetry.battery():
                pct = float(bat.remaining_percent)
                # MAVSDK proto nominally reports 0..1, but some releases emit
                # 0..100. Normalize by ranging check.
                if pct <= 1.0:
                    pct *= 100.0
                self.registry.drones[name].mav_battery_pct = pct
        except Exception as e:
            print(f"[mavsdk:{name}] battery stream error: {e}")

    async def stop(self) -> None:
        # Cancel the reconnect loop first; it will cancel inner tasks via the
        # finally block in _run_session before propagating CancelledError.
        if self._start_task is not None:
            self._start_task.cancel()
            try:
                await self._start_task
            except (asyncio.CancelledError, Exception):
                pass
        # Belt-and-suspenders: cancel any still-live stream tasks.
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass


class GazeboFallback:
    """Best-effort reader of Gazebo dynamic poses via `gz topic -e`.

    Parses the text output of gz topic echo. Runs as a background subprocess
    and updates the registry when MAVSDK stops being the freshest source.
    Silently disables itself if the `gz` binary is unavailable.
    """

    _POSE_RX = re.compile(
        r"name:\s*\"(?P<name>[^\"]+)\".*?position\s*\{\s*x:\s*(?P<x>-?\d+\.?\d*)\s*y:\s*(?P<y>-?\d+\.?\d*)\s*z:\s*(?P<z>-?\d+\.?\d*)",
        re.DOTALL,
    )

    def __init__(self, registry: FleetRegistry, world_name: str):
        self.registry = registry
        self.world_name = world_name
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.enabled = False
        self._task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        if shutil.which("gz") is None:
            print("[gazebo] 'gz' CLI not found; fallback disabled")
            return
        topic = f"/world/{self.world_name}/dynamic_pose/info"
        try:
            self.proc = await asyncio.create_subprocess_exec(
                "gz", "topic", "-e", "-t", topic,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except Exception as e:
            print(f"[gazebo] failed to start gz topic: {e}")
            return
        self.enabled = True
        self._task = asyncio.create_task(self._reader_loop())
        print(f"[gazebo] fallback subscribed to {topic}")

    async def _reader_loop(self) -> None:
        assert self.proc and self.proc.stdout
        buf: List[str] = []
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="ignore")
                # dynamic_pose/info messages come as blocks; a blank line ends one.
                if text.strip() == "" and buf:
                    self._parse_block("".join(buf))
                    buf = []
                else:
                    buf.append(text)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[gazebo] reader error: {e}")

    def _parse_block(self, block: str) -> None:
        known = set(self.registry.drones.keys())
        for m in self._POSE_RX.finditer(block):
            name = m.group("name")
            if name not in known:
                continue
            try:
                x = float(m.group("x"))
                y = float(m.group("y"))
                z = float(m.group("z"))
            except ValueError:
                continue
            self.registry.update_gazebo(name, x, y, z, None)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.terminate()
                await asyncio.wait_for(self.proc.wait(), timeout=2.0)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass


class TelemetryLogger:
    """JSONL frame logger. No-op when `enabled=False` so long stress runs
    don't pay the per-frame serialize + line-buffered fsync cost."""

    def __init__(self, log_dir: Path, enabled: bool = True):
        self.enabled = enabled
        self.path: Optional[Path] = None
        self._fh = None
        if not enabled:
            print("[logger] JSONL telemetry logging DISABLED "
                  "(DASHBOARD_TELEMETRY_JSONL=0)")
            return
        log_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        self.path = log_dir / f"telemetry_{ts}.jsonl"
        self._fh = open(self.path, "a", buffering=1)
        print(f"[logger] writing telemetry to {self.path}")

    def write(self, frame: Dict) -> None:
        if self._fh is None:
            return
        self._fh.write(json.dumps(frame, separators=(",", ":")) + "\n")

    def close(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.close()
        except Exception:
            pass


class WebSocketHub:
    def __init__(self):
        self.clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def add(self, ws: WebSocket) -> None:
        async with self._lock:
            self.clients.add(ws)

    async def remove(self, ws: WebSocket) -> None:
        async with self._lock:
            self.clients.discard(ws)

    async def broadcast(self, payload: str) -> None:
        dead: List[WebSocket] = []
        for ws in list(self.clients):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        if dead:
            async with self._lock:
                for ws in dead:
                    self.clients.discard(ws)


class MissionUiStateReader:
    """Polls the mission UI state file with mtime-based caching.

    Reads at most once per `min_interval_s` AND only re-parses when mtime
    changes. The file is tiny (a few bytes) but the broadcast loop runs
    at STREAM_HZ, so even a cheap stat per tick is unnecessary. Returns
    a dict embedded into outgoing fleet frames; if anything goes wrong
    (file missing, malformed JSON, IO error) the cached payload is
    returned — defaulting to overlay-enabled.
    """

    DEFAULT_PAYLOAD: Dict = {"disable_scan_overlay": False}

    def __init__(self, path: Path, min_interval_s: float = 0.25):
        self._path = path
        self._min_interval = max(0.0, min_interval_s)
        self._cached: Dict = dict(self.DEFAULT_PAYLOAD)
        self._cached_mtime: float = -1.0
        self._last_check: float = 0.0

    def get(self) -> Dict:
        now = time.monotonic()
        if now - self._last_check < self._min_interval:
            return self._cached
        self._last_check = now
        try:
            st = self._path.stat()
        except FileNotFoundError:
            self._cached = dict(self.DEFAULT_PAYLOAD)
            self._cached_mtime = -1.0
            return self._cached
        except OSError:
            return self._cached
        if st.st_mtime == self._cached_mtime:
            return self._cached
        try:
            raw = self._path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return self._cached
        if not isinstance(data, dict):
            return self._cached
        # Whitelist the fields we forward to the frontend so a noisy writer
        # can't grow the fleet frame unboundedly.
        out: Dict = {
            "disable_scan_overlay": bool(data.get("disable_scan_overlay", False)),
        }
        src = data.get("source")
        if isinstance(src, str):
            out["source"] = src
        ts = data.get("ts")
        if isinstance(ts, (int, float)):
            out["ts"] = float(ts)
        overrides = data.get("drone_status_overrides")
        if isinstance(overrides, dict):
            # Per-drone status overrides emitted by mission scripts (e.g.
            # designated_route_failover marks drone_se DAMAGED on thrust
            # loss). Only forward well-known fields so an errant writer
            # can't smuggle arbitrary payloads into the fleet frame.
            clean: Dict[str, Dict[str, object]] = {}
            for drone_id, payload in overrides.items():
                if not isinstance(drone_id, str) or not isinstance(payload, dict):
                    continue
                entry: Dict[str, object] = {}
                if "damaged" in payload:
                    entry["damaged"] = bool(payload.get("damaged"))
                label = payload.get("label")
                if isinstance(label, str):
                    entry["label"] = label
                image = payload.get("image")
                if isinstance(image, str):
                    entry["image"] = image
                reason = payload.get("reason")
                if isinstance(reason, str):
                    entry["reason"] = reason
                ov_ts = payload.get("ts")
                if isinstance(ov_ts, (int, float)):
                    entry["ts"] = float(ov_ts)
                if entry:
                    clean[drone_id] = entry
            if clean:
                out["drone_status_overrides"] = clean
        self._cached = out
        self._cached_mtime = st.st_mtime
        return self._cached


class SurvivorStateReader:
    """Polls the shared survivor discovery state file with mtime caching.

    Mirrors the caching pattern used by MissionUiStateReader so the
    broadcast loop does not stat/parse the file on every tick. Returns
    the full payload (total, survivor_ids, per_drone, discovered, etc.)
    that's embedded into fleet frames. When the file is missing (no
    mission has run yet) the default payload with total=0 is returned.
    """

    DEFAULT_PAYLOAD: Dict = {
        "mission_id": None,
        "total": 0,
        "survivor_ids": [],
        "non_building_ids": [],
        "discovered": {},
        "per_drone": {},
        "discovered_ids": [],
        "updated_ts": None,
        "source_phase": None,
    }

    def __init__(self, path: Path, min_interval_s: float = 0.25):
        self._path = path
        self._min_interval = max(0.0, min_interval_s)
        self._cached: Dict = dict(self.DEFAULT_PAYLOAD)
        self._cached_mtime: float = -1.0
        self._last_check: float = 0.0

    def get(self) -> Dict:
        now = time.monotonic()
        if now - self._last_check < self._min_interval:
            return self._cached
        self._last_check = now
        try:
            st = self._path.stat()
        except FileNotFoundError:
            self._cached = dict(self.DEFAULT_PAYLOAD)
            self._cached_mtime = -1.0
            return self._cached
        except OSError:
            return self._cached
        if st.st_mtime == self._cached_mtime:
            return self._cached
        try:
            raw = self._path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return self._cached
        if not isinstance(data, dict):
            return self._cached
        discovered = data.get("discovered") or {}
        if not isinstance(discovered, dict):
            discovered = {}
        per_drone = data.get("per_drone") or {}
        if not isinstance(per_drone, dict):
            per_drone = {}
        survivor_ids = data.get("survivor_ids") or []
        if not isinstance(survivor_ids, list):
            survivor_ids = []
        non_building_ids = data.get("non_building_ids") or []
        if not isinstance(non_building_ids, list):
            non_building_ids = []
        out: Dict = {
            "mission_id": data.get("mission_id"),
            "total": int(data.get("total") or len(survivor_ids)),
            "survivor_ids": list(survivor_ids),
            "non_building_ids": list(non_building_ids),
            "discovered": discovered,
            "discovered_ids": sorted(discovered.keys()),
            "per_drone": {k: int(v) for k, v in per_drone.items()},
            "updated_ts": data.get("updated_ts"),
            "source_phase": data.get("source_phase"),
        }
        self._cached = out
        self._cached_mtime = st.st_mtime
        return self._cached


class DashboardService:
    def __init__(self, log_dir: Path, world_name: str):
        self.registry = FleetRegistry()
        self.hub = WebSocketHub()
        self.logger = TelemetryLogger(log_dir, enabled=TELEMETRY_JSONL_ENABLED)
        self.mav_subs: List[MavsdkSubscriber] = []
        self.gazebo = GazeboFallback(self.registry, world_name)
        self._stream_task: Optional[asyncio.Task] = None
        self.mission_state = MissionUiStateReader(MISSION_UI_STATE_PATH)
        self.survivor_state = SurvivorStateReader(SURVIVOR_STATE_PATH)

    async def start(self) -> None:
        print(
            f"[dashboard] stream_hz={STREAM_HZ:.1f} "
            f"stale_after_s={STALE_AFTER_S:.2f} "
            f"pos_hz={TELEMETRY_POSITION_HZ:.1f} "
            f"att_hz={TELEMETRY_ATTITUDE_HZ:.1f} "
            f"in_air_hz={TELEMETRY_IN_AIR_HZ:.1f} "
            f"bat_hz={TELEMETRY_BATTERY_HZ:.1f} "
            f"jsonl={'on' if TELEMETRY_JSONL_ENABLED else 'off'}"
        )
        for cfg in DRONES:
            sub = MavsdkSubscriber(cfg, self.registry)
            self.mav_subs.append(sub)
            sub._start_task = asyncio.create_task(sub.start())
        await self.gazebo.start()
        self._stream_task = asyncio.create_task(self._broadcast_loop())

    async def _broadcast_loop(self) -> None:
        next_tick = time.time()
        while True:
            survivors_payload = self.survivor_state.get()
            per_drone_counts = survivors_payload.get("per_drone") or {}
            frame = {
                "type": "fleet",
                "ts": time.time(),
                "drones": self.registry.snapshot(per_drone_counts),
                "mission": self.mission_state.get(),
                "survivors": {
                    "mission_id": survivors_payload.get("mission_id"),
                    "total": survivors_payload.get("total", 0),
                    "discovered_ids": survivors_payload.get("discovered_ids", []),
                    "per_drone": survivors_payload.get("per_drone", {}),
                    # Forward per-survivor attribution (drone/phase/ts) so the
                    # frontend can source the responder from authoritative
                    # state instead of falling back to a nearest-drone guess.
                    "discovered": survivors_payload.get("discovered", {}),
                    "updated_ts": survivors_payload.get("updated_ts"),
                },
            }
            payload = json.dumps(frame, separators=(",", ":"))
            if self.logger.enabled:
                try:
                    self.logger.write(frame)
                except Exception as e:
                    print(f"[logger] write failed: {e}")
            await self.hub.broadcast(payload)

            next_tick += STREAM_PERIOD
            sleep_for = next_tick - time.time()
            if sleep_for < 0:
                next_tick = time.time()
            else:
                await asyncio.sleep(sleep_for)

    async def stop(self) -> None:
        if self._stream_task:
            self._stream_task.cancel()
            try:
                await self._stream_task
            except (asyncio.CancelledError, Exception):
                pass
        for sub in self.mav_subs:
            await sub.stop()
        await self.gazebo.stop()
        self.logger.close()

    def health(self) -> Dict:
        now = time.time()
        per_drone = []
        connected = 0
        for ds in self.registry.drones.values():
            if ds.connected:
                connected += 1
            per_drone.append({
                "name": ds.name,
                "connected": ds.connected,
                "mav_age_ms": int((now - ds.mav_last_update) * 1000) if ds.mav_last_update else None,
                "gz_age_ms": int((now - ds.gz_last_update) * 1000) if ds.gz_last_update else None,
            })
        return {
            "ok": True,
            "clients": len(self.hub.clients),
            "connected_drones": connected,
            "gazebo_fallback_enabled": self.gazebo.enabled,
            "drones": per_drone,
        }


def load_map_data() -> Dict:
    if WORLD_DATA.exists():
        return json.loads(WORLD_DATA.read_text(encoding="utf-8"))
    return {"building_models": [], "survivor_models": [], "target_buildings": []}


def build_app(log_dir: Path, world_name: str) -> FastAPI:
    service = DashboardService(log_dir=log_dir, world_name=world_name)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await service.start()
        try:
            yield
        finally:
            await service.stop()

    app = FastAPI(title="godeye-drone dashboard", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> JSONResponse:
        return JSONResponse(service.health())

    @app.get("/map-data")
    async def map_data() -> JSONResponse:
        return JSONResponse(load_map_data())

    @app.websocket("/ws/telemetry")
    async def telemetry_ws(ws: WebSocket) -> None:
        await ws.accept()
        await service.hub.add(ws)
        try:
            while True:
                # Keep the connection open; clients currently do not send.
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            await service.hub.remove(ws)

    return app


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Dashboard telemetry backend")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR)
    p.add_argument("--world-name", default=DEFAULT_WORLD_NAME)
    return p.parse_args()


def main() -> None:
    args = parse_args()
    import uvicorn

    app = build_app(log_dir=args.log_dir, world_name=args.world_name)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
