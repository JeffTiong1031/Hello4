#!/usr/bin/env bash
set -euo pipefail

PX4_ROOT="${PX4_ROOT:-/home/user/PX4-Autopilot}"
BUILD_TARGET="${BUILD_TARGET:-px4_sitl_default}"
PX4_BIN="$PX4_ROOT/build/$BUILD_TARGET/bin/px4"
PX4_ETC="$PX4_ROOT/build/$BUILD_TARGET/etc"
WORLD_INPUT="${PX4_GZ_WORLD:-disaster_zone_new.sdf}"
MODEL="${PX4_SIM_MODEL:-gz_x500}"
AUTOSTART="${PX4_SYS_AUTOSTART:-4001}"
HEADLESS="${PX4_GZ_HEADLESS:-0}"
NUM_DRONES=4
GUI_API_BACKEND="${PX4_GZ_GUI_API_BACKEND:-opengl}"
GUI_AUTO_RESTART="${PX4_GZ_GUI_AUTO_RESTART:-1}"
GUI_MAX_RESTARTS="${PX4_GZ_GUI_MAX_RESTARTS:-5}"
PX4_INTERNAL_HEADLESS="${PX4_INTERNAL_HEADLESS:-1}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
LOCAL_MODELS_DIR="$REPO_ROOT/models"
LOCAL_WORLDS_DIR="$REPO_ROOT/world"
PX4_DEFAULT_WORLDS_DIR="$PX4_ROOT/Tools/simulation/gz/worlds"

# PX4 expects world name without extension. Accept either
# `name` or `name.sdf` from PX4_GZ_WORLD.
WORLD="$WORLD_INPUT"
if [[ "$WORLD" == *.sdf ]]; then
  WORLD="${WORLD%.sdf}"
fi

# Keep generous spacing between drones to avoid clustered spawns.
# Use full 6-DOF poses and a small Z offset so models settle upright.
# Format: x,y,z,roll,pitch,yaw
POSES=(
  "2,6,0.5,0,0,0"
  "10,6,0.5,0,0,0"
  "2,14,0.5,0,0,0"
  "10,14,0.5,0,0,0"
)

# Named vehicles pre-placed in world/disaster_zone.sdf.
MODEL_NAMES=(
  "drone_nw"
  "drone_ne"
  "drone_se"
  "drone_sw"
)

check_prereqs() {
  if [[ ! -x "$PX4_BIN" ]]; then
    echo "PX4 SITL binary not found at: $PX4_BIN"
    echo "Build it first with: cd $PX4_ROOT && make $BUILD_TARGET"
    exit 1
  fi

  if ! command -v gz >/dev/null 2>&1; then
    echo "Gazebo (gz) is not installed or not in PATH."
    exit 1
  fi
}

