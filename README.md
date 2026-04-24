# godeye-drone

4-drone PX4 SITL + Gazebo setup with lawnmower search pattern and live 2D dashboard.

## What this repo does

- Launches 4 PX4 SITL drones in Gazebo (`gz_x500`).
- Coordinates a simultaneous S-shaped lawnmower search across four assigned sectors.
- Streams live telemetry to a 2D dashboard at `http://127.0.0.1:3000`.
- Enforces a minimum safe altitude (30 m) above the tallest building (24.5 m).

## Prerequisites

- Ubuntu/WSL with Gazebo (`gz`) available in PATH.
- PX4 source tree at `/home/user/PX4-Autopilot` with `px4_sitl_default` built.
- Python 3.10+.
- Node.js 18+ (for the Next.js dashboard).

## One-time setup

```bash
cd /home/user/godeye-drone
chmod +x scripts/launch_4_drones_gpu.sh scripts/start_dashboard.sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Launch sequence

Open four terminals in `/home/user/godeye-drone`.

### Terminal 1 — kill stale processes, then start simulator

```bash
# Clean up any running instances
pkill -x px4 || true
pkill -f "gz sim" || true
pkill -f "gz gui" || true
pkill -f dashboard_backend.py || true
pkill -f lawnmower_search.py || true

pkill -x px4 || true; pkill -f "gz sim" || true; pkill -f "gz gui" || true; pkill -f dashboard_backend.py || true; pkill -f lawnmower_search.py || true || pkill -f mavsdk_se || true || sudo pkill  -f python || sudo kill 226 || pkill -f "scripts/start_dashboard.sh" || true || pkill -f "scripts/dashboard_backend.py" || true || pkill -f "mavsdk_server" || true || pkill -f "next dev" || true || pkill -f "npm run dev -- -p 3000" || true

# Launch Gazebo + 4 PX4 SITL instances
PX4_GZ_GUI_AUTO_RESTART=0 ./scripts/launch_4_drones_gpu.sh
```

Wait until you see all four drones appear in Gazebo before continuing.

### Terminal 2 - start dashboard_new
cd /home/user/godeye-drone/dashboard_new && npm run build && npm start

### Terminal 3 — start live dashboard

```bash
source .venv/bin/activate
./scripts/start_dashboard.sh
```

### Map Scacnning + Thermal Scan

```bash
source .venv/bin/activate
python scripts/lawnmower_search.py --step 14 --speed 28 --motion-profile fast --takeoff-duration-s 5.5 --takeoff-min-speed 3.5 --takeoff-max-speed 12.0 --rtl-descend-speed 2.8 --land-speed 1.2 --launch-stagger-s 0.08
```

### BioRadar Scan

```bash
source .venv/bin/activate
python scripts/designated_route.py --skip-lawnmower
python scripts/designated_route_failover.py --skip-lawnmower
```

Open `http://127.0.0.1:3000/simulation`. The dashboard connects to the drones
automatically and renders the four hubs at their real spawn coordinates
(drone_nw=-35,85 · drone_ne=150,85 · drone_se=150,-100 · drone_sw=-35,-100)
even before the first telemetry frame arrives.

The script defaults to the migrated Next.js shell at `dashboard_new/` and
falls back to the legacy `dashboard/` only if `dashboard_new/package.json`
is missing. Override the frontend directory if you need to A/B test:

```bash
DASHBOARD_APP_DIR=dashboard ./scripts/start_dashboard.sh           # legacy UI
DASHBOARD_APP_DIR=/abs/path/to/app ./scripts/start_dashboard.sh    # absolute
```

The startup summary printed at the end of `start_dashboard.sh` lists the
frontend directory, frontend URL, backend HTTP/WS endpoints, mavsdk_server
gRPC ports, and the log file paths — share it verbatim when reporting
"dashboard didn't come up" issues.

The script starts four persistent `mavsdk_server` processes (one per drone on
gRPC ports 50051–50054) and a live telemetry backend. All four servers are
kept alive automatically, even if PX4 heartbeats stall. The lawnmower script
(Terminal 3) attaches to these servers when it starts.

**Telemetry debug overlay.** Set `NEXT_PUBLIC_TELEMETRY_DEBUG=1` before
`npm run dev` (or before `./scripts/start_dashboard.sh`) to make the
telemetry hook log every reconnect, every malformed frame (first 5),
and the WebSocket URL it resolved. The first valid fleet frame is always
logged regardless of the flag, so you can confirm the feed is flowing
without enabling debug mode.

