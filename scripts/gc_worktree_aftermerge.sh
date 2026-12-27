#!/usr/bin/env bash
# Sourced by gc-merged-pr-worktrees.sh: free a worktree a fixed time AFTER its PR merged or closed (hstack#4316).
#
# Operator, 2026-11-14 ~16:03 Paris: a worktree is freed automatically one hour after its PR merges
# (recorded as DECIDED on QuantTradingPoule#18222). Under --free-after-merge-hours N a worktree whose branch's PR has
# been MERGED or CLOSED for at least N hours is removed when ALL of these hold, and reported otherwise:
#
#   * no live process has its cwd or an open file inside it, and a live claim pid that names it leaves nothing in it
#     but the claim's own metadata (hstack#6102: a live session's untracked or ignored file keeps the tree);
#   * no uncommitted TRACKED change. Untracked leftovers (a `.agent-progress/` folder, a PROGRESS.md) do not block
#     it, which is why this mode asks git to remove with --force (git still refuses a LOCKED worktree under a single
#     --force); the tracked-clean check below is therefore the guard, and the locked step re-reads it;
#   * it is not the main checkout (the driver never offers it) and its branch is not checked out in another worktree;
#   * the commit checked out IS the PR head or is contained in the base: the PR verdict speaks for it, the same
#     rule every other removal here has (a reused branch's new commit is kept);
#   * the PR state and the time it finished could be READ. An unreadable state keeps the tree and names why.
#
# A keep marker (`.<name>-keep`) protects a tree until that point and NOT past it. Which markers expire is a LIST of
# globs, --after-merge-markers (default `.*-keep`: the canonical `.hstack-keep` and every consumer's own spelling). A
# marker the list does not name keeps protecting.
#
# Contract for the caller: gc_sweep_lib.sh, gc_worktree_verdict.sh, gc_worktree_occupancy.sh and
# gc_worktree_reclaim.sh are sourced; `dispose`, `note_kept` and WORKTREE_LIST come from the driver.

FREE_AFTER_MERGE_HOURS=0
AFTER_MERGE_MARKERS='.*-keep'
# 1 while the removal being authorised or run is an after-merge one: git removes with --force, and the locked
# re-read ignores markers and untracked files (it still reads tracked changes and processes).
AFTER_MERGE_FORCE=0
# 1 when classify_worktree_pr already ran for this worktree, so resolve_pr_state does not ask GitHub twice.
PR_PRERESOLVED=0

# 0 = the PR finished at least FREE_AFTER_MERGE_HOURS ago, 1 = not yet, 2 = the finish time could not be read.
after_merge_elapsed_state() {
  case "$PR_FINISHED_AT" in
    ''|*[!0-9]*|0) return 2 ;;
  esac
  [ $(( $(date +%s) - PR_FINISHED_AT )) -ge $(( FREE_AFTER_MERGE_HOURS * 3600 )) ] || return 1
}

# 0 when basename $1 matches a glob of the --after-merge-markers list.
marker_in_after_merge_list() {
  local name="$1" glob
  local -a globs
  # `read -a` splits on the commas without pathname expansion: an unquoted `for glob in $list` would expand a glob
  # against the caller's working directory before the marker was ever compared with it.
  IFS=',' read -r -a globs <<<"$AFTER_MERGE_MARKERS"
  for glob in "${globs[@]}"; do
    # shellcheck disable=SC2254
    case "$name" in $glob) return 0 ;; esac
  done
  return 1
}

# 0 when every `.<name>-keep` marker at the root of $1 (or none) is one that expires after merge.
after_merge_markers_expire() {
  local file
  for file in "$1"/.*-keep; do
    [ -e "$file" ] || [ -L "$file" ] || continue
    marker_in_after_merge_list "${file##*/}" || return 1
  done
  return 0
}

# 0 when another worktree has $2 checked out (the worktree list is the sweep's own materialised copy).
branch_checked_out_elsewhere() {
  local path="$1" branch="$2" other other_branch other_lock
  while IFS= read -r -d '' other && IFS= read -r -d '' other_branch && IFS= read -r -d '' other_lock; do
    if [ "$other" != "$path" ] && [ "$other_branch" = "$branch" ]; then
      return 0
    fi
  done <"$WORKTREE_LIST"
  return 1
}