check_gpu() {
  # Force hardware rendering path unless the host overrides it intentionally.
  export LIBGL_ALWAYS_SOFTWARE=0
  export GZ_RENDER_ENGINE="${GZ_RENDER_ENGINE:-ogre2}"

  # WSL graphics uses Mesa-on-D3D12. PRIME/NVIDIA GLX offload variables can be
  # counterproductive there and may lead to unstable GUI contexts.
  if [[ -n "${WSL_DISTRO_NAME:-}" ]] || [[ -e /dev/dxg ]]; then
    unset DRI_PRIME
    unset __NV_PRIME_RENDER_OFFLOAD
    unset __GLX_VENDOR_LIBRARY_NAME

    # Do not force a Mesa backend by default on WSL: pinning d3d12 can trigger
    # intermittent Qt/Gazebo GUI crashes on some driver stacks.
    if [[ "${PX4_GZ_WSL_FORCE_D3D12:-0}" == "1" ]]; then
      export GALLIUM_DRIVER="d3d12"
      export MESA_LOADER_DRIVER_OVERRIDE="d3d12"
      echo "WSL rendering: forcing Mesa d3d12 backend (PX4_GZ_WSL_FORCE_D3D12=1)."
    elif [[ -n "${GALLIUM_DRIVER:-}" ]] || [[ -n "${MESA_LOADER_DRIVER_OVERRIDE:-}" ]]; then
      echo "WSL rendering: ignoring pre-set Mesa driver overrides from current shell for stability."
      echo "  Unset vars: GALLIUM_DRIVER=${GALLIUM_DRIVER:-<empty>} MESA_LOADER_DRIVER_OVERRIDE=${MESA_LOADER_DRIVER_OVERRIDE:-<empty>}"
      echo "  Set PX4_GZ_WSL_FORCE_D3D12=1 if you explicitly want to force d3d12."
      unset GALLIUM_DRIVER
      unset MESA_LOADER_DRIVER_OVERRIDE
    else
      echo "WSL rendering: using Mesa auto backend selection (set PX4_GZ_WSL_FORCE_D3D12=1 to force d3d12)."
    fi
  else
    export DRI_PRIME="${DRI_PRIME:-1}"
    export __NV_PRIME_RENDER_OFFLOAD="${__NV_PRIME_RENDER_OFFLOAD:-1}"
    export __GLX_VENDOR_LIBRARY_NAME="${__GLX_VENDOR_LIBRARY_NAME:-nvidia}"
  fi

  if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; then
    echo "GPU check passed via nvidia-smi"
    return
  fi

  # WSL GPU virtualization device.
  if [[ -e /dev/dxg ]]; then
    echo "GPU check passed via /dev/dxg (WSL GPU device)"
    return
  fi

  echo "Unable to confirm GPU acceleration (no nvidia-smi and no /dev/dxg)."
  echo "Refusing to start because GPU simulation was explicitly requested."
  exit 1
}

check_renderer() {
  if ! command -v glxinfo >/dev/null 2>&1; then
    echo "glxinfo is missing. Install it to verify hardware rendering: sudo apt install mesa-utils"
    return
  fi

  renderer="$(glxinfo -B 2>/dev/null | sed -n 's/^OpenGL renderer string: //p' | head -n1 || true)"

  if [[ -z "$renderer" ]]; then
    # Fallback path for older glxinfo output.
    renderer="$(glxinfo -B 2>/dev/null | sed -n 's/^    Device: //p' | head -n1 || true)"
  fi

  echo "Detected OpenGL renderer: ${renderer:-unknown}"

  if [[ -z "$renderer" ]] || echo "$renderer" | grep -Eiq 'llvmpipe|softpipe|swrast'; then
    # On some WSL setups Mesa auto-selection lands on llvmpipe unless d3d12
    # is explicitly requested. Probe once and auto-enable only if it fixes
    # renderer selection.
    if [[ -n "${WSL_DISTRO_NAME:-}" ]] || [[ -e /dev/dxg ]]; then
      local d3d12_renderer
      d3d12_renderer="$(GALLIUM_DRIVER=d3d12 MESA_LOADER_DRIVER_OVERRIDE=d3d12 glxinfo -B 2>/dev/null | sed -n 's/^OpenGL renderer string: //p' | head -n1 || true)"
      if [[ -n "$d3d12_renderer" ]] && ! echo "$d3d12_renderer" | grep -Eiq 'llvmpipe|softpipe|swrast'; then
        export GALLIUM_DRIVER="d3d12"
        export MESA_LOADER_DRIVER_OVERRIDE="d3d12"
        echo "WSL rendering: auto-selection resolved to software; switching to d3d12 for this run."
        echo "Detected OpenGL renderer: $d3d12_renderer"
        return
      fi
    fi

    echo "Software rendering detected. Gazebo would run on CPU, not GPU."
    echo "Fix graphics stack first, then rerun this launcher."
    exit 1
  fi
}