### Terminal 3 — run lawnmower search

**Safe baseline (original behaviour):**
```bash
source .venv/bin/activate
python scripts/lawnmower_search.py
```

**Faster alternatives with tuned motion profile:**
```bash
# Balanced — ~30-40% shorter mission, conservative envelope (recommended)
python scripts/lawnmower_search.py --step 12 --speed 24 --motion-profile balanced

# Fast — aggressive pacing for experienced users
python scripts/lawnmower_search.py --step 14 --speed 28 --motion-profile fast
```

The script validates all waypoints against strict sector boundaries, then arms
all four drones concurrently (with a small stagger), takes each to its assigned
altitude, waits for a synchronization barrier so all drones begin sweeping at
the same time, and after completing the sector sweep each drone returns to its
charging hub and lands. Watch the flight live in the dashboard.

Each drone uses an individual altitude (see Sector assignments below). The
`--altitude` flag is not used — altitude is determined by the sector profile.

At startup, the script logs the effective motion profile and mission parameters
so you can verify the tuning took effect:
```
motion config: profile=safe tko_dur=10.00 tko_spd=[2.00..8.00] alt_ready=0.92 stagger=0.30 arr_r=4.0 xy_vel_max=None xy_cruise=None acc_hor=None descend=None land=None
mission speed (--speed): 20.00 m/s   step: 10.00 m
```

> **Note:** start the dashboard (Terminal 2) before the lawnmower script so the
> `mavsdk_server` processes are already running. The lawnmower attaches to them
> instead of creating conflicting UDP connections. If you run the lawnmower
> without the dashboard, it now waits for dashboard servers and fails safely
> by default. To explicitly allow standalone servers (non-dashboard runs), use:
>
> `python scripts/lawnmower_search.py --allow-standalone-fallback ...`
>
> **MAVSDK server contention guard:** if the script detects that both the
> dashboard gRPC ports (50051-50054) **and** the standalone fallback ports
> (50061-50064) are bound at mission start, it refuses to run. Running two
> `mavsdk_server` instances that share the same PX4 MAVLink UDP endpoint
> caused the drone_sw "Socket closed / UNAVAILABLE" arm loop seen in prior
> runs. Kill stale standalone servers with `pkill -f mavsdk_server` and
> retry. While the dashboard is active, standalone fallback is disabled
> for individual drones even if their gRPC port is mid-restart — the
> script extends its port-probe budget instead.
>
> **Deterministic pre-ready behaviour:** if any selected drone fails
> before the takeoff barrier (connection error, arm failure, etc.), the
> whole mission is aborted. Drones already airborne return to their hub
> and land safely. No drone silently continues while another is stuck.
> Per-drone pre-ready failure reasons are logged in the mission summary
> with their stage (`connect`, `wait_connected`, `arm_takeoff`, …).

If the script appears stuck and drones do not move, fully restart all processes
before retrying:

```bash
pkill -x px4 || true
pkill -f "gz sim" || true
pkill -f "gz gui" || true
pkill -f dashboard_backend.py || true
pkill -f lawnmower_search.py || true
```

Then re-run Terminal 1.

### Terminal 4 — (optional) manual arm/takeoff only

Skip this if you are using the lawnmower script — it arms and takes off by itself.

```bash
source .venv/bin/activate
python scripts/arm_takeoff_20m.py --altitude 30 --drones drone_nw drone_ne drone_se drone_sw
```

## Lawnmower search options

