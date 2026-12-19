#!/usr/bin/env bash
# gate-pytest-watchdog.sh -- bound ONE pytest invocation of a local quality gate
# in wall-clock time. Ported from QTP's scripts/gate-pytest-watchdog.sh.
#
# WHY (measured on QTP 2026-08-13): a gate run reached ~99% of its unit lane and
# never exited -- every xdist worker gone, the master parked in
# ``Condition.wait`` at 0% CPU in session teardown. Nothing bounded it, so a
# deploy lock was held for hours. This wrapper does NOT fix that wedge; it turns
# an unbounded hang into a BOUNDED, NAMED failure.
#
# WHY SIGINT, NOT SIGTERM: measured on the same wedge, SIGTERM killed the run and
# lost its result, while SIGINT unblocked teardown and pytest flushed its full
# summary. SIGKILL is only the backstop for an INT that does not land.
#
# An unparsable knob is replaced by its default with a WARNING. A host with
# neither ``timeout`` nor ``gtimeout`` (stock macOS) still gets the deadline,
# enforced by a shell watcher with the same INT-then-KILL contract: the command
# never runs unbounded.
set -uo pipefail

usage() {
  cat <<'USAGE'
Usage: gate-pytest-watchdog.sh --deadline <seconds> --kill-grace <seconds> -- <command> [args...]

Runs <command> under a wall-clock deadline. On expiry the process group is sent
SIGINT (which lets pytest flush its summary); if it is still alive
<kill-grace> seconds later it is sent SIGKILL. The command's own exit status is
propagated verbatim when the deadline does not fire.
USAGE
}

die_usage() { echo "gate-pytest-watchdog: $1" >&2; usage >&2; exit 2; }

deadline_seconds=""
kill_grace_seconds=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --deadline) [[ $# -ge 2 ]] || die_usage "--deadline needs a value"; deadline_seconds="$2"; shift 2 ;;
    --kill-grace) [[ $# -ge 2 ]] || die_usage "--kill-grace needs a value"; kill_grace_seconds="$2"; shift 2 ;;
    --) shift; break ;;
    -h|--help) usage; exit 0 ;;
    *) die_usage "unknown argument: $1" ;;
  esac
done
[[ $# -gt 0 ]] || die_usage "no command given after --"

positive_int_or_warn() { # positive_int_or_warn <label> <value> <fallback>
  if [[ "$2" =~ ^[0-9]+$ ]] && [[ "$2" -gt 0 ]]; then
    printf '%s\n' "$2"
    return 0
  fi
  echo "gate-pytest-watchdog: WARNING -- $1 is not a positive integer (got: '$2'); using $3" >&2
  printf '%s\n' "$3"
}

deadline_seconds="$(positive_int_or_warn "--deadline" "$deadline_seconds" 9000)"
kill_grace_seconds="$(positive_int_or_warn "--kill-grace" "$kill_grace_seconds" 300)"

timeout_bin=""
for candidate in timeout gtimeout; do
  if command -v "$candidate" >/dev/null 2>&1; then timeout_bin="$candidate"; break; fi
done
signal_group() { # signal_group <signal> <pgid> -- the group may already have exited
  kill "-$1" -- "-$2" 2>/dev/null || :
}

run_with_shell_deadline() { # run_with_shell_deadline <command...> -- same contract as timeout(1)
  local pid watcher status fired=0
  # The watcher announces the deadline with USR1 BEFORE it sends SIGINT, so
  # "fired" is a fact recorded by the watcher, never inferred from the exit
  # status or the elapsed time (a command may trap INT and exit 0).
  trap 'fired=1' USR1
  set -m  # job control: the command and the watcher each lead their own process group
  "$@" &
  pid=$!
  ( sleep "$deadline_seconds"; kill -USR1 "$$"; signal_group INT "$pid"
    sleep "$kill_grace_seconds"; signal_group KILL "$pid" ) &
  watcher=$!
  set +m
  while :; do
    wait "$pid"
    status=$?
    kill -0 "$pid" 2>/dev/null || break  # still alive = wait was interrupted by USR1
  done
  if (( fired )) && kill -0 -- "-$pid" 2>/dev/null; then
    wait "$watcher"  # descendants outlived the leader: let the SIGKILL backstop land
  fi
  signal_group TERM "$watcher"
  trap - USR1
  if (( fired )) && [[ "$status" -ne 137 ]]; then status=124; fi
  return "$status"
}

# No --foreground: timeout puts the command in its own process group and
# signals the GROUP, which is what reaches the xdist workers.
started_at=$SECONDS
if [[ -n "$timeout_bin" ]]; then
  "$timeout_bin" --signal=INT --kill-after="${kill_grace_seconds}s" "${deadline_seconds}s" "$@"
  status=$?
elif ! command -v sleep >/dev/null 2>&1; then
  # Without sleep the watcher would fire at once; refuse rather than run unbounded.
  echo "gate-pytest-watchdog: REFUSING -- no 'timeout', 'gtimeout' or 'sleep' on PATH ($PATH), so no deadline can be enforced" >&2
  exit 70
else
  echo "gate-pytest-watchdog: no 'timeout'/'gtimeout' on PATH; enforcing the deadline from the shell" >&2
  run_with_shell_deadline "$@"
  status=$?
fi
elapsed=$(( SECONDS - started_at ))

# 137 before the deadline is a SIGKILL from someone else (an admission gate
# yielding, the OOM killer, an operator) -- our own SIGKILL only lands after it.
if [[ "$status" -eq 137 && "$elapsed" -lt "$deadline_seconds" ]]; then
  {
    echo ""
    echo "gate-pytest-watchdog: EXTERNALLY KILLED -- the command received SIGKILL after ${elapsed}s,"
    echo "  BEFORE this watchdog's ${deadline_seconds}s deadline, so the kill did not come from here:"
    echo "  command:  $*"
    echo "  This is NOT a deadline and NOT a test verdict. Look for the host admission gate"
    echo "  yielding mid-run, the kernel OOM killer, or an operator/runner stop."
  } >&2
  exit "$status"
fi

# 124 = the deadline fired; 137 = the SIGKILL backstop landed. Neither is a test failure.
if [[ "$status" -eq 124 || "$status" -eq 137 ]]; then
  {
    echo ""
    echo "gate-pytest-watchdog: DEADLINE -- the command did not finish within ${deadline_seconds}s:"
    echo "  command:  $*"
    echo "  signal:   SIGINT at ${deadline_seconds}s, SIGKILL backstop ${kill_grace_seconds}s later (exit ${status})"
    echo "  This is NOT a test failure. Any pytest summary printed ABOVE is real (flushed by SIGINT)."
    echo "  A silent stall near 100% is the known xdist teardown wedge: re-run, and do not read"
    echo "  the deadline as a verdict on the commit. If progress was still advancing, the"
    echo "  deadline is too tight for this host's load: raise --deadline rather than removing it."
  } >&2
fi
exit "$status"
