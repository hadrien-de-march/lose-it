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
# On a loaded host bash itself loses the race to put a new child in its group and says so on stderr ("child
# setpgid (689 to 689): Operation not permitted", seen at load 420) although the command runs normally. A caller
# that captures stderr must not read that line as the command's: the shell's own stderr is /dev/null while it
# forks, and the command gets the caller's back (fd 8). The swap is an `exec`, not a redirection of the braces: bash
# keeps a saved copy of what braces redirect, and the watchdog would hold the caller's stderr open through it for the
# whole bound when this shell is killed.
# The bound marker says "stopped" by being GONE: a removal needs no free space, while a word written into it could
# fail on a full disk and the stopped command would read as one that failed by itself. A marker that cannot be
# removed (its directory became read-only) must not read that way either: this shell then fails to remove it too, and
# the clock says whether the bound had passed.
# SIGKILL disarms the watchdog, never a signal bash handles: one that arrives before the fork has dropped what it
# inherited makes bash run the CALLER's EXIT trap in the watchdog. A sweep lost its scratch files that way while it
# still read them (279 of 800 calls of a command that ends at once, bash 5.3; the merge janitor's lock, hstack#2927).
with_timeout() { # with_timeout <seconds> <cmd...>
  local secs="$1" status=0 fired cmd_pgid dog kill_grace=2 started="$SECONDS"
  if ! fired="$(mktemp "${TMPDIR:-/tmp}/ci-heartbeat-bound.XXXXXX")"; then
    echo "with_timeout: cannot create the bound marker in ${TMPDIR:-/tmp}" >&2
    return 127
  fi
  set -m
  { exec 8>&2 2>/dev/null
  "${@:2}" 2>&8 8>&- & cmd_pgid=$!
  # `set +m` inside: with job control on, the watchdog's `sleep` would get a
  # process group of its own and escape the one signal that disarms it.
  ( set +m
    sleep "$secs"
    kill -0 -"$cmd_pgid" 2>/dev/null || exit 0
    rm -f "$fired" || true  # why: the caller finds a marker that stays, and its `set -e` must not end the watchdog
    kill -TERM -"$cmd_pgid" 2>/dev/null
    sleep "$kill_grace"
    kill -KILL -"$cmd_pgid" 2>/dev/null ) >/dev/null 8>&- &
  dog=$!; exec 2>&8 8>&-; } 8>&-  # a caller's own fd 8 is put back
  set +m
  # stderr of `wait` only: job control makes it print "Terminated: 15" for a
  # group the bound stopped, which callers would capture as the command's error.
  wait "$cmd_pgid" 2>/dev/null || status=$?
  kill -KILL -"$dog" 2>/dev/null || true  # why: it may be over already
  wait "$dog" 2>/dev/null || true  # why: its status says nothing
  # Again once it is gone: a `sleep` forked while the first signal was in
  # flight is still in that group and would otherwise outlive the call.
  kill -KILL -"$dog" 2>/dev/null || true  # why: usually nothing is left to stop
  [ -e "$fired" ] && rm -f "$fired" && return "$status"
  # Stopped when the marker is gone, or when it cannot be removed and the bound has passed.
  [ ! -e "$fired" ] || [ "$((SECONDS - started))" -ge "$secs" ] || return "$status"
  # `wait` returned when the LEADER died: a member that ignored SIGTERM may
  # outlive it, and the disarmed watchdog will no longer SIGKILL it.
  kill -KILL -"$cmd_pgid" 2>/dev/null || true  # why: usually the whole group is gone
  return 142
}