# Prints dirty / ignored-files / status-unreadable and returns 0 when the worktree has a TRACKED change, holds
# git-ignored content (a local .env) while REAP_IGNORED is not 1, or its state cannot be read. Untracked leftovers do
# not count here (the untracked-files=no option after porcelain_status's own `all` wins). Among the ignored files the
# claim's own metadata and keep markers (judged by after_merge_markers_expire) do not count either. The survey, the
# locked recheck and the tombstone recheck all read this (hstack#6280: the after-merge path deleted ignored data
# that dirty_reason keeps on every other path).
tracked_dirty_reason() {
  local out
  out="$(porcelain_status "$1" --untracked-files=no)" || { printf 'status-unreadable'; return 0; }
  if [ -n "$out" ]; then
    printf 'dirty'
    return 0
  fi
  [ "$REAP_IGNORED" -eq 1 ] && return 1
  out="$(porcelain_status "$1" --ignored -- . \
    ":(top,exclude,literal)$GC_CLAIM_PID_FILE" \
    ':(top,exclude,literal).hstack-session-token' \
    ':(top,exclude,literal).claude/scheduled_tasks.lock' \
    ':(top,exclude,glob).*-keep')" || { printf 'status-unreadable'; return 0; }
  case "$out" in
    '!! '*|*$'\n''!! '*) printf 'ignored-files'; return 0 ;;
  esac
  return 1
}

# The occupancy vetoes that are not markers: a claim still populating the slot, a process in the tree. $2 is full|cwd.
# A live RECORDED claim pid alone no longer vetoes here: this mode runs only past the grace (FREE_AFTER_MERGE_HOURS,
# at least 1 h after the PR merged or closed), and a long-lived main session holding a merged slot vetoed its reap for
# days (measured 2026-12-07). The claim is released with a logged reason (after_merge_dispose) and the session can
# claim again, but ONLY when the tree holds nothing beyond the claim's own metadata (hstack#6102): a live session's
# untracked or ignored file (a PROGRESS.md it will read again) keeps the tree. A tracked change, a process in the
# tree and every unmerged tree still keep it.
occupancy_unmarked_reason() {
  after_merge_claim_reason "$1" && return 0
  occupancy_process_reason "$1" "$2"
}

# Prints claimed / occupancy-unprovable / status-unreadable and returns 0 when the claim still vetoes after the
# grace. Runs in the survey AND in the locked re-read, so work written while the removal waited is seen.
after_merge_claim_reason() {
  local reason
  occupancy_populating_reason "$1" && return 0
  reason="$(occupancy_claim_pid_reason "$1")" || return 1
  if [ "$reason" = claimed ]; then
    live_claim_work_reason "$1"
    return
  fi
  printf '%s' "$reason"
}

# A live claim's tree: prints claimed and returns 0 when it holds any untracked, ignored or changed file other than
# the claim metadata (hstack#6102: open file descriptors never prove a closed file disposable); prints
# status-unreadable when git cannot say. Returns 1 only for a tree whose sole contents are what the claim wrote.
live_claim_work_reason() {
  local contents
  contents="$(porcelain_status "$1" --ignored -- . \
    ":(top,exclude,literal)$GC_CLAIM_PID_FILE" \
    ':(top,exclude,literal).hstack-session-token' \
    ':(top,exclude,literal).claude/scheduled_tasks.lock')" || { printf 'status-unreadable'; return 0; }
  [ -n "$contents" ] || return 1
  printf 'claimed'
}

GC_CLAIMS_RELEASED=0

# The after-merge removal. A live recorded claim pid read before it is counted and logged as released only once an
# applied removal is confirmed (``removed`` grew): a dry run, a refusal or an unverified outcome releases nothing.
after_merge_dispose() {
  local path="$1" branch="$2" before="$removed" pid=""
  [ "$APPLY" -eq 1 ] && pid="$(after_merge_live_pid "$path")"
  AFTER_MERGE_FORCE=1
  dispose "$path" "$branch" "$PR_STATE-${FREE_AFTER_MERGE_HOURS}h"
  AFTER_MERGE_FORCE=0
  [ -n "$pid" ] && [ "$removed" -gt "$before" ] || return 0
  GC_CLAIMS_RELEASED=$((GC_CLAIMS_RELEASED + 1))
  log "RELEASE-CLAIM  $path ($branch): removed although claim pid $pid was alive, the PR finished over ${FREE_AFTER_MERGE_HOURS} h ago; the session can claim again"
}

