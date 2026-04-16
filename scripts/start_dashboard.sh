#!/usr/bin/env bash
# Launch the telemetry backend and the Next.js dashboard together for
# local development. Assumes scripts/launch_4_drones_gpu.sh is already
# running (or will be started separately).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DASHBOARD_DIR="$REPO_ROOT/dashboard"
LOG_DIR="$REPO_ROOT/logs"
mkdir -p "$LOG_DIR/telemetry"

BACKEND_HOST="${DASHBOARD_BACKEND_HOST:-127.0.0.1}"
BACKEND_PORT="${DASHBOARD_BACKEND_PORT:-8765}"
FRONTEND_PORT="${DASHBOARD_FRONTEND_PORT:-3000}"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
  PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
fi

cleanup() {
  echo "Stopping dashboard processes..."
  [[ -n "${BACKEND_PID:-}" ]] && kill "$BACKEND_PID" 2>/dev/null || true
  [[ -n "${FRONTEND_PID:-}" ]] && kill "$FRONTEND_PID" 2>/dev/null || true
  for pid in "${MAVSDK_SERVER_PIDS[@]:-}"; do
    kill "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# ---------------------------------------------------------------------------
# Start one persistent mavsdk_server process per drone.
# These are owned by this script (not by the Python backend), so they survive
# dashboard reconnects and can be shared with lawnmower_search.py.
# ---------------------------------------------------------------------------
MAVSDK_SERVER_BIN="$("$PYTHON_BIN" -c \
  "import mavsdk, os; print(os.path.join(os.path.dirname(mavsdk.__file__), 'bin', 'mavsdk_server'))")"

if [[ ! -x "$MAVSDK_SERVER_BIN" ]]; then
  echo "ERROR: mavsdk_server binary not found at: $MAVSDK_SERVER_BIN"
  exit 1
fi

mkdir -p "$LOG_DIR"
MAVSDK_SERVER_PIDS=()
DRONE_NAMES=(drone_nw drone_ne drone_se drone_sw)

# Wrap each mavsdk_server in a restart loop so a PX4 heartbeat timeout
# (which causes the server to exit) doesn't leave the gRPC port dark.
# The loop sleeps 1 s between restarts so it doesn't spin-burn if PX4 is
# not yet running. The outer while-true exits cleanly when the wrapper
# process is killed by the trap at the top of this script.
_start_mavsdk_server_loop() {
  # Disable errexit inside this background wrapper. The whole point of the
  # loop is to restart mavsdk_server after any exit — if `set -e` (inherited
  # from the parent script's `set -euo pipefail`) sees a non-zero exit from
  # mavsdk_server, it will terminate this function and the wrapper dies
  # permanently, leaving that drone's gRPC/UDP ports dark until the whole
  # dashboard is restarted. That is exactly what we must NOT allow.
  set +e
  local idx="$1"
  local grpc_port="$2"
  local udp_port="$3"
  local name="$4"
  local out="$5"
  local err="$6"
  local attempt=0
  while true; do
    attempt=$((attempt + 1))
    echo "[mavsdk:${name}] starting (attempt ${attempt}) gRPC :${grpc_port} UDP :${udp_port}" >> "$out"
    "$MAVSDK_SERVER_BIN" -p "$grpc_port" "udp://:${udp_port}" \
      >>"$out" 2>>"$err"
    local rc=$?
    echo "[mavsdk:${name}] exited with status ${rc} — restarting in 1s" >> "$out"
    sleep 1
  done
}

for i in 0 1 2 3; do
  grpc_port=$((50051 + i))
  udp_port=$((14540 + i))
  echo "Starting mavsdk_server for ${DRONE_NAMES[$i]} on gRPC :${grpc_port}, UDP :${udp_port}..."
  _start_mavsdk_server_loop \
    "$i" "$grpc_port" "$udp_port" "${DRONE_NAMES[$i]}" \
    "$LOG_DIR/mavsdk_server_${i}.out" \
    "$LOG_DIR/mavsdk_server_${i}.err" &
  MAVSDK_SERVER_PIDS+=($!)
done

echo "Waiting for mavsdk_server instances to bind..."
sleep 3

echo "Starting telemetry backend on ${BACKEND_HOST}:${BACKEND_PORT}..."
"$PYTHON_BIN" "$SCRIPT_DIR/dashboard_backend.py" \
  --host "$BACKEND_HOST" \
  --port "$BACKEND_PORT" \
  >"$LOG_DIR/dashboard_backend.out" 2>"$LOG_DIR/dashboard_backend.err" &
BACKEND_PID=$!

if [[ ! -d "$DASHBOARD_DIR/node_modules" ]]; then
  echo "Installing dashboard npm dependencies (first run)..."
  (cd "$DASHBOARD_DIR" && npm install)
fi

export NEXT_PUBLIC_BACKEND_HTTP="http://${BACKEND_HOST}:${BACKEND_PORT}"
export NEXT_PUBLIC_BACKEND_WS="ws://${BACKEND_HOST}:${BACKEND_PORT}/ws/telemetry"

echo "Starting Next.js dashboard on port ${FRONTEND_PORT}..."
(cd "$DASHBOARD_DIR" && npm run dev -- -p "$FRONTEND_PORT") &
FRONTEND_PID=$!

echo ""
echo "Dashboard:  http://127.0.0.1:${FRONTEND_PORT}"
echo "Backend:    http://${BACKEND_HOST}:${BACKEND_PORT}/health"
echo "Backend logs: $LOG_DIR/dashboard_backend.{out,err}"
echo "Press Ctrl+C to stop."

wait
