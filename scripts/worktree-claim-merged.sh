# shellcheck shell=bash
# worktree-claim helpers: free the worktrees of merged or closed PRs from the hourly reclaim (hstack#4316).
# Sourced by worktree-claim-clean.sh.
#
# Operator, 2026-11-14 ~16:03 Paris: a worktree is freed automatically one hour after its PR merges
# (recorded as DECIDED on QuantTradingPoule#18222). The top-level `clean --auto-safe` that the hourly host
# reclaim tick runs hands the repository to gc-merged-pr-worktrees.sh --free-after-merge-hours, which removes a
# worktree whose PR has been MERGED or CLOSED for that long (rules and refusals: gc_worktree_aftermerge.sh), and
# then drops the claim locks whose slot directory is gone. It runs only for an unfiltered, unlocked sweep started
# as the `clean` command: the `clean` a claim runs for itself must not wait on GitHub.
#
# <PREFIX>_WORKTREE_FREE_AFTER_MERGE_HOURS / HSTACK_WORKTREE_FREE_AFTER_MERGE_HOURS sets the grace (default 1;
# 0 turns the step off). A step that fails or cannot decide every worktree fails the sweep, naming the cause.

# 1 only for the `clean` the operator or the tick runs as a command. The `clean` a claim runs to make room for itself
# never asks GitHub, and its failure must not stop the claim.
CLEAN_RUNS_MERGED_STEP=0
# Exit status of a sweep whose merged-PR step failed (the slot sweep itself still finished).
CLEAN_MERGED_FAILED_RC=6
DEFAULT_FREE_AFTER_MERGE_HOURS=1

# Run the merged-PR step when this sweep is the unlocked, unfiltered --auto-safe one. Runs in cmd_clean's scope
# (filter, auto_safe, dry_run). Returns 0 when it did not run or finished, CLEAN_MERGED_FAILED_RC otherwise.
_clean_free_after_merge() {
  local hours gc rc=0
  [[ "$CLEAN_RUNS_MERGED_STEP" -eq 1 && "$CLEAN_PER_SLOT_MUTEX" -eq 1 && "$auto_safe" -eq 1 && -z "$filter" ]] || return 0
  hours="$(resolve_first_nonempty_env "${repo_env_prefix}_WORKTREE_FREE_AFTER_MERGE_HOURS" HSTACK_WORKTREE_FREE_AFTER_MERGE_HOURS "$DEFAULT_FREE_AFTER_MERGE_HOURS")"
  if [[ ! "$hours" =~ ^(0|[1-9][0-9]*)$ ]]; then
    echo "ERROR: clean: ${repo_env_prefix}_WORKTREE_FREE_AFTER_MERGE_HOURS (or HSTACK_WORKTREE_FREE_AFTER_MERGE_HOURS) must be a whole number of hours (0 = off), got '${hours}'; the merged-PR step did not run." >&2
    return "$CLEAN_MERGED_FAILED_RC"
  fi
  [[ "$hours" -gt 0 ]] || return 0
  gc="$_wc_dir/gc-merged-pr-worktrees.sh"
  if [[ ! -f "$gc" ]]; then
    echo "ERROR: clean: $gc is not installed beside worktree-claim.sh, so worktrees of merged PRs were not freed." >&2
    return "$CLEAN_MERGED_FAILED_RC"
  fi
  if _clean_cap_reached "$CLEAN_DEADLINE_EPOCH"; then
    echo "clean merged: not run: this sweep's --max-seconds=${CLEAN_MAX_SECONDS} cap was reached during the slot sweep; the next sweep frees the worktrees of merged PRs"
    return 0
  fi
  echo "clean merged: freeing worktrees whose PR has been merged or closed for ${hours} h (dry_run=${dry_run})"
  _clean_run_merged_step "$gc" "$hours" || rc=$?
  [[ "$rc" -eq 0 ]] || echo "ERROR: clean: the merged-PR step ended with status $rc (gc-merged-pr-worktrees.sh: 1 = it could not decide or reclaim every worktree, see the WARN lines above); the slot sweep is complete." >&2
  [[ "$rc" -eq 0 ]] || return "$CLEAN_MERGED_FAILED_RC"
}

# The collector, then (unless --dry-run) the sweep of claim locks whose slot directory it removed. Both stdout
# streams go to the sweep's own output, so the tick's log carries every line.
_clean_run_merged_step() {
  local gc="$1" hours="$2" lock_tmpdir="${HSTACK_WORKTREE_LOCK_TMPDIR:-/tmp}"
  local -a args=(--repo-root "$REPO" --free-after-merge-hours "$hours")
  [[ "$dry_run" -eq 1 ]] || args+=(--apply)
  # The sweep's cap reaches the collector as its deadline, checked between its worktrees only.
  [[ -z "$CLEAN_DEADLINE_EPOCH" ]] || args+=(--deadline-epoch "$CLEAN_DEADLINE_EPOCH")
  bash "$gc" "${args[@]}" || return $?
  [[ "$dry_run" -eq 1 ]] || bash "$_wc_dir/gc-stale-worktree-locks.sh" "$lock_tmpdir" --min-age-hours 1
}
