# shellcheck shell=bash
# host-janitor-tick.sh, part 6 of 8: enumerating, reaping and terminating this tick's children; the exit cleanup.
# Sourced by host-janitor-tick.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

enumerate_tick_children() {
  # Echoes the pids of this tick's LIVE direct children, or returns non-zero
  # having said why. Split out of terminate_tick_children so each function does
  # one thing and neither exceeds the size cap (agent-review MEDIUM on #1688).
  #
  # The read is BOUNDED, by the same mechanism as every other probe here. An
  # unbounded pgrep was the one remaining way for cleanup to hang: it reads the
  # process table, which is the failure class the bounded /bin/ps calls exist
  # for, and it runs BEFORE either grace deadline is armed -- so a stall held
  # LOCK_DIR forever and left the tick wedged with nothing to end it
  # (agent-review HIGH on #1688).
  #
  # run_bounded is deliberately NOT reused: it calls fail, which EXITS, and an
  # exit from cleanup would abandon the lock mid-release. Every failure here
  # RETURNS, so the caller still releases it.
  local kids pgrep_rc=0 pgrep_out pgrep_marker pgrep_bound_detail
  local __r__tick_children_tempfiles=''
  _tick_children_tempfiles
  [[ -z "$__r__tick_children_tempfiles" ]] || return "$__r__tick_children_tempfiles"
  with_timeout "${TICK_CHILD_ENUMERATION_MAX_SECONDS}" "${pgrep_marker}" "${PGREP_BIN}" -P $$ >"${pgrep_out}" 2>&1 || pgrep_rc=$?
  # Status first, marker second: see probe_ended_by_bound.
  if probe_ended_by_bound "${pgrep_rc}" "${pgrep_marker}"; then
    pgrep_bound_detail="$(bound_outcome_detail "${pgrep_rc}" "${pgrep_marker}")"
    rm -f "${pgrep_out}" "${pgrep_marker}"
    echo "host-janitor-tick FAILED: enumerating this tick's children did not finish within ${TICK_CHILD_ENUMERATION_MAX_SECONDS}s (${pgrep_bound_detail}); the lock is being released without reaping — inspect the process table for children of $$" >&2
    return 1
  fi
  # A FAILED read is not an empty child list. Folding the two together let a
  # successful pgrep whose output could not be read report "no children", so
  # cleanup released the lock without reaping the children it had just detected
  # (agent-review MEDIUM on #1688).
  if ! kids="$(tr '\n' ' ' < "${pgrep_out}")"; then
    rm -f "${pgrep_out}" "${pgrep_marker}"
    echo "host-janitor-tick FAILED: could not read the enumeration of this tick's children from ${pgrep_out}; the lock is being released without reaping" >&2
    return 1
  fi
  rm -f "${pgrep_out}" "${pgrep_marker}"
  # pgrep's exit 1 means "no children", the normal case -- but ONLY when it
  # said nothing. Exit 1 WITH output is a reader that did not answer (a
  # diagnostic, a partial listing); reading it as "none" would let the words
  # of that diagnostic pass through the liveness filter below, vanish there,
  # and report an empty tick to a cleanup that then releases the lock with a
  # live child still running (agent-review HIGH on #1688). A LARGER status is
  # an operational failure and was never folded in.
  if (( pgrep_rc > 1 )) || { (( pgrep_rc == 1 )) && [[ -n "${kids// /}" ]]; }; then
    echo "host-janitor-tick FAILED: could not enumerate this tick's children (pgrep exit ${pgrep_rc}): ${kids:-pgrep failed without output}" >&2
    return 1
  fi
  # Bounding costs one transient child of its own -- the perl that arms the
  # alarm is a direct child of this shell, so pgrep sees it. It has already
  # exited by now, and so has anything else that finished during the probe, so
  # the snapshot is filtered by liveness ONCE. Nothing is SIGNALLED on the
  # strength of this list (see terminate_tick_children); it is only what the
  # caller waits on, so the filter merely keeps the wait from counting helpers
  # that are already gone.
  printf '%s' "$(live_pids_among "${kids}")"
}

# Create the output and bound-marker temp files for the child enumeration
# Split out of enumerate_tick_children for the size cap (#1489) and called in place, so it runs in
# enumerate_tick_children's scope.
_tick_children_tempfiles() {
  pgrep_out="$(mktemp)" || {
    echo "host-janitor-tick FAILED: cannot create a temp file to enumerate this tick's children" >&2
    { __r__tick_children_tempfiles=1; return 0; }
  }
  pgrep_marker="$(mktemp)" || {
    rm -f "${pgrep_out}"
    echo "host-janitor-tick FAILED: cannot create a temp file to bound the enumeration of this tick's children" >&2
    { __r__tick_children_tempfiles=1; return 0; }
  }
  return 0
}


live_pids_among() { # <pids>; echoes the ones that still exist
  # The ``kill`` BUILTIN, so asking the question forks nothing and cannot
  # itself appear in the answer.
  local pid live=""
  for pid in $1; do
    kill -0 "${pid}" 2>/dev/null && live="${live} ${pid}"
  done
  printf '%s' "${live}"
}