# The recorded claim pid, read ONCE and printed only when that same pid is alive: a heartbeat rewriting the file
# between two reads can neither drop a release nor report a pid nobody probed (review of #5960).
after_merge_live_pid() {
  local file="$1/$GC_CLAIM_PID_FILE" pid err
  [ -e "$file" ] || return 0
  if ! pid="$(tr -d '[:space:]' <"$file" 2>&1)"; then
    warn claim-pid-unreadable "$1" "cannot read $file for the release report: $pid"
    return 0
  fi
  [ -z "$pid" ] || [ "$pid" = 0 ] || [ "$pid" = 1 ] && return 0  # 0 and process 1 name no holder
  if ! [[ "$pid" =~ ^[1-9][0-9]{0,9}$ ]] || [ "$pid" -le 1 ]; then
    warn claim-pid-malformed "$1" "$file holds '$pid', so the released claim pid could not be established"
  elif err="$(kill -0 "$pid" 2>&1)"; then
    printf '%s' "$pid"
  elif [[ "$err" != *"No such process"* ]]; then
    warn claim-pid-unprovable "$1" "kill -0 $pid from $file could not decide for the release report: $err"
  fi
  return 0
}

claim_release_json() { printf '"claims_released":%d,' "$GC_CLAIMS_RELEASED"; }
claim_release_log() { log "claims released after merge: $GC_CLAIMS_RELEASED"; }

# The locked step's last read of the worktree, by kind of removal: prints the keep reason and returns 0 to keep it.
# An after-merge removal re-reads the markers too, against the SAME list the survey used (AFTER_MERGE_MARKERS travels
# to the locked step): a marker the list does not name, created while the removal waited for the mutex, protects.
locked_recheck_reason() {
  if [ "$AFTER_MERGE_FORCE" -eq 1 ]; then
    occupancy_unmarked_reason "$1" cwd && return 0
    after_merge_markers_expire "$1" || { printf 'keep-marker'; return 0; }
    tracked_dirty_reason "$1"
  else
    occupancy_reason "$1" cwd || dirty_reason "$1"
  fi
}

# Every veto that survives the grace period. Records the keep and returns 1 when one applies.
after_merge_vetoes_clear() {
  local path="$1" branch="$2" reason
  # The process probe (lsof +D walks the tree) goes last: every cheaper veto first.
  if ! after_merge_markers_expire "$path"; then
    note_kept keep-marker "$path" "$branch"
  elif reason="$(tracked_dirty_reason "$path")"; then
    note_kept "$reason" "$path" "$branch"
  elif branch_checked_out_elsewhere "$path" "$branch"; then
    note_kept branch-elsewhere "$path" "$branch"
  elif recent_activity_vetoes "$path" "$branch"; then
    return 1
  elif reason="$(occupancy_unmarked_reason "$path" full)"; then
    note_kept "$reason" "$path" "$branch"
  else
    return 0
  fi
  return 1
}

# The after-merge verdict for one worktree. Returns 0 having handled it (removed or kept, recorded); 1 when the PR
# is not MERGED or CLOSED, so the ordinary verdicts decide. The PR answer is kept for them (PR_PRERESOLVED).
consider_after_merge() {
  local path="$1" branch="$2" elapsed=0
  classify_worktree_pr "$path" "$branch"
  case "$PR_STATE" in
    MERGED|CLOSED) ;;
    *) PR_PRERESOLVED=1; return 1 ;;
  esac
  after_merge_elapsed_state || elapsed=$?
  if [ "$elapsed" -eq 2 ]; then
    warn pr-finish-unreadable "$branch" "the PR is $PR_STATE but gh returned no readable merge/close time (observed: '${PR_FINISHED_AT}'), so the ${FREE_AFTER_MERGE_HOURS} h grace cannot be judged"
    note_kept pr-finish-unreadable "$path" "$branch"
  elif [ "$elapsed" -eq 1 ]; then
    note_kept merged-recently "$path" "$branch"
  elif authorize_or_keep "$path" "$branch" && after_merge_vetoes_clear "$path" "$branch"; then
    after_merge_dispose "$path" "$branch"
  fi
  return 0
}
