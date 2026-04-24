#!/usr/bin/env bash
# Launch the telemetry backend and the Next.js dashboard together for
# local development. Assumes scripts/launch_4_drones_gpu.sh is already
# running (or will be started separately).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# Frontend selection.
#   DASHBOARD_APP_DIR — absolute or repo-relative path to the Next.js app.
#                       Default: dashboard_new (the migrated UI shell).
# The legacy `dashboard/` tree is auto-used as a fallback only when the
# configured directory is missing — that way an operator who clones an older
# branch still gets a working UI without editing this script.
DEFAULT_APP_DIR="dashboard_new"
FALLBACK_APP_DIR="dashboard"
_RAW_APP_DIR="${DASHBOARD_APP_DIR:-$DEFAULT_APP_DIR}"
case "$_RAW_APP_DIR" in
  /*) DASHBOARD_DIR="$_RAW_APP_DIR" ;;
  *)  DASHBOARD_DIR="$REPO_ROOT/$_RAW_APP_DIR" ;;
esac
if [[ ! -f "$DASHBOARD_DIR/package.json" ]]; then
  FALLBACK_PATH="$REPO_ROOT/$FALLBACK_APP_DIR"
  if [[ -f "$FALLBACK_PATH/package.json" ]]; then
    echo "WARN: $DASHBOARD_DIR has no package.json — falling back to $FALLBACK_PATH" >&2
    DASHBOARD_DIR="$FALLBACK_PATH"
  else
    echo "ERROR: no frontend found at $DASHBOARD_DIR (and fallback $FALLBACK_PATH also missing)." >&2
    echo "       Set DASHBOARD_APP_DIR to your Next.js app directory." >&2
    exit 1
  fi
fi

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

# Wrap each mavsdk_server in a restart loop with bounded exponential
# backoff and a short-window circuit breaker, so a thrashing server
# (status 134, callback-queue overload, etc.) does not spin-burn and
# starve the rest of the host while PX4 is also under load. A long
# stable uptime resets the backoff so a one-off crash after hours of
# good run still restarts quickly. The outer while-true exits cleanly
# when the wrapper process is killed by the trap at the top of the
# script.
#
# Tunables via env:
#   MAVSDK_BACKOFF_INITIAL_S   (default 1)    first sleep after an exit
#   MAVSDK_BACKOFF_MAX_S       (default 30)   cap on exponential sleep
#   MAVSDK_STABLE_RESET_S      (default 60)   uptime >= this resets backoff
#   MAVSDK_CB_WINDOW_S         (default 60)   circuit-breaker sliding window
#   MAVSDK_CB_MAX_RESTARTS     (default 5)    restarts in window to trip
#   MAVSDK_CB_COOLDOWN_S       (default 30)   cooldown when tripped
_start_mavsdk_server_loop() {
  # Disable errexit + nounset inside this background wrapper. The whole
  # point of the loop is to restart mavsdk_server after any exit — if
  # `set -e` (inherited from the parent script's `set -euo pipefail`)
  # sees a non-zero exit from mavsdk_server, it will terminate this
  # function and the wrapper dies permanently, leaving that drone's
  # gRPC/UDP ports dark until the whole dashboard is restarted. That is
  # exactly what we must NOT allow.
  set +eu
  local idx="$1"
  local grpc_port="$2"
  local udp_port="$3"
  local name="$4"
  local out="$5"
  local err="$6"

  local backoff_initial="${MAVSDK_BACKOFF_INITIAL_S:-1}"
  local backoff_max="${MAVSDK_BACKOFF_MAX_S:-30}"
  local stable_reset_s="${MAVSDK_STABLE_RESET_S:-60}"
  local cb_window_s="${MAVSDK_CB_WINDOW_S:-60}"
  local cb_max_restarts="${MAVSDK_CB_MAX_RESTARTS:-5}"
  local cb_cooldown_s="${MAVSDK_CB_COOLDOWN_S:-30}"

  local attempt=0
  local backoff="$backoff_initial"
  local window_start
  window_start=$(date +%s)
  local restarts_in_window=0

  while true; do
    attempt=$((attempt + 1))
    local start_ts
    start_ts=$(date +%s)
    echo "[mavsdk:${name}] starting (attempt ${attempt}, next_backoff=${backoff}s) gRPC :${grpc_port} UDP :${udp_port}" >> "$out"
    "$MAVSDK_SERVER_BIN" -p "$grpc_port" "udp://:${udp_port}" \
      >>"$out" 2>>"$err"
    local rc=$?
    local end_ts
    end_ts=$(date +%s)
    local uptime=$((end_ts - start_ts))

    # Reset backoff after a stable run — a single crash after hours of
    # good flight should not inherit the backoff from earlier thrashing.
    if [[ "$uptime" -ge "$stable_reset_s" ]]; then
      echo "[mavsdk:${name}] stable uptime=${uptime}s — resetting backoff and circuit-breaker window" >> "$out"
      backoff="$backoff_initial"
      window_start="$end_ts"
      restarts_in_window=0
    fi

    # Sliding window counter for the circuit breaker.
    local window_elapsed=$((end_ts - window_start))
    if [[ "$window_elapsed" -ge "$cb_window_s" ]]; then
      window_start="$end_ts"
      restarts_in_window=0
      window_elapsed=0
    fi
    restarts_in_window=$((restarts_in_window + 1))

    # Circuit breaker: too many restarts in the window → cool down to
    # avoid thrash (which otherwise amplifies callback-queue pressure on
    # the surviving servers).
    if [[ "$restarts_in_window" -ge "$cb_max_restarts" ]]; then
      echo "[mavsdk:${name}] circuit-breaker OPEN: ${restarts_in_window} restarts within ${window_elapsed}s — cooling down ${cb_cooldown_s}s before retry" >> "$out"
      sleep "$cb_cooldown_s"
      backoff="$backoff_initial"
      window_start=$(date +%s)
      restarts_in_window=0
      continue
    fi

    echo "[mavsdk:${name}] exited with status ${rc} after ${uptime}s — restarting in ${backoff}s (restarts_in_window=${restarts_in_window}/${cb_max_restarts})" >> "$out"
    sleep "$backoff"

    # Exponential backoff with cap.
    backoff=$((backoff * 2))
    if [[ "$backoff" -gt "$backoff_max" ]]; then
      backoff="$backoff_max"
    fi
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

# If the caller set SKIP_LAWNMOWER in the environment, propagate it to the
# client as NEXT_PUBLIC_SKIP_LAWNMOWER so the dashboard can start with the
# scan-cover disabled (useful for `designated_route --skip-lawnmower`).
if [[ -n "${SKIP_LAWNMOWER:-}" ]]; then
  export NEXT_PUBLIC_SKIP_LAWNMOWER="${SKIP_LAWNMOWER}"
fi

echo "Starting Next.js dashboard on port ${FRONTEND_PORT}..."
(cd "$DASHBOARD_DIR" && npm run dev -- -p "$FRONTEND_PORT") &
FRONTEND_PID=$!

echo ""
echo "── dashboard startup summary ──────────────────────────────────"
echo "  Frontend dir : $DASHBOARD_DIR"
echo "  Frontend URL : http://127.0.0.1:${FRONTEND_PORT}/simulation"
echo "  Backend HTTP : http://${BACKEND_HOST}:${BACKEND_PORT}/health"
echo "  Backend WS   : ws://${BACKEND_HOST}:${BACKEND_PORT}/ws/telemetry"
echo "  mavsdk gRPC  : :50051-50054 (drone_nw/ne/se/sw)"
echo "  Backend logs : $LOG_DIR/dashboard_backend.{out,err}"
echo "  mavsdk logs  : $LOG_DIR/mavsdk_server_*.out"
echo "───────────────────────────────────────────────────────────────"
echo "Press Ctrl+C to stop."

wait