| Flag | Default | Description |
|------|---------|-------------|
| `--step` | `10` | Y-axis step distance between passes in metres. |
| `--speed` | `20` | Maximum horizontal speed in m/s. |
| `--drones` | all four | Space-separated subset, e.g. `--drones drone_ne drone_se`. |
| `--allow-standalone-fallback` | off | Allow spawning standalone MAVSDK servers (50061-50064) when dashboard servers are absent. |
| `--preflight-only` | off | Validate all waypoints against sector boundaries and print a pass/fail summary, then exit without flying. |
| `--motion-profile` | `safe` | Pacing preset: `safe` / `balanced` / `fast`. See **Mission Speed Tuning** below. |
| `--takeoff-duration-s` | profile | Target seconds to climb to full altitude (overrides profile). |
| `--takeoff-min-speed` | profile | Floor for `MPC_TKO_SPEED` in m/s. |
| `--takeoff-max-speed` | profile | Ceiling for `MPC_TKO_SPEED` in m/s. |
| `--altitude-ready-fraction` | profile | Fraction of target altitude required to leave takeoff (0..1). |
| `--launch-stagger-s` | profile | Per-drone arm offset in seconds (downwash spacing). |
| `--arrival-radius-m` | profile | Waypoint arrival tolerance in metres. |
| `--rtl-descend-speed` | profile | `MPC_Z_VEL_MAX_DN` descent ceiling in m/s. |
| `--land-speed` | profile | `MPC_LAND_SPEED` final touchdown speed in m/s. |
| `--xy-vel-max` | profile | `MPC_XY_VEL_MAX` horizontal velocity ceiling in m/s. |
| `--xy-cruise` | profile | `MPC_XY_CRUISE` cruise speed in m/s (overrides `--speed` when set). |
| `--xy-acc-hor` | profile | `MPC_ACC_HOR` horizontal acceleration in m/s². |
| `--recharge-threshold` | `20` | Dashboard battery % at or below which an eligible drone RTLs to recharge. |
| `--recharge-full-threshold` | `100` | Battery % required before the drone re-arms and resumes its saved waypoint. |
| `--recharge-drones` | `drone_nw drone_ne drone_se` | Drones eligible for auto-recharge (drone_sw is excluded by default). |
| `--disable-auto-recharge` | off | Disable the auto-recharge cycle entirely; revert to pre-recharge behaviour. |
| `--dashboard-ws-url` | `ws://127.0.0.1:8765/ws/telemetry` | Telemetry WebSocket URL used as the battery source. |

## MAVSDK stability — operator notes

**Reconnect is recovery, not zero-gap control.** The scripts auto-reconnect on
transient gRPC errors (`Socket closed` / `UNAVAILABLE`), but any reconnect
means a brief window where setpoints are not being delivered. Treat reconnects
as *incident indicators*, not normal operation — a run with repeated
reconnects should be investigated (see `logs/mavsdk_server_*.out`), not
dismissed as self-healing.

**Recommended stable run:**

```bash
python scripts/designated_route.py --skip-lawnmower
```

**Pre-arm MAVSDK stability gate.** Before any drone arms, `designated_route.py`
now waits for every selected drone's dashboard gRPC port (50051-50054) to
stay continuously reachable for `--require-stable-mavsdk-s` seconds
(default 10). If a port flaps during that window the timer resets; if
stability is not achieved within the overall budget the run fails fast
with an actionable message instead of limping into arm-time gRPC loops.
Disable with `--require-stable-mavsdk-s 0` (not recommended).

**Restart backoff + circuit breaker in `start_dashboard.sh`.** Each per-drone
`mavsdk_server` wrapper now restarts with bounded exponential backoff
(1s → 30s cap) instead of a fixed 1s loop, and trips a short cooldown
(30s default) if it racks up 5 restarts inside a 60s window. A server
that stays up for ≥60s resets its backoff and circuit-breaker counter,
so a one-off crash after hours of good flight still recovers quickly.
Tunables: `MAVSDK_BACKOFF_INITIAL_S`, `MAVSDK_BACKOFF_MAX_S`,
`MAVSDK_STABLE_RESET_S`, `MAVSDK_CB_WINDOW_S`, `MAVSDK_CB_MAX_RESTARTS`,
`MAVSDK_CB_COOLDOWN_S`.

## Auto-recharge

`lawnmower_search.py` and `designated_route.py` both subscribe to the
dashboard telemetry WebSocket. When an eligible drone's displayed battery
drops to `--recharge-threshold` (default 20 %), the script:

1. Saves the current waypoint index and NED position.
2. Stops offboard and issues PX4 RTL; PX4 lands on the charging hub.
3. Polls the dashboard WS until battery ≥ `--recharge-full-threshold`.
4. Re-arms and takes off to the drone's cruise altitude.
5. Flies back to the saved NED position.
6. Resumes the mission from the saved waypoint. Multiple cycles per drone
   are supported.

`drone_sw` is **not** eligible by default — it flies its sector/route to
completion regardless of battery. To include it, pass
`--recharge-drones drone_nw drone_ne drone_se drone_sw`. To disable the
feature entirely, pass `--disable-auto-recharge`.

If auto-recharge is enabled and the dashboard WebSocket is unreachable
within 10 s of mission start, the script fails fast with a clear error
*before arming any drone*.

Sample commands:

