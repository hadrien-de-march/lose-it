#!/usr/bin/env bash
# Start/stop/status/restart manager for ``gh_cache_proxy.py``.
#
# Subcommands: start | stop | status | restart | stats | flush
#
# State per-repo (keyed by sha1(repo) first 12 hex chars, mirroring
# the worktree-claim convention):
#   ${TMPDIR:-/tmp}/hstack-gh-cache-<repo-key>.sock   Unix socket
#   ${TMPDIR:-/tmp}/hstack-gh-cache-<repo-key>.pid    daemon PID
#   ${TMPDIR:-/tmp}/hstack-gh-cache-<repo-key>.log    stdout+stderr
#
# Why one daemon per checkout: a single operator typically runs
# concurrent worktrees per repo but only one Anthropic/OpenAI/GitHub
# token bucket. Keying the socket on the repo path keeps siblings
# (worktree slots) sharing the same daemon while preventing two
# distinct repos from collapsing their caches onto each other.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  cat <<USAGE >&2
gh-cache-daemon.sh — manage the local gh API cache proxy.

Usage:
  gh-cache-daemon.sh start [--repo PATH] [--socket PATH] [--verbose]
  gh-cache-daemon.sh stop
  gh-cache-daemon.sh status
  gh-cache-daemon.sh restart
  gh-cache-daemon.sh stats
  gh-cache-daemon.sh flush [glob]

Environment:
  HSTACK_GH_CACHE_SOCK   override the auto-derived Unix socket path.
  HSTACK_REPO etc.       used to derive the per-repo socket key.

State files (per-repo, under \$TMPDIR or /tmp):
  hstack-gh-cache-<repo-key>.sock     Unix socket
  hstack-gh-cache-<repo-key>.pid      daemon PID
  hstack-gh-cache-<repo-key>.log      daemon stdout+stderr
USAGE
}

if [[ $# -lt 1 ]]; then
  usage
  exit 2
fi

CMD="$1"; shift

REPO_OVERRIDE=""
SOCKET_OVERRIDE="${HSTACK_GH_CACHE_SOCK:-}"
VERBOSE=""

while (($#)); do
  case "$1" in
    --repo)
      REPO_OVERRIDE="$2"; shift 2;;
    --socket)
      SOCKET_OVERRIDE="$2"; shift 2;;
    --verbose)
      VERBOSE="--verbose"; shift;;
    --)
      shift; break;;
    *)
      break;;
  esac
done

