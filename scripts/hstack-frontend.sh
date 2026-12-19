#!/usr/bin/env bash
# hstack-frontend — start/stop/status wrapper for the local read-only
# daemon dashboard. The Python entry point binds 127.0.0.1 only and
# does no auth; this wrapper exists purely to background it under a
# tracked pidfile so the operator can flip it on/off without leaving
# stale processes.
#
# Usage:
#   bash scripts/hstack-frontend.sh start    # default port 8765
#   bash scripts/hstack-frontend.sh stop
#   bash scripts/hstack-frontend.sh status
#   bash scripts/hstack-frontend.sh restart
#   HSTACK_FRONTEND_PORT=9999 bash scripts/hstack-frontend.sh start
#
# State files (per port so multiple ports can coexist):
#   /tmp/loseit-frontend-<port>.pid
#   /tmp/loseit-frontend-<port>.log

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${HSTACK_FRONTEND_PORT:-8765}"
PIDFILE="/tmp/loseit-frontend-${PORT}.pid"
LOGFILE="/tmp/loseit-frontend-${PORT}.log"

_python() {
  # Prefer python3.12 (matches pyproject), fall back to python3.
  for candidate in python3.12 python3; do
    if command -v "$candidate" >/dev/null 2>&1; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  printf 'hstack-frontend: no python3.x interpreter on PATH\n' >&2
  return 1
}

_running() {
  [[ -s "$PIDFILE" ]] || return 1
  local pid
  pid="$(cat "$PIDFILE" 2>/dev/null || true)"
  [[ -n "$pid" ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  # Validate that the PID is actually OUR frontend process — not a
  # recycled PID that happens to match an unrelated process (HIGH on
  # PR #650). Check the cmdline via ``ps`` for the sentinel
  # ``hstack_frontend.py`` argv token.
  _pid_is_frontend "$pid"
}

# Returns 0 iff the given PID's argv contains our sentinel
# ``hstack_frontend.py``. Used to defend the stop / status paths from
# acting on a recycled PID that the kernel handed to an unrelated
# process after the previous frontend crashed without cleaning its
# pidfile (HIGH on PR #650). On macOS ``ps -o command=`` returns the
# full argv string; we substring-match for the sentinel rather than
# anchor-match because the python interpreter prefix can vary.
_pid_is_frontend() {
  local pid="${1:-}"
  [[ -n "$pid" && "$pid" =~ ^[0-9]+$ ]] || return 1
  local cmd
  cmd="$(ps -ww -o command= -p "$pid" 2>/dev/null || true)"
  [[ -n "$cmd" ]] || return 1
  case "$cmd" in
    # Legacy single-file dashboard
    *hstack_frontend.py*) return 0 ;;
    # New FastAPI/React dashboard at ``python -m hstack.dashboard``.
    *hstack.dashboard*) return 0 ;;
    *) return 1 ;;
  esac
}

# Wait (~2 s) for the frontend started as pid $1 to answer /healthz; 0 when it
# does and is still alive, 1 otherwise (its pidfile removed). Split out of _cmd_start.
_await_frontend_ready() {
  local pid="$1"
  # Give the server up to ~2 s to bind so callers can curl it right away.
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if ! kill -0 "$pid" 2>/dev/null || ! _pid_is_frontend "$pid"; then
      rm -f "$PIDFILE"
      printf 'hstack-frontend: process exited before /healthz became ready (pid=%s); see %s\n' "$pid" "$LOGFILE" >&2
      return 1
    fi
    if curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
      sleep 0.1
      if ! kill -0 "$pid" 2>/dev/null || ! _pid_is_frontend "$pid"; then
        rm -f "$PIDFILE"
        printf 'hstack-frontend: /healthz responded but spawned process is not alive (pid=%s); see %s\n' "$pid" "$LOGFILE" >&2
        return 1
      fi
      printf 'hstack-frontend: listening on http://127.0.0.1:%s/ (pid=%s)\n' "$PORT" "$pid"
      return 0
    fi
    sleep 0.2
  done
  printf 'hstack-frontend: started but /healthz did not respond within 2s; see %s\n' "$LOGFILE" >&2
  return 1
}

_cmd_start() {
  if _running; then
    printf 'hstack-frontend: already running (pid=%s, port=%s)\n' "$(cat "$PIDFILE")" "$PORT"
    return 0
  fi
  if curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
    rm -f "$PIDFILE"
    printf 'hstack-frontend: port %s already answers /healthz but %s is not a live frontend pidfile; refusing to report a successful start against an unknown process.\n' "$PORT" "$PIDFILE" >&2
    return 1
  fi
  local py
  py="$(_python)"
  : >"$LOGFILE"
  # hstack#686: when ``HSTACK_FRONTEND_NEW=1`` is set, launch the
  # FastAPI/React dashboard at ``python -m hstack.dashboard`` instead of
  # the legacy single-file script. The new package owns the same wire
  # contract (``/api/state``, ``/healthz``) so the wrapper's pid /
  # healthz polling below is unchanged. Default stays on the legacy
  # path until UI parity is verified in production.
  if [[ "${HSTACK_FRONTEND_NEW:-0}" == "1" ]]; then
    HSTACK_DASHBOARD_BIND_PORT="$PORT" \
      nohup "$py" -m hstack.dashboard --port "$PORT" \
      >>"$LOGFILE" 2>&1 &
  else
    HSTACK_FRONTEND_PORT="$PORT" \
      nohup "$py" "$SCRIPT_DIR/hstack_frontend.py" --port "$PORT" \
      >>"$LOGFILE" 2>&1 &
  fi
  local pid=$!
  printf '%s\n' "$pid" >"$PIDFILE"
  _await_frontend_ready "$pid"
}

_cmd_stop() {
  if ! _running; then
    printf 'hstack-frontend: not running on port %s\n' "$PORT"
    rm -f "$PIDFILE"
    return 0
  fi
  local pid
  pid="$(cat "$PIDFILE")"
  # Defense in depth: validate the PID is OUR process before killing.
  # _running already calls _pid_is_frontend, but the check is repeated
  # here so a future caller wiring around _running doesn't silently
  # SIGTERM a recycled PID.
  if ! _pid_is_frontend "$pid"; then
    printf 'hstack-frontend: stale pidfile (pid=%s is not the frontend); removing.\n' "$pid" >&2
    rm -f "$PIDFILE"
    return 0
  fi
  kill "$pid" 2>/dev/null || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PIDFILE"
      printf 'hstack-frontend: stopped (pid=%s)\n' "$pid"
      return 0
    fi
    sleep 0.2
  done
  kill -9 "$pid" 2>/dev/null || true
  rm -f "$PIDFILE"
  printf 'hstack-frontend: force-killed (pid=%s)\n' "$pid"
}

_cmd_status() {
  if _running; then
    printf 'hstack-frontend: running (pid=%s, port=%s, log=%s)\n' \
      "$(cat "$PIDFILE")" "$PORT" "$LOGFILE"
    return 0
  fi
  printf 'hstack-frontend: not running on port %s\n' "$PORT"
  return 1
}

_cmd_restart() {
  _cmd_stop || true
  _cmd_start
}

case "${1:-status}" in
  start)   _cmd_start ;;
  stop)    _cmd_stop ;;
  status)  _cmd_status ;;
  restart) _cmd_restart ;;
  *)
    printf 'usage: %s {start|stop|status|restart}\n' "$0" >&2
    exit 2
    ;;
esac
