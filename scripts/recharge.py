#!/usr/bin/env python3
"""
Battery-threshold auto-recharge support for both mission scripts
(lawnmower_search.py, designated_route.py).

Responsibilities:
    - Parse the shared recharge CLI flags.
    - Subscribe to the dashboard telemetry WebSocket (/ws/telemetry) and
      maintain the latest battery percentage per drone.
    - Provide helpers that the mission scripts call between waypoints to
      decide whether to trigger an RTL/charge/resume cycle.

The dashboard battery is still DASHBOARD-ONLY data. The mission scripts
opt in to acting on it via --recharge-threshold / --recharge-drones.
When auto-recharge is disabled, nothing here is activated and mission
semantics are identical to the pre-recharge behaviour.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

import websockets
from websockets.exceptions import ConnectionClosed, InvalidURI


DEFAULT_RECHARGE_DRONES: List[str] = ["drone_nw", "drone_ne", "drone_se"]
DEFAULT_WS_URL = "ws://127.0.0.1:8765/ws/telemetry"
DEFAULT_THRESHOLD = 20.0
DEFAULT_FULL_THRESHOLD = 100.0


log = logging.getLogger("recharge")


@dataclass
class RechargeConfig:
    enabled: bool
    threshold: float
    full_threshold: float
    drones: Set[str]
    ws_url: str

    def eligible(self, drone_name: str) -> bool:
        return self.enabled and drone_name in self.drones


class RechargeRequested(Exception):
    """
    Raised inside a mission loop to signal that the drone needs to return
    to the hub for a recharge. Carries enough state to resume afterwards.
    """
    def __init__(
        self,
        battery: float,
        waypoint_idx: int,
        ned_n: float,
        ned_e: float,
    ) -> None:
        super().__init__(
            f"recharge requested: battery={battery:.1f}% at wp_idx={waypoint_idx}"
        )
        self.battery = battery
        self.waypoint_idx = waypoint_idx
        self.ned_n = ned_n
        self.ned_e = ned_e


class BatteryMonitor:
    """
    Tiny async WebSocket client that keeps the latest battery % per drone.

    Usage:
        monitor = BatteryMonitor(cfg)
        await monitor.start()       # fails fast if WS unreachable
        ...
        pct = monitor.get("drone_nw")
        await monitor.wait_full("drone_nw", 100.0)
        await monitor.stop()

    Frame format produced by dashboard_backend.py:
        {"type": "fleet", "ts": ..., "drones": [{"name": "...", "battery": 93.5, ...}, ...]}
    """

    def __init__(self, cfg: RechargeConfig) -> None:
        self.cfg = cfg
        self._latest: Dict[str, float] = {}
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._first_frame = asyncio.Event()

    async def start(self, first_frame_timeout_s: float = 10.0) -> None:
        """
        Connect to the WS and spin up the background reader. Raises
        RuntimeError if the first frame does not arrive within the timeout
        so the caller can fail fast before any drone arms.
        """
        self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(
                self._first_frame.wait(), timeout=first_frame_timeout_s
            )
        except asyncio.TimeoutError:
            await self.stop()
            raise RuntimeError(
                f"Auto-recharge enabled but no telemetry frames received "
                f"from {self.cfg.ws_url} within {first_frame_timeout_s:.0f}s. "
                f"Start the dashboard (./scripts/start_dashboard.sh) first, "
                f"or pass --disable-auto-recharge."
            )

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    def get(self, drone_name: str) -> Optional[float]:
        return self._latest.get(drone_name)

    async def wait_full(
        self,
        drone_name: str,
        full_threshold: Optional[float] = None,
        poll_s: float = 2.0,
        log_every_s: float = 10.0,
    ) -> float:
        """
        Block until battery >= full_threshold (default: cfg.full_threshold).
        Returns the observed battery percentage.
        """
        target = (
            full_threshold
            if full_threshold is not None
            else self.cfg.full_threshold
        )
        loop = asyncio.get_event_loop()
        last_log = 0.0
        while True:
            pct = self._latest.get(drone_name)
            now = loop.time()
            if pct is not None and pct >= target:
                log.info(
                    f"{drone_name}: RECHARGE_FULL reached battery={pct:.1f}% "
                    f"(target {target:.1f}%)"
                )
                return pct
            if now - last_log >= log_every_s:
                shown = f"{pct:.1f}%" if pct is not None else "unknown"
                log.info(
                    f"{drone_name}: RECHARGE_WAIT battery={shown} "
                    f"(target {target:.1f}%)"
                )
                last_log = now
            await asyncio.sleep(poll_s)

    async def _run(self) -> None:
        """Persistent WS reader with reconnect on failure."""
        backoff = 1.0
        while not self._stop.is_set():
            try:
                async with websockets.connect(
                    self.cfg.ws_url,
                    ping_interval=20.0,
                    ping_timeout=20.0,
                    open_timeout=5.0,
                    max_size=4 * 1024 * 1024,
                ) as ws:
                    backoff = 1.0
                    log.info(f"recharge monitor: connected to {self.cfg.ws_url}")
                    async for raw in ws:
                        self._consume(raw)
                        if not self._first_frame.is_set():
                            self._first_frame.set()
                        if self._stop.is_set():
                            break
            except (ConnectionClosed, OSError, InvalidURI, asyncio.TimeoutError) as exc:
                if self._stop.is_set():
                    return
                log.warning(
                    f"recharge monitor: WS error ({exc!r}) — "
                    f"reconnecting in {backoff:.1f}s"
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 15.0)
            except asyncio.CancelledError:
                return

    def _consume(self, raw: str) -> None:
        try:
            frame = json.loads(raw)
        except json.JSONDecodeError:
            return
        if frame.get("type") != "fleet":
            return
        for d in frame.get("drones", ()):
            name = d.get("name")
            bat = d.get("battery")
            if isinstance(name, str) and isinstance(bat, (int, float)):
                self._latest[name] = float(bat)


# ---------------------------------------------------------------------------
# CLI plumbing — same flags in both mission scripts
# ---------------------------------------------------------------------------


def add_recharge_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--recharge-threshold", type=float, default=DEFAULT_THRESHOLD,
        help=(
            "Dashboard battery %% at or below which an eligible drone "
            "returns to its hub to recharge (default: 20)."
        ),
    )
    parser.add_argument(
        "--recharge-full-threshold", type=float, default=DEFAULT_FULL_THRESHOLD,
        help=(
            "Dashboard battery %% required before resuming the mission "
            "after an RTL (default: 100)."
        ),
    )
    parser.add_argument(
        "--recharge-drones", nargs="+",
        default=list(DEFAULT_RECHARGE_DRONES),
        help=(
            "Drones eligible for auto-recharge. "
            "Default excludes drone_sw (still runs to completion)."
        ),
    )
    parser.add_argument(
        "--disable-auto-recharge", action="store_true",
        help="Disable the battery-threshold auto-recharge cycle entirely.",
    )
    parser.add_argument(
        "--dashboard-ws-url", default=DEFAULT_WS_URL,
        help=(
            "Dashboard telemetry WebSocket URL used as battery source "
            f"(default: {DEFAULT_WS_URL})."
        ),
    )


def build_recharge_config(args: argparse.Namespace) -> RechargeConfig:
    return RechargeConfig(
        enabled=not bool(getattr(args, "disable_auto_recharge", False)),
        threshold=float(args.recharge_threshold),
        full_threshold=float(args.recharge_full_threshold),
        drones=set(args.recharge_drones),
        ws_url=str(args.dashboard_ws_url),
    )


def recharge_args_for_subprocess(args: argparse.Namespace) -> List[str]:
    """
    Flatten the recharge-related args so designated_route.py can forward
    them verbatim to its lawnmower subprocess.
    """
    out: List[str] = [
        "--recharge-threshold", f"{float(args.recharge_threshold):g}",
        "--recharge-full-threshold", f"{float(args.recharge_full_threshold):g}",
        "--dashboard-ws-url", str(args.dashboard_ws_url),
    ]
    if getattr(args, "disable_auto_recharge", False):
        out.append("--disable-auto-recharge")
    if args.recharge_drones:
        out.append("--recharge-drones")
        out.extend(str(d) for d in args.recharge_drones)
    return out