check_world() {
  local world_file="${WORLD}.sdf"
  local chosen_worlds_dir=""

  # Search order:
  # 1) user-provided PX4_GZ_WORLDS (if set)
  # 2) repo local worlds dir
  # 3) PX4 built-in worlds dir
  if [[ -n "${PX4_GZ_WORLDS:-}" ]] && [[ -f "${PX4_GZ_WORLDS}/${world_file}" ]]; then
    chosen_worlds_dir="$PX4_GZ_WORLDS"
  elif [[ -f "${LOCAL_WORLDS_DIR}/${world_file}" ]]; then
    chosen_worlds_dir="$LOCAL_WORLDS_DIR"
  elif [[ -f "${PX4_DEFAULT_WORLDS_DIR}/${world_file}" ]]; then
    chosen_worlds_dir="$PX4_DEFAULT_WORLDS_DIR"
  fi

  if [[ -z "$chosen_worlds_dir" ]]; then
    echo "World file not found: ${world_file}"
    echo "Checked:"
    [[ -n "${PX4_GZ_WORLDS:-}" ]] && echo "  - ${PX4_GZ_WORLDS}/${world_file}"
    echo "  - ${LOCAL_WORLDS_DIR}/${world_file}"
    echo "  - ${PX4_DEFAULT_WORLDS_DIR}/${world_file}"
    exit 1
  fi

  export PX4_GZ_WORLDS="$chosen_worlds_dir"
  echo "Resolved Gazebo world: ${PX4_GZ_WORLDS}/${world_file}"
}

patch_px4_gz_env() {
  local gz_env_file="$PX4_ROOT/build/$BUILD_TARGET/rootfs/gz_env.sh"

  if [[ ! -f "$gz_env_file" ]]; then
    return
  fi

  # PX4 sources this file at runtime and can override our exported env vars.
  # Patch it so custom repo worlds are respected.
  sed -i "s|^export PX4_GZ_WORLDS=.*|export PX4_GZ_WORLDS=$PX4_GZ_WORLDS|" "$gz_env_file"
}

kill_existing_processes() {
  local pids=""

  pkill -x px4 >/dev/null 2>&1 || true
  pkill -f "gz sim" >/dev/null 2>&1 || true
  pkill -f "gz gui" >/dev/null 2>&1 || true

  for _ in $(seq 1 50); do
    if ! pgrep -x px4 >/dev/null 2>&1 && ! pgrep -f "gz sim|gz gui" >/dev/null 2>&1; then
      return
    fi
    sleep 0.2
  done

  echo "Warning: stale PX4/Gazebo processes still present after graceful cleanup. Forcing termination..."

  pids="$(pgrep -x px4 || true)"
  pids+=" $(pgrep -f 'gz sim|gz gui' || true)"
  pids="$(echo "$pids" | xargs -n1 2>/dev/null | sort -u | xargs 2>/dev/null || true)"

  if [[ -n "$pids" ]]; then
    kill -9 $pids >/dev/null 2>&1 || true
  fi

  for _ in $(seq 1 25); do
    if ! pgrep -x px4 >/dev/null 2>&1 && ! pgrep -f "gz sim|gz gui" >/dev/null 2>&1; then
      return
    fi
    sleep 0.2
  done

  echo "Error: unable to clear stale PX4/Gazebo processes."
  return 1
}

start_gz_gui() {
  if [[ "$HEADLESS" == "1" ]]; then
    echo "Headless mode enabled (PX4_GZ_HEADLESS=1), skipping Gazebo GUI."
    return
  fi

  if pgrep -f "gz sim .* -g|gz sim -g|gz gui" >/dev/null 2>&1; then
    echo "Gazebo GUI is already running."
    return
  fi

  echo "Starting Gazebo GUI client (API backend: $GUI_API_BACKEND)..."

  if [[ "$GUI_AUTO_RESTART" == "1" ]]; then
    echo "GUI auto-restart enabled (max restarts: $GUI_MAX_RESTARTS)."
    nohup bash -lc '
      restarts=0
      while true; do
        gz sim -g --render-engine-gui-api-backend "$0" >>"$1" 2>>"$2"
        code=$?
        if [[ "$code" -eq 0 ]]; then
          break
        fi
        restarts=$((restarts + 1))
        if [[ "$restarts" -gt "$3" ]]; then
          echo "[launcher] Gazebo GUI restart limit reached ($3)." >>"$2"
          break
        fi
        echo "[launcher] Gazebo GUI exited with code $code; restarting ($restarts/$3)..." >>"$2"
        sleep 2
      done
    ' "$GUI_API_BACKEND" "/home/user/godeye-drone/logs/gz_gui.out" "/home/user/godeye-drone/logs/gz_gui.err" "$GUI_MAX_RESTARTS" &
  else
    nohup gz sim -g --render-engine-gui-api-backend "$GUI_API_BACKEND" >"/home/user/godeye-drone/logs/gz_gui.out" 2>"/home/user/godeye-drone/logs/gz_gui.err" &
  fi
}