```bash
# Lawnmower with default auto-recharge (drone_sw excluded)
python scripts/lawnmower_search.py --step 10 --speed 20

# Lawnmower with an aggressive trigger (fast functional test)
python scripts/lawnmower_search.py --recharge-threshold 95 --recharge-full-threshold 96

# Designated route, full mode (lawnmower first) with recharge forwarded
# to the lawnmower subprocess automatically.
python scripts/designated_route.py --recharge-threshold 95 --recharge-full-threshold 96

# Designated route only (skip lawnmower) with auto-recharge
python scripts/designated_route.py --skip-lawnmower \
    --recharge-threshold 95 --recharge-full-threshold 96

# Include drone_sw as well
python scripts/lawnmower_search.py \
    --recharge-drones drone_nw drone_ne drone_se drone_sw

# Explicitly disable the cycle
python scripts/lawnmower_search.py --disable-auto-recharge
```

## Mission Speed Tuning

The lawnmower script exposes a `--motion-profile` preset plus per-field
overrides so you can shorten mission time without editing code. All PX4
parameter writes are best-effort — a firmware build that rejects a param
logs a warning and the mission continues.

| Field | `safe` (default) | `balanced` | `fast` |
|-------|------------------|------------|--------|
| `takeoff-duration-s` | 10.0 | 7.0 | 5.5 |
| `takeoff-min-speed` | 2.0 | 2.5 | 3.5 |
| `takeoff-max-speed` | 8.0 | 10.0 | 12.0 |
| `altitude-ready-fraction` | 0.92 | 0.90 | 0.88 |
| `launch-stagger-s` | 0.30 | 0.12 | 0.08 |
| `arrival-radius-m` | 4.0 | 5.0 | 6.0 |
| `xy-vel-max` (MPC_XY_VEL_MAX) | PX4 default | 20.0 | 28.0 |
| `xy-acc-hor` (MPC_ACC_HOR) | PX4 default | 4.0 | 5.0 |
| `rtl-descend-speed` (MPC_Z_VEL_MAX_DN) | PX4 default | 2.2 | 2.8 |
| `land-speed` (MPC_LAND_SPEED) | PX4 default | 1.0 | 1.2 |

Safe starting commands:

```bash
# Original behaviour — unchanged
python scripts/lawnmower_search.py --step 10 --speed 20

# Balanced: ~30-40% shorter mission, conservative envelope (recommended daily use)
python scripts/lawnmower_search.py --step 12 --speed 24 --motion-profile balanced

# Fast: aggressive pacing, verify in sim first
python scripts/lawnmower_search.py --step 14 --speed 28 --motion-profile fast
```

**Tradeoff with `--step`**: a larger Y-axis stepover covers the sector with
fewer sweep passes (faster), but leaves less sensor overlap between passes.
`--step 14` still covers every sector fully with the current sector sizes;
go wider only if your sensor footprint can tolerate the gap.

**Override individual fields** on top of any profile, e.g.:

```bash
# Balanced, but arrive more precisely at each waypoint
python scripts/lawnmower_search.py --motion-profile balanced --arrival-radius-m 4.0

# Fast cruise, safer touchdown
python scripts/lawnmower_search.py --motion-profile fast --land-speed 0.8 --rtl-descend-speed 2.0
```

At mission start the script logs the effective motion profile
(`motion config: profile=... tko_dur=... arr_r=... xy_vel_max=... ...`)
so you can verify the tuning actually took effect.

> **Altitude**: each drone has an individually assigned flight altitude encoded
> in its sector profile. There is no global `--altitude` flag. Assignments:
> drone\_ne=30 m, drone\_nw=33 m, drone\_sw=36 m, drone\_se=39 m. All altitudes
> clear the tallest building (24.5 m) with adequate margin.

## Sector assignments

| Drone | Altitude | X range | Y range | Start corner | Hub (landing pad) |
|-------|----------|---------|---------|--------------|-------------------|
| drone_ne | 30 m | [57.5, 150] | [-7.5, 85] | (150, 85) | (150, 85) |
| drone_nw | 33 m | [-35, 57.5] | [-7.5, 85] | (-35, 85) | (-35, 85) |
| drone_sw | 36 m | [-35, 57.5] | [-100, -7.5] | (-35, -7.5) | (-35, -100) |
| drone_se | 39 m | [57.5, 150] | [-100, -7.5] | (150, -7.5) | (150, -100) |

**Strict boundary guarantee**: every waypoint is clamped to sector bounds and
validated with an explicit assertion before the mission begins. Any out-of-bound
waypoint aborts the mission before any drone arms.

