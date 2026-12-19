# shellcheck shell=bash
# ci-heartbeat.sh, part 0: the wall-clock bound (`with_timeout`) every probe and remediation runs under.
# Sourced by ci-heartbeat.sh at top level where the function used to sit (split for the size cap, #1489),
# so it runs in that script's shell: same variables, options and traps. Not executable on its own.

# No `timeout` binary on this Mac. The command runs as its OWN process group; at
# the bound the whole group gets SIGTERM, then SIGKILL 2s later (hstack#3714).
# The previous perl `alarm; exec` only sent SIGALRM, which Go programs (gh,
# docker, colima, limactl: nearly every bounded call here) catch and ignore, so
# a wedged colima held the tick for good: `docker events` ran past 8s of a 2s
# alarm, and QTP measured `docker info` past 60s of a 20s one (2026-10-29).
# The contract is unchanged:
#   - A timeout returns 142 (128+SIGALRM), which every caller reads as the alarm.
#   - A command that cannot be executed fails with the shell's own 126/127, so a
#     remediation is never recorded as successful when nothing ran.
# The watchdog is a process group of its own too, so ONE signal disarms it along
# with its `sleep`, and neither holds a caller's $(...) pipe open.
with_timeout() { # with_timeout <seconds> <cmd...>
  local secs="$1" status=0 fired cmd_pgid dog kill_grace=2
  shift
  if ! fired="$(mktemp "${TMPDIR:-/tmp}/ci-heartbeat-bound.XXXXXX")"; then
    echo "with_timeout: cannot create the bound marker in ${TMPDIR:-/tmp}" >&2
    return 127
  fi
  set -m
  "$@" &
  cmd_pgid=$!
  # `set +m` inside: with job control on, the watchdog's `sleep` would get a
  # process group of its own and escape the one signal that disarms it.
  ( set +m
    sleep "$secs"
    if kill -0 -"$cmd_pgid" 2>/dev/null; then
      echo fired > "$fired"
      kill -TERM -"$cmd_pgid" 2>/dev/null
      sleep "$kill_grace"
      kill -KILL -"$cmd_pgid" 2>/dev/null
    fi ) >/dev/null 2>&1 &
  dog=$!
  set +m
  # stderr of `wait` only: job control makes it print "Terminated: 15" for a
  # group the bound stopped, which callers would capture as the command's error.
  wait "$cmd_pgid" 2>/dev/null || status=$?
  kill -TERM -"$dog" 2>/dev/null || true
  wait "$dog" 2>/dev/null || true
  # Again once it is gone: a `sleep` forked while the first signal was in
  # flight is still in that group and would otherwise outlive the call.
  kill -TERM -"$dog" 2>/dev/null || true
  if [ -s "$fired" ]; then
    # `wait` returned when the LEADER died: a member that ignored SIGTERM may
    # outlive it, and the disarmed watchdog will no longer SIGKILL it.
    kill -KILL -"$cmd_pgid" 2>/dev/null || true
    status=142
  fi
  rm -f "$fired"
  return "$status"
}