# Resolve REPO + socket path consistently with the daemon and the
# ``gh-cached`` wrapper. ``HSTACK_REPO`` is exported alongside QTP /
# KLLM / DS in the shell snapshot, so a fixed-order first-match
# would resolve a QTP daemon onto the HSTACK socket (round-5
# review HIGH). Match by PWD-prefix first, then fall back to
# longest-match env var.
#
# The candidates are every exported ``<PREFIX>_REPO`` holding an absolute
# path, never a fixed list of names (hstack#1675). A fixed list both goes
# stale as peers are added and is rewritten by ``hstack sync``, which maps
# each donor prefix onto the consumer one: in a TVM render two list entries
# became ``TVM_REPO`` and a peer silently dropped out. ``HSTACK_REPO`` comes
# first, the rest in byte order; ``gh_cache_proxy.py`` and ``gh-cached``
# enumerate the same way so all three key on one socket.
_repo_env_vars() {
  # Scoped here so the regex below is matched in byte (C) order.
  local LC_ALL=C
  local name
  if [[ "${HSTACK_REPO-}" == /* ]]; then
    printf '%s\n' HSTACK_REPO
  fi
  while IFS= read -r name; do
    [[ "$name" != HSTACK_REPO && "$name" =~ ^[A-Z][A-Z0-9_]*_REPO$ ]] || continue
    [[ "${!name-}" == /* ]] || continue
    printf '%s\n' "$name"
  done < <(compgen -e | LC_ALL=C sort)
}

# shellcheck source=gh-cache-repo.sh
source "$SCRIPT_DIR/gh-cache-repo.sh"

_resolve_repo() {
  if [[ -n "$REPO_OVERRIDE" ]]; then
    printf '%s' "$REPO_OVERRIDE"
    return 0
  fi
  local repo candidates var
  candidates="$(_repo_env_vars)"
  repo="$(_repo_from_env_vars "$candidates")"
  if [[ -z "$repo" ]]; then
    repo="$(_repo_from_hstack_yaml)" || return 1
  fi
  if [[ -z "$repo" ]]; then
    for var in $candidates; do
      if [[ -n "${!var-}" ]]; then
        repo="${!var}"
        break
      fi
    done
  fi
  printf '%s' "${repo:-$PWD}"
}

_repo_digest() {
  local repo="$1"
  if command -v shasum >/dev/null 2>&1; then
    printf '%s' "$repo" | shasum | awk '{print substr($1, 1, 12)}'
  else
    printf '%s' "$repo" | python3 -c 'import hashlib,sys; print(hashlib.sha1(sys.stdin.buffer.read(), usedforsecurity=False).hexdigest()[:12])'
  fi
}

if ! REPO="$(_resolve_repo)"; then
  exit 1
fi
DIGEST="$(_repo_digest "$REPO")"
TMPDIR_RESOLVED="${TMPDIR:-/tmp}"
TMPDIR_RESOLVED="${TMPDIR_RESOLVED%/}"

if [[ -n "$SOCKET_OVERRIDE" ]]; then
  SOCKET_PATH="$SOCKET_OVERRIDE"
else
  SOCKET_PATH="${TMPDIR_RESOLVED}/hstack-gh-cache-${DIGEST}.sock"
fi

PID_FILE="${TMPDIR_RESOLVED}/hstack-gh-cache-${DIGEST}.pid"
LOG_FILE="${TMPDIR_RESOLVED}/hstack-gh-cache-${DIGEST}.log"

DAEMON_SCRIPT="${SCRIPT_DIR}/gh_cache_proxy.py"
if [[ ! -f "$DAEMON_SCRIPT" ]]; then
  echo "gh-cache-daemon: daemon script not found at $DAEMON_SCRIPT" >&2
  exit 1
fi

# Resolve a Python 3.12+ interpreter. The daemon uses the
# ``type Alias = ...`` syntax (PEP 695, 3.12+); a plain ``python3``
# that resolves to 3.11 or older (Apple's system Python is 3.9.6)
# would fail to import the module with a SyntaxError, leaving the
# daemon dead at startup. Mirrors the pattern in
# ``_pick_codex_pr_python.sh``.
_pick_python() {
  if [[ -n "${HSTACK_GH_CACHE_PYTHON:-}" ]] \
    && command -v "$HSTACK_GH_CACHE_PYTHON" >/dev/null 2>&1 \
    && "$HSTACK_GH_CACHE_PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' \
      >/dev/null 2>&1; then
    printf '%s\n' "$HSTACK_GH_CACHE_PYTHON"
    return 0
  fi
  local cand
  for cand in python3.14 python3.13 python3.12; do
    if command -v "$cand" >/dev/null 2>&1; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  if command -v python3 >/dev/null 2>&1 \
    && python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' \
      >/dev/null 2>&1; then
    printf '%s\n' "python3"
    return 0
  fi
  echo "gh-cache-daemon: no Python 3.12+ interpreter found on PATH (tried HSTACK_GH_CACHE_PYTHON, python3.14, python3.13, python3.12, python3). The daemon uses PEP-695 type-alias syntax that requires 3.12+; install python@3.12 (brew install python@3.12) or set HSTACK_GH_CACHE_PYTHON to a 3.12+ interpreter." >&2
  return 1
}

PYTHON_BIN="$(_pick_python)"
if [[ -z "$PYTHON_BIN" ]]; then
  exit 1
fi

_pid_running() {
  local pid="$1"
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null
}

_send_op() {
  # Send a JSON op over the socket and print the response.
  local op_json="$1"
  if [[ ! -S "$SOCKET_PATH" ]]; then
    echo "gh-cache-daemon: socket $SOCKET_PATH not present — is the daemon running?" >&2
    return 1
  fi
  HSTACK_GH_CACHE_OP_JSON="$op_json" \
  HSTACK_GH_CACHE_SOCKET_PATH="$SOCKET_PATH" \
  python3 -c '
import json, os, socket, sys
op = os.environ["HSTACK_GH_CACHE_OP_JSON"]
path = os.environ["HSTACK_GH_CACHE_SOCKET_PATH"]
try:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(15.0)
    s.connect(path)
    s.sendall((op + "\n").encode("utf-8"))
    chunks = []
    while True:
        c = s.recv(65536)
        if not c:
            break
        chunks.append(c)
    s.close()
except Exception as exc:
    print(f"gh-cache-daemon: socket op failed: {exc}", file=sys.stderr)
    sys.exit(1)
print(b"".join(chunks).decode("utf-8", errors="replace").strip())
'
}

case "$CMD" in
  start)
    if [[ -f "$PID_FILE" ]]; then
      existing_pid="$(cat "$PID_FILE" 2>/dev/null || true)"
      if _pid_running "$existing_pid"; then
        echo "gh-cache-daemon: already running (pid=$existing_pid, socket=$SOCKET_PATH)"
        exit 0
      fi
      rm -f "$PID_FILE"
    fi
    # Remove a stale socket file left behind by an unclean exit.
    if [[ -S "$SOCKET_PATH" ]]; then
      rm -f "$SOCKET_PATH"
    fi
    mkdir -p "$(dirname "$LOG_FILE")"
    # Start the daemon in its OWN session (setsid, then exec — the pid stays
    # the same, so the pid file and the socket wait below are unchanged; execvp
    # because PYTHON_BIN is a bare command name resolved on PATH). A
    # plain `&` + disown leaves it in the CALLER's process group, and a launchd
    # job's process group is torn down the moment the job's main process exits:
    # started from a LaunchAgent tick (a ci-heartbeat supervising this cache),
    # the daemon lived exactly one tick and was "revived" on every one while the
    # API budget drained uncached (hstack#2203). EPERM means the process already
    # leads its own group (a job-control caller), i.e. it is already detached.
    "$PYTHON_BIN" -c '
import os, sys
try:
    os.setsid()
except PermissionError:
    pass
os.execvp(sys.argv[1], sys.argv[1:])
' "$PYTHON_BIN" "$DAEMON_SCRIPT" \
        --socket "$SOCKET_PATH" \
        --repo "$REPO" \
        $VERBOSE \
        >>"$LOG_FILE" 2>&1 &
    daemon_pid=$!
    disown "$daemon_pid" 2>/dev/null || true
    printf '%s\n' "$daemon_pid" > "$PID_FILE"
    # Wait briefly for the socket to materialise; surface failure if it
    # doesn't appear so the caller gets a loud error rather than silent
    # "daemon died at startup".
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      if [[ -S "$SOCKET_PATH" ]]; then
        break
      fi
      sleep 0.2
    done
    if [[ ! -S "$SOCKET_PATH" ]]; then
      echo "gh-cache-daemon: daemon did not create socket $SOCKET_PATH within 2s — check $LOG_FILE" >&2
      exit 1
    fi
    echo "gh-cache-daemon: started pid=$daemon_pid socket=$SOCKET_PATH log=$LOG_FILE"
    ;;
  stop)
    if [[ ! -f "$PID_FILE" ]]; then
      echo "gh-cache-daemon: no pid file at $PID_FILE — already stopped?"
      # Best-effort socket cleanup.
      [[ -S "$SOCKET_PATH" ]] && rm -f "$SOCKET_PATH"
      exit 0
    fi
    pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if _pid_running "$pid"; then
      # Try a clean shutdown via the op first; fall back to SIGTERM.
      if [[ -S "$SOCKET_PATH" ]]; then
        _send_op '{"op":"shutdown"}' >/dev/null 2>&1 || true
      fi
      for _ in 1 2 3 4 5; do
        _pid_running "$pid" || break
        sleep 0.3
      done
      if _pid_running "$pid"; then
        kill -TERM "$pid" 2>/dev/null || true
        for _ in 1 2 3 4 5; do
          _pid_running "$pid" || break
          sleep 0.3
        done
      fi
      if _pid_running "$pid"; then
        kill -KILL "$pid" 2>/dev/null || true
      fi
    fi
    rm -f "$PID_FILE"
    [[ -S "$SOCKET_PATH" ]] && rm -f "$SOCKET_PATH"
    echo "gh-cache-daemon: stopped (pid=$pid)"
    ;;
  status)
    if [[ ! -f "$PID_FILE" ]]; then
      echo "gh-cache-daemon: NOT RUNNING (no pid file)"
      exit 1
    fi
    pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if ! _pid_running "$pid"; then
      echo "gh-cache-daemon: NOT RUNNING (stale pid=$pid)"
      exit 1
    fi
    echo "gh-cache-daemon: RUNNING pid=$pid socket=$SOCKET_PATH log=$LOG_FILE"
    ;;
  restart)
    "$0" stop || true
    "$0" start --repo "$REPO" --socket "$SOCKET_PATH" $VERBOSE
    ;;
  stats)
    _send_op '{"op":"stats"}'
    ;;
  flush)
    glob="${1:-*}"
    payload="$(HSTACK_GH_CACHE_FLUSH_GLOB="$glob" python3 -c '
import json, os
glob = os.environ.get("HSTACK_GH_CACHE_FLUSH_GLOB", "*")
print(json.dumps({"op": "flush", "key_glob": glob}))
')"
    _send_op "$payload"
    ;;
  *)
    usage
    exit 2
    ;;
esac