terminate_tick_children() {
  # Every bounded probe this tick still has running, ended BEFORE the lock is
  # released -- and ended without this shell signalling a single pid.
  #
  # The bounded probes each run in their OWN process group (setpgrp, so a
  # timeout can kill the group) and the wrapper forwards TERM/INT/HUP to that
  # group. But launchd stops the JOB by signalling this shell, and bash then
  # runs its EXIT trap and returns -- while the perl wrapper and its isolated
  # probe are still alive, now orphaned, and the lock they were covered by has
  # just been removed. The next tick starts a remediation beside the one still
  # running (agent-review HIGH on #1688).
  #
  # So the shell ends what the shell started, and BEFORE remove_owned_lock:
  # releasing the mutex is the last thing that should happen, not the first.
  # HOW it ends them is the lifeline (see open_tick_lifeline): cutting the write
  # end delivers EOF to every wrapper that inherited the read end, and each
  # wrapper ends the group of its own un-reaped child. No pid is ever signalled
  # from here, because a pid is a name the kernel can hand to someone else
  # between any check and any kill -- three narrowings of that window were each
  # still a window (agent-review HIGH on #1688). Never a name pattern either,
  # which on this shared host matches other repos' jobs and other sessions'
  # pytest runs.
  #
  # The child list is SNAPSHOTTED, before the cut (a bounded enumeration after
  # it would end itself), and is only what the shell WAITS on with the ``kill -0``
  # BUILTIN: a recycled pid can at worst delay the wait, it can no longer be
  # signalled. Re-scanning in the loop was wrong in a way only the timing
  # showed: the loop's own ``sleep`` is itself a child of this shell, so the
  # scan always found one and the grace was burned in full on every exit.
  # Whatever is still alive after the grace is NOT escalated to KILL: a process
  # that survived the cut is one that ignored the lifeline or never held it,
  # and that is exactly the thing to REPORT, loudly, not to race by name.
  local kids remaining enumeration_rc=0 cut_rc=0
  kids="$(drop_lifeline_write_end; enumerate_tick_children)" || enumeration_rc=$?
  cut_tick_lifeline || cut_rc=1
  (( enumeration_rc == 0 && cut_rc == 0 )) || return 1
  [[ -n "${kids// /}" ]] || return 0
  remaining="$(wait_for_pids_to_exit "${kids}")"
  [[ -n "${remaining// /}" ]] || return 0
  # Say so LOUDLY rather than releasing the lock in silence: a child this tick
  # could not end is exactly the state in which the next tick must not start.
  echo "host-janitor-tick FAILED: children of this tick (${remaining# }) were still alive ${TICK_CHILD_EXIT_GRACE_SECONDS}s after the lifeline was cut; they were NOT signalled (a pid is a name that may already belong to another process) and the lock is being released anyway — inspect ${LOCK_DIR} and the process table" >&2
  return 1
}

release_owned_lock_or_warn() {
  # Shared by the ordinary exit and the cancellation path, so the two cannot
  # drift apart about what releasing the lock means.
  if ! remove_owned_lock; then
    echo "host-janitor-tick FAILED: could not safely release owned lock ${LOCK_DIR}; inspect it manually" >&2
    return 1
  fi
}

tick_terminated_by() {
  # A cancelled tick must LOOK cancelled. Running cleanup from the signal trap
  # made it read $? from terminate_tick_children -- always 0 -- so the tick
  # exited 0 and launchd, the log and any watcher saw a healthy run where a
  # stop had happened (agent-review HIGH on #1688).
  #
  # So: end the children, release the lock, then die of the signal actually
  # received, with the handler back at DEFAULT and the EXIT trap disarmed so
  # cleanup cannot re-enter and overwrite that with an exit status.
  local received="$1"
  # Never bare under ``set -e``: a credential that could not be unlinked would
  # abort this function, so the EXIT trap ran with the signal handler still
  # disarmed-to-default pending and the tick exited 1 -- hiding the signal it
  # actually died of and skipping the stop diagnostic below (agent-review MEDIUM
  # on #1688). The function already reports each failure loudly itself, so
  # continuing here loses no information and keeps the cancellation legible.
  # Same reasoning as cleanup, minus the status: this path dies BY the signal,
  # which is already the loudest possible answer. The reaper prints its own
  # diagnostic when a child survives.
  terminate_tick_children || true
  trap - EXIT
  release_owned_lock_or_warn || true
  echo "host-janitor-tick: stopped by SIG${received} at $(date -u +%Y-%m-%dT%H:%M:%SZ)" >&2
  trap - "${received}"
  kill -s "${received}" $$
}

cleanup() {
  status=$?
  # A reaper that FAILED means a child of this tick survived the lifeline cut
  # (or could not be enumerated at all). The mutex is released anyway -- holding
  # it forever would strand the host -- but the tick must not also report
  # success, because the next tick is about to start beside a process this one
  # could not end (agent-review HIGH on #1688).
  if ! terminate_tick_children; then
    status=1
  fi
  if ! release_owned_lock_or_warn; then
    status=1
  fi
  if (( status != 0 )); then
    echo "host-janitor-tick FAILED (exit ${status}) at $(date -u +%Y-%m-%dT%H:%M:%SZ) — see errors above" >&2
  fi
  exit "${status}"
}

# ── mkdir lock (atomic on APFS): one tick at a time on this host ──────────
validate_lock_target || fail "lock path validation failed"
lock_mkdir_err="$(mktemp)"
