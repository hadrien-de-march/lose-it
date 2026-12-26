#!/usr/bin/env bash
# gated-pytest.sh -- run a LOCAL (non-CI) pytest through the host admission
# gate, so agent-session test runs stop being invisible load to CI.
#
# Ported from QTP's scripts/gated-pytest.sh (hstack#1749 PR 3). The admission
# itself is NOT reimplemented here: the one gate is the sibling
# ``ci-host-semaphore.py run``, which enters the shared host compute pool when
# one is configured and the host flock semaphore otherwise. This wrapper only
#   1. sizes the request from the pytest argv, so the CPU asked for matches the
#      worker processes pytest is about to launch;
#   2. proves that pytest actually STARTED, so an admission refusal can never be
#      reported as a green suite; and
#   3. keeps a backgrounded run cancellable.
#
# WHY (measured on QTP 2026-07-27): of 33 pytest processes on the shared Mac, 16
# were agent worktree runs outside every gate. A gate that CI waits on while
# half the load bypasses it bounds nothing.
#
# Usage (from the directory pytest should run in):
#   scripts/gated-pytest.sh -n 4 tests/test_foo.py
#   scripts/gated-pytest.sh --pytest ./.venv/bin/pytest -- -x tests/
# Everything after the optional ``--pytest PATH`` or ``--local`` (and an optional
# ``--``) is passed to pytest verbatim.
#
# ROUTE. On a macOS host outside CI and outside an admission, a run with no flag takes the REMOTE route below.
# ``--local`` or ``--pytest PATH`` keeps one run here; ``agent_pytest.default_route: local`` keeps all of them.
#
# REMOTE. ``scripts/gated-pytest.sh --remote [--] <pytest args>`` runs nothing
# on this host: it tests the EXACT committed HEAD on a CI runner through
# ``.github/workflows/agent-pytest.yml`` (scripts/agent_pytest_remote.py: a
# scratch tag ``agent-pytest/<sha7>-<nonce>``, the run's artifact naming the
# SHA) and exits with pytest's own status, 75 when no result could be proven,
# 76 when the tests passed but the scratch tag was left behind. Ported from the
# reference consumer's route (qtp-reference-2026-12/b8a).
#
# SIZING. ``-n N`` / ``-nN`` / ``--numprocesses N`` / ``--numprocesses=N``
# request N CPU. ``-n auto`` / ``-n logical`` request ``--cpu auto``: the lesser
# of this host's cores and the pool's USABLE CPU. Asking for every core on a
# host whose pool reserves some was an instant exit 75 (16 requested, 12
# usable); the gate also exports PYTEST_XDIST_AUTO_NUM_WORKERS so ``-n auto``
# then runs at exactly the admitted width. ``-n 0`` (xdist disabled) and a run
# with no ``-n`` are one process and request 1 CPU.
#
# EXIT STATUS. pytest's own status whenever pytest RAN (1-5 keep their pytest
# meanings). 75 when admission was REFUSED and pytest never started -- nothing
# was collected, nothing ran, and this is NOT a passing suite. 70 for this
# script's own broken preconditions (no gate, no pytest, no writable run proof),
# 2 for a usage error.
#
# BYPASS. ``UNIT_GATE_DISABLE=1`` runs pytest directly, ungated. It stays
# available (operator ruling 2026-09-28 on hstack#1749, item 4a) and every use
# is announced loudly on stderr.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GATE="$SCRIPT_DIR/ci-host-semaphore.py"
EXIT_ADMISSION_REFUSED=75
EXIT_PRECONDITION=70
DEFAULT_ROUTE="remote"

die() { # die <status> <message>
  echo "gated-pytest: $2" >&2
  exit "$1"
}

cpu_for_value() { # cpu_for_value <-n value> -- echoes a --cpu spec, or nothing
  case "$1" in
    auto|logical) printf 'auto' ;;
    ''|*[!0-9]*)  ;;               # not a worker count
    0)            printf '1' ;;    # xdist disabled -> one pytest process
    *)            printf '%s' "$1" ;;
  esac
}