cleanup() {
  echo "Stopping PX4 and Gazebo instances..."
  kill_existing_processes
}

trap cleanup EXIT INT TERM

check_prereqs
check_gpu
check_renderer
check_world

# Make local custom models discoverable by Gazebo (`model://...` URIs).
if [[ -d "$LOCAL_MODELS_DIR" ]]; then
  export GZ_SIM_RESOURCE_PATH="$LOCAL_MODELS_DIR${GZ_SIM_RESOURCE_PATH:+:$GZ_SIM_RESOURCE_PATH}"
  export IGN_GAZEBO_RESOURCE_PATH="$LOCAL_MODELS_DIR${IGN_GAZEBO_RESOURCE_PATH:+:$IGN_GAZEBO_RESOURCE_PATH}"
  export GAZEBO_MODEL_PATH="$LOCAL_MODELS_DIR${GAZEBO_MODEL_PATH:+:$GAZEBO_MODEL_PATH}"
fi

# Make local worlds discoverable so PX4_GZ_WORLD can reference files in repo/world.
if [[ -d "$LOCAL_WORLDS_DIR" ]]; then
  export GZ_SIM_RESOURCE_PATH="$LOCAL_WORLDS_DIR${GZ_SIM_RESOURCE_PATH:+:$GZ_SIM_RESOURCE_PATH}"
  export IGN_GAZEBO_RESOURCE_PATH="$LOCAL_WORLDS_DIR${IGN_GAZEBO_RESOURCE_PATH:+:$IGN_GAZEBO_RESOURCE_PATH}"
fi

mkdir -p "$PX4_ROOT/build/$BUILD_TARGET"

patch_px4_gz_env

echo "Killing any previous PX4 SITL processes..."
kill_existing_processes

for i in $(seq 0 $((NUM_DRONES - 1))); do
  inst_dir="$PX4_ROOT/build/$BUILD_TARGET/instance_$i"
  mkdir -p "$inst_dir"

  pushd "$inst_dir" >/dev/null
  echo "Starting drone $i (MAVLink UDP port $((14540 + i)))"

  if [[ "$i" -eq 0 ]]; then
    HEADLESS="$PX4_INTERNAL_HEADLESS" PX4_SYS_AUTOSTART="$AUTOSTART" PX4_SIM_MODEL="$MODEL" PX4_GZ_WORLD="$WORLD" PX4_GZ_MODEL_NAME="${MODEL_NAMES[$i]}" \
      "$PX4_BIN" -i "$i" -d "$PX4_ETC" >"/home/user/godeye-drone/logs/px4_$i.out" 2>"/home/user/godeye-drone/logs/px4_$i.err" &
  else
    HEADLESS="$PX4_INTERNAL_HEADLESS" PX4_GZ_STANDALONE=1 PX4_SYS_AUTOSTART="$AUTOSTART" PX4_SIM_MODEL="$MODEL" PX4_GZ_WORLD="$WORLD" PX4_GZ_MODEL_NAME="${MODEL_NAMES[$i]}" \
      "$PX4_BIN" -i "$i" -d "$PX4_ETC" >"/home/user/godeye-drone/logs/px4_$i.out" 2>"/home/user/godeye-drone/logs/px4_$i.err" &
  fi

  popd >/dev/null
  sleep 2

done

start_gz_gui

echo "All 4 PX4 drones launched in Gazebo world '$WORLD'."
echo "Use scripts/arm_takeoff_20m.py to arm and takeoff all drones."

wait
