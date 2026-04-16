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

pkill -x px4 || true; pkill -f "gz sim" || true; pkill -f "gz gui" || true; pkill -f dashboard_backend.py || true; pkill -f lawnmower_search.py || true || pkill -f mavsdk_se || true || sudo pkill  -f python || sudo kill 226

# Launch Gazebo + 4 PX4 SITL instances
PX4_GZ_GUI_AUTO_RESTART=0 ./scripts/launch_4_drones_gpu.sh
```

Wait until you see all four drones appear in Gazebo before continuing.

### Terminal 2 — start live dashboard

```bash
source .venv/bin/activate
./scripts/start_dashboard.sh
```

Open `http://127.0.0.1:3000`. The dashboard connects to the drones automatically.

The script starts four persistent `mavsdk_server` processes (one per drone on
gRPC ports 50051–50054) and a live telemetry backend. All four servers are
kept alive automatically, even if PX4 heartbeats stall. The lawnmower script
(Terminal 3) attaches to these servers when it starts.

### Terminal 3 — run lawnmower search

**Safe baseline (original behaviour):**
```bash
source .venv/bin/activate
python scripts/lawnmower_search.py --step 10 --speed 20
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
| drone_ne | 30 m | [62.5, 150] | [-2.5, 85] | (150, 85) | (150, 85) |
| drone_nw | 33 m | [-25, 62.5] | [-2.5, 85] | (-25, 85) | (-25, 85) |
| drone_sw | 36 m | [-25, 62.5] | [-90, -2.5] | (-25, -2.5) | (-25, -90) |
| drone_se | 39 m | [62.5, 150] | [-90, -2.5] | (150, -2.5) | (150, -90) |

**Strict boundary guarantee**: every waypoint is clamped to sector bounds and
validated with an explicit assertion before the mission begins. Any out-of-bound
waypoint aborts the mission before any drone arms.

**Mission completion**: each drone sweeps its full sector in an S-shape, then
returns to its charging hub and lands autonomously. There is no mid-mission
battery-triggered RTL.

**Battery display**: the dashboard shows a virtual battery that drains while
airborne (0.1 %/s) and charges while landed near the hub (3.0 %/s). This is
a visual indicator only — it does not affect MAVSDK flight commands, PX4
physics, or any mission decision. Drones complete their sector regardless of
the displayed battery level.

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