requested_cpu() { # requested_cpu <pytest args...> -- the last -n spelling wins, as in pytest
  local cpu=1 prev="" parsed arg
  for arg in "$@"; do
    parsed=""
    case "$arg" in
      -n|--numprocesses) prev="-n"; continue ;;
      -n*) parsed="$(cpu_for_value "${arg#-n}")" ;;
      --numprocesses=*) parsed="$(cpu_for_value "${arg#--numprocesses=}")" ;;
      *) if [[ "$prev" == "-n" ]]; then parsed="$(cpu_for_value "$arg")"; fi ;;
    esac
    prev=""
    if [[ -n "$parsed" ]]; then cpu="$parsed"; fi
  done
  printf '%s' "$cpu"
}

resolve_pytest() { # resolve_pytest <explicit-or-empty> -- the pytest executable, named
  local candidate
  if [[ -n "$1" ]]; then
    [[ -x "$1" ]] || die "$EXIT_PRECONDITION" "--pytest '$1' is not an executable file."
    printf '%s' "$1"
    return 0
  fi
  for candidate in "$PWD/.venv/bin/pytest" "$SCRIPT_DIR/../.venv/bin/pytest" "$PWD/backend/.venv/bin/pytest"; do
    if [[ -x "$candidate" ]]; then printf '%s' "$candidate"; return 0; fi
  done
  candidate="$(command -v pytest)" || candidate=""
  [[ -n "$candidate" ]] || die "$EXIT_PRECONDITION" \
    "no pytest found (looked for ./.venv/bin/pytest, <repo>/.venv/bin/pytest, ./backend/.venv/bin/pytest, then PATH). Pass one with --pytest PATH."
  # A pytest found on PATH carries whatever is installed beside it, not the repository's locked dependencies.
  [[ "${GITHUB_ACTIONS:-}" == "true" ]] || die "$EXIT_PRECONDITION" \
    "no repository venv (looked for ./.venv/bin/pytest, <repo>/.venv/bin/pytest, ./backend/.venv/bin/pytest); the only pytest is '$candidate' on PATH, whose dependencies are not the locked ones. Link the venv into this worktree, or name it with --pytest '$candidate'."
  echo "gated-pytest: WARNING: no repository venv; using '$candidate' from PATH (CI)." >&2
  printf '%s' "$candidate"
}

make_marker_dir() { # make_marker_dir -- a fresh private directory for the run proof
  # ``mkdir``, not ``mktemp``: atomic, and it refuses an existing directory
  # instead of sharing another run's proof.
  local attempt candidate error=""
  for attempt in 1 2 3; do
    candidate="${TMPDIR:-/tmp}/gated-pytest-run-proof.$$.${RANDOM}.${attempt}"
    if error="$(mkdir -m 700 "$candidate" 2>&1)"; then
      printf '%s' "$candidate"
      return 0
    fi
  done
  die "$EXIT_PRECONDITION" "cannot create the run-proof directory under '${TMPDIR:-/tmp}' (${error}) -- refusing to run a suite whose execution could not be proven."
}