**Mission completion**: each drone sweeps its full sector in an S-shape, then
returns to its charging hub and lands autonomously. An eligible drone
(default: drone_nw, drone_ne, drone_se) will perform one or more mid-mission
RTL/charge/resume cycles if its dashboard battery drops to
`--recharge-threshold`. drone_sw is excluded by default and runs to
completion. See **Auto-recharge** above.

**Battery display and mission control**: the dashboard shows a virtual
battery that drains while airborne (0.1 %/s) and charges near the hub
(3.0 %/s). This battery still does not affect MAVSDK or Gazebo physics,
but both mission scripts now act on it when auto-recharge is enabled —
reading it over the `/ws/telemetry` WebSocket and triggering an RTL /
charge / resume cycle per the `--recharge-*` flags. Pass
`--disable-auto-recharge` for the pre-recharge behaviour (battery is
display-only, drones always complete their full mission).

## GUI stability / long-run tuning

The dashboard backend and mission scripts share a small set of load-shaping
environment variables. Defaults are tuned to keep the Gazebo GUI responsive
for the full baseline run (`python lawnmower_search.py --step 10 --speed 20`)
on WSL+PX4 SITL by cutting MAVSDK callback pressure.

| Env var | Default | Where | What it does |
|---------|---------|-------|--------------|
| `DASHBOARD_STREAM_HZ` | `8` | `dashboard_backend.py` | WebSocket broadcast rate (was 20). Lower = less JSON + WS pressure. |
| `DASHBOARD_STALE_AFTER_S` | `1.5` | `dashboard_backend.py` | Seconds before a MAVSDK sample is marked stale in UI source-picker. |
| `DASHBOARD_TELEMETRY_POSITION_HZ` | `5` | `dashboard_backend.py` | MAVSDK `position_velocity_ned` stream rate. |
| `DASHBOARD_TELEMETRY_ATTITUDE_HZ` | `5` | `dashboard_backend.py` | MAVSDK `attitude_euler` stream rate. |
| `DASHBOARD_TELEMETRY_IN_AIR_HZ` | `1` | `dashboard_backend.py` | MAVSDK `in_air` stream rate. |
| `DASHBOARD_TELEMETRY_BATTERY_HZ` | `1` | `dashboard_backend.py` | MAVSDK `battery` stream rate. |
| `DASHBOARD_TELEMETRY_JSONL` | `1` | `dashboard_backend.py` | Set to `0` to disable per-frame JSONL logging during long stress/soak runs. |
| `MISSION_OFFBOARD_KEEPALIVE_HZ` | `2` | `lawnmower_search.py`, `designated_route.py` | Offboard setpoint resend rate (was 5). PX4's offboard timeout is ~500 ms, so 2 Hz stays safe while cutting 60% of the keepalive gRPC load. |

Raise `DASHBOARD_STREAM_HZ` / telemetry rates if you have headroom and want
smoother UI motion. The dashboard prints the active values once on startup:

```
[dashboard] stream_hz=8.0 stale_after_s=1.50 pos_hz=5.0 att_hz=5.0 in_air_hz=1.0 bat_hz=1.0 jsonl=on
```

Both mission scripts log their effective keepalive rate too:

```
offboard keepalive: 2.00 Hz (env MISSION_OFFBOARD_KEEPALIVE_HZ)
```

Why these defaults: on WSL, 4 drones × 4 MAVSDK streams at PX4's default
high rates plus a 20 Hz broadcast loop previously saturated mavsdk_server's
callback queue during long missions (visible in
`logs/mavsdk_server_*.out` as `User callback queue too slow`). Saturation
led to `mavsdk_server` exiting with status 134 and a restart loop, which
the Gazebo GUI felt as the extended lag / not-responding regression.

## Notes

- MAVLink UDP ports: drone_nw=14540, drone_ne=14541, drone_se=14542, drone_sw=14543.
- MAVSDK gRPC server ports (dashboard): 50051–50054. Lawnmower attaches to these when dashboard is running.
- Logs: `/home/user/godeye-drone/logs/` — PX4 per-instance, Gazebo GUI, dashboard backend, telemetry JSONL.
- Default world: `disaster_zone_new.sdf`. Override with `PX4_GZ_WORLD=<name>`.
- Launcher auto-resolves world files from: `PX4_GZ_WORLDS` env → `world/` → PX4 built-in worlds.
- Set `PX4_GZ_HEADLESS=1` to skip the Gazebo GUI window.
- Stop simulation with `Ctrl+C` in Terminal 1.

