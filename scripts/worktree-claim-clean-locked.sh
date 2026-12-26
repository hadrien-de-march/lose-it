# shellcheck shell=bash
# worktree-claim helpers: what a top-level ``clean`` holds, and for how long. Sourced by worktree-claim-clean.sh
# (split out for the size cap).
#
# Measured on a consumer's Mac on 2026-11-30, at 26 GiB free (a warn band, not an emergency): agents waited
# 30-50 minutes for a worktree claim while four ``clean --auto-safe`` sweeps queued on the host-wide worktree
# mutation mutex, one of them 63 minutes long. Three rules follow.
#
#  1. ONE sweep per repository (``worktree_clean_flight.py``). A second top-level ``clean`` exits at once with
#     status 8 (worktree_clean_flight.ALREADY_RUNNING_RC), naming the running one: it would find nothing the
#     first one does not, and only add a fourth contender for the mutex every claim waits on. A claim's own
#     cleanup never meets this flight: its budget sweep has one of its own, per pool root (worktree-claim-budget.sh).
#  2. NO network under the mutex. The unlocked survey asks GitHub and the remote whether the slot's HEAD is
#     published. The locked step re-reads every LOCAL fact (lock fingerprint, staleness, activity, tracked,
#     untracked and ignored content, ancestry in the local origin/main) and asks the network nothing: a head
#     the survey proved on its remote branch is, by then, in a remote-tracking ref (the survey records it there,
#     _clean_prime_remote_tracking), which the locked step reads from the repository itself, and a head proved
#     to be a merged PR's head is in the merged-PR proof cache. It skips the diagnostic PR lookup as well. A head
#     that no remote-tracking ref holds is unprovable there: the slot is kept, and the next survey re-proves it
#     (hstack#6489).
#     THE PROOF IS NOT THE CALLER'S TO GIVE (hstack#5517). ``clean-locked-slot`` is a command anyone can
#     dispatch, and it removes a checkout nothing can bring back, so it takes exactly <slot> <fingerprint> and
#     reads no evidence from its arguments, its environment or the processes above it (a caller is always one of
#     those). Whatever it skips, it re-derives from the repository: a remote-tracking ref holding HEAD is git's
#     own record of what the remote has, and a local ref that keeps the commit alive once the checkout is gone.
#  3. ``--max-seconds N`` caps a sweep (a warn-band caller's choice). It is checked only BETWEEN slots, and
#     handed to the merged-PR step as its deadline, checked between its worktrees: a slot whose locked step has
#     started is finished, so the cap never stops a removal part way (2026-11-29: a removal stopped at a time
#     bound left a checkout with 32,555 of its 58,008 tracked files deleted). Without the flag nothing is capped.
#     ``--cursor FILE`` beside it: the next sweep goes on where this one stopped (worktree-claim-clean-cursor.sh).

# ``--max-seconds=N``, and the deadline it sets when the sweep starts. Empty: no cap. The slots stop at their own
# deadline: the same one, or half of the cap when a cursor lets the next sweep go on (worktree-claim-clean-cursor.sh).
CLEAN_MAX_SECONDS=""
CLEAN_DEADLINE_EPOCH=""
CLEAN_SLOTS_DEADLINE_EPOCH=""
# Set to 1 by the locked step (cmd_clean_locked_slot) and by nothing else: the process that holds the mutex and so
# asks the network nothing, reading a remote-tracking ref instead (_clean_head_in_remote_tracking).
CLEAN_LOCKED_STEP=0
# The largest --max-seconds / --deadline-epoch digit counts: far inside the shell's integer range, so a
# deadline never wraps (a wrapped one read as "reached" and skipped every slot). Larger values are refused.
CLEAN_MAX_SECONDS_DIGITS=9

# Top-level ``clean`` only, before anything else: run this sweep inside the repository's flight, or exit.
# HSTACK_WORKTREE_CLEAN_FLIGHT_PID proves the flight is held only when it names THIS process's parent (the
# flight helper that started it); any other value was inherited and proves nothing, so the flight is taken.
# The cleanup of a claim takes no flight: during the hourly reclaim it would end at once and free nothing.
_clean_single_flight() {
  [[ "${2:-}" != --claim-cleanup ]] || return 0
  local flight_pid="${HSTACK_WORKTREE_CLEAN_FLIGHT_PID:-}"
  unset HSTACK_WORKTREE_CLEAN_FLIGHT_PID
  [[ -z "$flight_pid" || "$flight_pid" != "$PPID" ]] || return 0
  exec python3 "$_wc_dir/worktree_clean_flight.py" "${LOCK_PREFIX}-clean.flight" "$BASH" "$_wc_entry" "$@"
}