set_gate_command() { # set_gate_command -- GATE_CMD: admission, then a stamp, then pytest
  # The stamp is written by the process that is about to BECOME pytest (exec),
  # so "stamped" means "pytest started". ``touch`` rather than a redirection on
  # the ``:`` builtin: a failed special-builtin redirection kills dash outright.
  #
  # An ARRAY run as a simple command, never a shell function: ``"${GATE_CMD[@]}" &``
  # forks a child that execs python3 directly, so ``$!`` IS the gate process.
  # A backgrounded FUNCTION would put a subshell between them, and a kill aimed
  # at that subshell's pid alone (the inherited-admission case, which must not
  # signal a group) would end the subshell and leave the gate and pytest running.
  # shellcheck disable=SC2016  # $1/$@ belong to the INNER shell.
  GATE_CMD=(python3 "$GATE" run --cpu "$CPU" --label "$LABEL" -- /bin/sh -c '
    if ! touch "$1"; then
      echo "gated-pytest: could not stamp the run proof at $1 -- refusing to launch pytest unprovably." >&2
      exit 70
    fi
    shift
    exec "$@"
  ' gated-pytest-runner "$MARKER" "$PYTEST_BIN")
}

# shellcheck disable=SC2329  # invoked from the traps in run_in_background.
forward_to_gate() { # forward_to_gate <signal> -- a directed kill must reach the admitted pytest
  [[ -n "${GATE_PID:-}" ]] || return 0
  # Only ever signal a group this shell CREATED (see run_in_background).
  if (( OWN_GROUP )) && kill -s "$1" -- "-${GATE_PID}"; then return 0; fi
  if ! kill -s "$1" "$GATE_PID"; then
    echo "gated-pytest: could not forward SIG$1 to the admission gate (pid ${GATE_PID}); it has already exited." >&2
  fi
}

run_in_background() { # run_in_background <pytest args...> -- sets RC
  # No terminal: cancellation arrives as ``kill <wrapper-pid>``, so it is
  # forwarded to the gate's own process GROUP (``set -m``) -- the gate waits on
  # its child, so signalling the gate alone would leave pytest running.
  # EXCEPT inside an inherited pool admission: the pool authenticates a nested
  # admission by the process group it recorded, so a private group here would
  # be refused ("inherited admission requires payload group ...") and would
  # also escape the enclosing supervisor's group-wide cancel. There the kill
  # goes to the gate PID alone, which reaches pytest because GATE_PID is the
  # gate itself (see set_gate_command) and the gate forwards or execs.
  OWN_GROUP=1
  if [[ -n "${HSTACK_COMPUTE_ADMISSION_ID:-}" ]]; then OWN_GROUP=0; fi
  trap 'forward_to_gate TERM' TERM
  trap 'forward_to_gate INT' INT
  trap 'forward_to_gate HUP' HUP
  if (( OWN_GROUP )); then set -m; fi
  "${GATE_CMD[@]}" "$@" &
  GATE_PID=$!
  set +m
  # ``wait`` returns 128+signo when a TRAPPED signal interrupts it, while the
  # child is still shutting down: wait again until it is really gone.
  while true; do
    wait "$GATE_PID"
    RC=$?
    if [[ "$RC" -gt 128 ]] && kill -0 "$GATE_PID" >/dev/null 2>&1; then continue; fi
    break
  done
}

report_unstarted() { # report_unstarted -- pytest never ran: say so, never exit 0
  if [[ "$RC" -gt 128 ]]; then
    echo "gated-pytest: CANCELLED before pytest started for '${LABEL}' (status ${RC}); NO test was collected and NO test was run." >&2
    return 0
  fi
  echo "gated-pytest: ADMISSION REFUSED for '${LABEL}' -- pytest NEVER STARTED (the gate exited ${RC}); NO test was collected and NO test was run, so this is NOT a passing suite. Retry when the pool drains, request fewer workers (a smaller -n), or bypass deliberately with UNIT_GATE_DISABLE=1 and say so." >&2
  if [[ "$RC" -eq 0 ]]; then
    # The refusal was swallowed below this script; manufacture the loud status.
    echo "gated-pytest: the gate reported success while running nothing -- reporting ${EXIT_ADMISSION_REFUSED} (admission refused) instead of 0." >&2
    RC="$EXIT_ADMISSION_REFUSED"
  fi
}

run_remote() { # run_remote [--] <pytest args...> -- the exact-commit CI route; never returns
  [[ "${1:-}" != "--" ]] || shift
  [[ $# -gt 0 ]] || die 2 "--remote needs pytest arguments (usage: gated-pytest.sh --remote [--] <pytest args...>)"
  [[ -f "$SCRIPT_DIR/agent_pytest_remote.py" ]] || die "$EXIT_PRECONDITION" "remote route not found at '$SCRIPT_DIR/agent_pytest_remote.py'. Run 'hstack sync' to restore it."
  # From agent_pytest in .hstack.yaml: max_concurrent (repository-wide slots, b8b), start_deadline_minutes (counted
  # from the dispatch) and sweep_scratch_tags (n2).
  exec python3 "$SCRIPT_DIR/agent_pytest_remote.py" --max-concurrent 6 --start-deadline-seconds 900 -- "$@"
}

take_default_route() { # take_default_route <pytest args...> -- returns only when the run stays on this host (ROUTE, above)
  [[ "$DEFAULT_ROUTE" == "remote" && "$(uname -s)" == "Darwin" ]] || return 0
  [[ "${GITHUB_ACTIONS:-}" != "true" && -z "${HSTACK_COMPUTE_ADMISSION_ID:-}" && "${UNIT_GATE_DISABLE:-0}" != "1" ]] || return 0
  echo "gated-pytest: testing the committed HEAD on a CI runner, not on this host (agent_pytest.default_route; --local keeps a run here)." >&2
  run_remote -- "$@"
}

main() {
  local explicit_pytest="" local_run=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --pytest) [[ $# -ge 2 ]] || die 2 "--pytest needs a path"; explicit_pytest="$2"; local_run=1; shift 2 ;;
      --local) local_run=1; shift ;;
      --remote) die 2 "--remote comes first and alone: it cannot be combined with --local or --pytest" ;;
      --) shift; break ;;
      *) break ;;
    esac
  done
  [[ $# -gt 0 ]] || die 2 "no pytest arguments given (usage: gated-pytest.sh [--pytest PATH | --local | --remote] [--] <pytest args...>)"
  [[ -n "$local_run" ]] || take_default_route "$@"
  run_here "$explicit_pytest" "$@"
}

# main's path on this host: ungated when the caller said so, else through the admission gate.
run_here() { # run_here <explicit pytest or empty> <pytest args...>
  local explicit_pytest="$1"; shift
  PYTEST_BIN="$(resolve_pytest "$explicit_pytest")" || exit $?
  if [[ "${UNIT_GATE_DISABLE:-0}" == "1" ]]; then
    echo "::warning::gated-pytest: UNIT_GATE_DISABLE=1 -- running pytest UNGATED in $PWD; this load is invisible to the host admission gate." >&2
    exec "$PYTEST_BIN" "$@"
  fi
  [[ -f "$GATE" ]] || die "$EXIT_PRECONDITION" "admission gate not found at '${GATE}' -- refusing to run an ungated suite. Run 'hstack sync' to restore it (or set UNIT_GATE_DISABLE=1 to bypass deliberately)."
  run_gated "$@"
}

# main's admitted path: run pytest through the admission gate and exit with its status.
run_gated() {
  CPU="$(requested_cpu "$@")"
  LABEL="local:$(basename "$PWD"):$$"
  MARKER_DIR="$(make_marker_dir)" || exit $?
  MARKER="$MARKER_DIR/pytest-started"
  trap 'rm -rf "$MARKER_DIR"' EXIT
  # STDIN a terminal: run in the FOREGROUND so Ctrl-C reaches the whole group
  # and ``--pdb``/``-s`` keep their terminal. Otherwise: cancellable background.
  set_gate_command
  if [[ -t 0 ]]; then "${GATE_CMD[@]}" "$@"; RC=$?; else run_in_background "$@"; fi
  if [[ ! -e "$MARKER" ]]; then report_unstarted; fi
  exit "$RC"
}

# ``--remote`` is the first argument or not at all: it replaces the whole local route.
if [[ "${1:-}" == "--remote" ]]; then shift; run_remote "$@"; fi
main "$@"