### GUI stability knobs (non-headless)

```bash
# Keep GUI, force OpenGL backend explicitly (default)
PX4_GZ_GUI_API_BACKEND=opengl ./scripts/launch_4_drones_gpu.sh

# Disable GUI auto-restart if you want manual control
PX4_GZ_GUI_AUTO_RESTART=0 ./scripts/launch_4_drones_gpu.sh

# Increase GUI restart budget
PX4_GZ_GUI_MAX_RESTARTS=10 ./scripts/launch_4_drones_gpu.sh
```

## Live 2D Dashboard

Telemetry is pulled from MAVSDK at 20 Hz and streamed to the browser over WebSocket.
A Gazebo `dynamic_pose/info` fallback fills in when MAVSDK goes stale.
All frames are logged to JSONL for replay.

Ports:
- Backend: `127.0.0.1:8765` (`/health`, `/map-data`, `/ws/telemetry`)
- Frontend: `127.0.0.1:3000`

Replay: load any `logs/telemetry/telemetry_*.jsonl` file with the **load log** control, then switch to **replay** for play/pause/seek.

Troubleshooting:
- Backend logs: `logs/dashboard_backend.out` / `.err`
- Status stays `stale`: PX4 SITL must be running and drones must have armed at least once (arms the EKF origin).
- Gazebo fallback disabled: ensure `gz` is on PATH and `DASHBOARD_WORLD_NAME` matches the world (default: `disaster_zone_new`).

## Exact GUI Top-View Capture (viewport only)

This captures the current Gazebo GUI camera exactly as shown on screen,
including in-viewport overlays, but crops to the 3D viewport area.

```bash
cd /home/user/godeye-drone
python3 scripts/capture_gazebo_viewport.py \
	--output world/gui_top_view.png \
	--width 1920 --height 1080 \
	--print-geometry \
	> logs/capture_map.out 2> logs/capture_map.err
```

- Output image: `/home/user/godeye-drone/world/gui_top_view.png`
- Capture logs: `/home/user/godeye-drone/logs/capture_map.out` and `/home/user/godeye-drone/logs/capture_map.err`
- Default viewport crop offsets are in `/home/user/godeye-drone/scripts/gazebo_viewport_config.json`

If viewport crop is slightly off on your machine, calibrate manually:

```bash
python3 scripts/capture_gazebo_viewport.py \
	--viewport-offsets 0,72,0,0 \
	--output world/gui_top_view.png \
	--print-geometry
```

If `ffmpeg` gives black frames on WSL, force ImageMagick backend:

```bash
python3 scripts/capture_gazebo_viewport.py \
	--backend import \
	--output world/gui_top_view.png \
	--print-geometry
```

Or set absolute capture rectangle (x,y,width,height):

```bash
python3 scripts/capture_gazebo_viewport.py \
	--viewport-bbox 100,120,1600,900 \
	--output world/gui_top_view.png
```

## GPU verification

Before launching, verify your renderer is not software:

```bash
glxinfo -B | grep -E "OpenGL renderer string|Device"
```

If you see `llvmpipe`, `softpipe`, or `swrast`, Gazebo is not using GPU yet.

## WSL troubleshooting (if renderer is software)

1. Make sure the latest NVIDIA Windows driver is installed (with WSL support).
2. In WSL, install graphics tools:

```bash
sudo apt update
sudo apt install -y mesa-utils
```

3. Confirm WSL GPU device exists:

```bash
ls -l /dev/dxg
```

4. If needed, force Mesa to use the WSL GPU backend for a single launch only:

```bash
PX4_GZ_WSL_FORCE_D3D12=1 ./scripts/launch_4_drones_gpu.sh
```

Avoid permanently exporting `GALLIUM_DRIVER` or `MESA_LOADER_DRIVER_OVERRIDE`
in your shell profile unless you absolutely need it, because pinned d3d12 can
cause Gazebo GUI OpenGL context failures on some WSL driver stacks.

The launcher defaults to Mesa auto-selection on WSL for better GUI stability.

5. Re-check renderer:

```bash
glxinfo -B | grep -E "OpenGL renderer string|Device|Accelerated"
```

Expected output should include `D3D12 (NVIDIA ...)` and `Accelerated: yes`.

6. Restart WSL from Windows PowerShell:

```powershell
wsl --shutdown
```

Then reopen Ubuntu and rerun the launch script.