# ``--max-seconds=N``: a positive whole number of seconds, else the argument is refused. Runs in
# _clean_parse_args's scope.
_clean_take_cap() {
  if [[ ! "$1" =~ ^[1-9][0-9]*$ || "${#1}" -gt "$CLEAN_MAX_SECONDS_DIGITS" ]]; then
    echo "ERROR: clean: --max-seconds takes a positive whole number of seconds of at most $CLEAN_MAX_SECONDS_DIGITS digits, got '$1'; nothing was surveyed." >&2
    __r__clean_parse_args=1
    return 0
  fi
  CLEAN_MAX_SECONDS="$1"
}

# The knobs a sweep refuses before it surveys anything. Returns 1, having named the cause, on a bad one.
_clean_check_knobs() {
  if [[ "$CLEAN_PER_SLOT_MUTEX" -eq 1 && ! "$CLEAN_HOLD_BOUND_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: clean: HSTACK_WORKTREE_CLEAN_HOLD_BOUND_SECONDS must be a positive whole number of seconds, got '$CLEAN_HOLD_BOUND_SECONDS'." >&2
    return 1
  fi
  if [[ -n "$survey_nice" && "$CLEAN_PER_SLOT_MUTEX" -ne 1 ]]; then
    echo "ERROR: clean: --low-priority lowers only a top-level clean's unlocked survey; this clean runs inside a mutex transaction, where a lowered priority would hold the mutex every claim waits on for longer. Nothing was surveyed." >&2
    return 1
  fi
  if [[ -n "$CLEAN_MAX_SECONDS" && "$CLEAN_PER_SLOT_MUTEX" -ne 1 ]]; then
    echo "ERROR: clean: --max-seconds caps only a top-level clean, which stops between slots; this clean runs inside a mutex transaction. Nothing was surveyed." >&2
    return 1
  fi
  _clean_check_cursor || return 1
  [[ -n "$CLEAN_MAX_SECONDS" ]] || return 0
  CLEAN_DEADLINE_EPOCH=$(($(date +%s) + CLEAN_MAX_SECONDS))
  CLEAN_SLOTS_DEADLINE_EPOCH="$CLEAN_DEADLINE_EPOCH"
  [[ -z "$CLEAN_CURSOR_FILE" ]] || CLEAN_SLOTS_DEADLINE_EPOCH=$((CLEAN_DEADLINE_EPOCH - CLEAN_MAX_SECONDS / 2))
}

# ``_clean_cap_reached <deadline epoch or empty>``: 0 once that time has come; never when there is none.
_clean_cap_reached() {
  [[ -n "$1" ]] && (($(date +%s) >= $1))
}

# Once the cap is reached, count the slot instead of surveying it. Returns 0 when the slot is skipped. Runs in
# cmd_clean's scope (one iteration of its loop).
_clean_cap_skips_slot() {
  _clean_cap_reached "$CLEAN_SLOTS_DEADLINE_EPOCH" || return 1
  [[ -d "$slot_dir" ]] || return 0
  local sname
  sname="$(_slot_from_lock_dir "$slot_dir")"
  [[ -n "$filter" && "$sname" != "$filter"* ]] || not_surveyed=$((not_surveyed + 1))
  return 0
}

# After the summary line: the cap, when it stopped the sweep before some slots.
_clean_report_cap() {
  [[ "$not_surveyed" -gt 0 ]] || return 0
  echo "clean capped: max_seconds=${CLEAN_MAX_SECONDS} not_surveyed=$not_surveyed; the sweep stopped between slots${CLEAN_CURSOR_FILE:+ at half of its cap, to leave the rest to the merged-PR step}, no removal was cut short, and the next sweep surveys them"
}

# Locked step only: keep every network call out of the mutex. Publication is re-derived from the repository
# (_clean_head_in_remote_tracking), never taken from the caller.
_clean_locked_step_begin() {
  CLEAN_LOCKED_STEP=1
  WORKTREE_DIAG_PR_LOOKUP=skip
}

# clean's locked step only (CLEAN_LOCKED_STEP, rule 2 above): 0 when the slot is on a branch AND a remote-tracking ref
# holds HEAD, so the network is not asked under the mutex. Nothing here comes from the caller: the refs are read from
# the repository. A detached HEAD never takes this shortcut: a remote-tracking ref can outlive its remote branch
# (deleted unmerged, then pruned by the next ``fetch --prune``), and a detached checkout has no branch of its own to
# keep the commit once it is removed. A branch ref does. Everything else (a commit made after the survey, a bare
# detached checkout) returns 1: not proved, so the slot is kept. A git read that FAILS is no answer: it ends the locked step with
# status 2, which is no verdict, so the slot is kept, nothing is removed, and ``clean --auto-safe`` exits non-zero
# (_clean_locked_step_failed) instead of reporting a complete sweep (#6727 review). This runs only in the
# ``clean-locked-slot`` process (CLEAN_LOCKED_STEP), so the exit ends that step alone.
_clean_head_in_remote_tracking() {
  [[ "${CLEAN_LOCKED_STEP:-0}" -eq 1 ]] || return 1
  local holders branch_rc=0 refs_rc=0
  git -C "$1" symbolic-ref --quiet HEAD >/dev/null || branch_rc=$?
  [[ "$branch_rc" -ne 1 ]] || return 1
  if [[ "$branch_rc" -ne 0 ]]; then
    echo "ERROR: clean: cannot read the current branch in '$1' (git symbolic-ref exit $branch_rc); the slot is kept and the sweep stops." >&2
    exit 2
  fi
  holders="$(git -C "$1" for-each-ref --contains HEAD --format='%(refname)' refs/remotes/)" || refs_rc=$?
  if [[ "$refs_rc" -ne 0 ]]; then
    echo "ERROR: clean: cannot read the remote-tracking refs holding HEAD in '$1' (git for-each-ref exit $refs_rc); the slot is not taken as published under the mutex, it is kept and the sweep stops." >&2
    exit 2
  fi
  [[ -n "$holders" ]]
}

# Unlocked survey of a sweep that can release (``--auto-safe``, not ``--dry-run``; CLEAN_PER_SLOT_MUTEX): the survey
# has just proved, over the network, that the remote branch holds HEAD. Record it where the locked step reads it
# without the network: fetch that branch into its remote-tracking ref. A report or a dry run never writes a ref. A
# fetch that fails leaves the publication unprovable: the probe fails (return 2, the cause named on stderr too, since
# the survey keeps only its verdict) and the slot is not released as published. ``--refmap=`` keeps the fetch to the
# one destination named here: without it git also moves every ref the remote's configured fetch mappings name for
# that branch.
_clean_prime_remote_tracking() {
  local wt_path="$1" remote="$2" remote_ref="$3" secs="$4" out rc=0
  [[ "${CLEAN_PER_SLOT_MUTEX:-0}" -eq 1 && "${auto_safe:-0}" -eq 1 && "${dry_run:-0}" -eq 0 \
     && "$remote_ref" == refs/heads/* ]] || return 0
  out="$(_worktree_fetch_bounded "$secs" -C "$wt_path" fetch --refmap= --no-tags --no-write-fetch-head -- \
    "$remote" "+${remote_ref}:refs/remotes/${remote}/${remote_ref#refs/heads/}" 2>&1)" || rc=$?
  [[ "$rc" -eq 0 ]] && return 0
  _set_unpublished_probe_error "cannot record remote '$remote' ref '$remote_ref' for worktree '$wt_path' (git fetch exit $rc): $out"
  echo "WARNING: clean: cannot record remote '$remote' ref '$remote_ref' for worktree '$wt_path' (git fetch exit $rc), so its publication stays unproved and it is not released as published: $out" >&2
  return 2
}

# Unlocked survey only: hand a slot it read as releasable to ``clean-locked-slot`` under the mutex, bounded by
# CLEAN_HOLD_BOUND_SECONDS (the clock starts when the mutex is acquired, not while waiting for it). The step gets
# the slot name and the lock fingerprint the survey read, and nothing about publication: it re-derives that. The
# mutex is released when the step exits. Called in place, so it runs in _clean_release_if_auto_safe's scope.
_clean_release_under_slot_mutex() {
  local rc=0
  locked_line="$(python3 "$_wc_dir/worktree_mutation_lock.py" --exec-bounded "$CLEAN_HOLD_BOUND_SECONDS" \
    "$BASH" "$_wc_entry" clean-locked-slot "$sname" "$initial_fingerprint")" || rc=$?
  case "$rc" in
    0) released=$((released + 1)); action="release" ;;
    3) refused=$((refused + 1)); action="keep-revalidation-refused" ;;
    4) action="keep-revalidation-kept" ;;
    "$CLEAN_PRESERVE_FAILED_RC") refused=$((refused + 1)); action="keep-preserve-failed"; preserve_failed=1 ;;
    *) _clean_locked_step_failed "$rc" ;;
  esac
  return 0
}

# The locked step ended with something other than a verdict: name the slot and end the sweep.
_clean_locked_step_failed() {
  local rc="$1"
  locked_line=""
  refused=$((refused + 1))
  __r__clean_abort="$rc"
  if [[ "$rc" -eq 124 ]]; then
    action="abort-hold-bound-exceeded"
    echo "ERROR: clean --auto-safe: slot '$sname' ($wt_path) held the worktree mutation mutex longer than the ${CLEAN_HOLD_BOUND_SECONDS}s bound (HSTACK_WORKTREE_CLEAN_HOLD_BOUND_SECONDS); its locked re-validation/removal was stopped, the mutex released and the sweep ended without touching later slots. The slot's lock dir is kept: inspect '$wt_path' before re-running." >&2
  else
    action="abort-locked-step-failed"
    echo "ERROR: clean --auto-safe: the locked step for slot '$sname' ($wt_path) ended with status $rc, which is not a verdict (0 released, 3 refused, 4 kept, $CLEAN_PRESERVE_FAILED_RC preserve failed); the sweep ended without touching later slots." >&2
  fi
  return 0
}
