#!/usr/bin/env bash
# Sourced by gc-merged-pr-worktrees.sh: KEEP a merged PR's worktree that was ACTIVE within the reap grace.
#
# Downstream incident (2026-12-18): the disk self-heal's merged-PR reap removed a worktree three minutes after its
# PR merged, while the agent was still working in it on its next PR. Its claim was released, no process sat in it
# (an agent between two tool calls holds none) and its HEAD was still the merged head, so every veto read it as free;
# the agent's next command fell back to the shared checkout. So a tree the PR verdict would remove is kept, with the
# reason recent-activity, when within the last N minutes a file in it changed, its git index, HEAD or reflog changed,
# or the worktree event log recorded the release of its claim (gc_recent_activity.py holds the three rules). A tree
# whose activity cannot be read is kept as activity-unprovable and makes the sweep INCOMPLETE: doubt never deletes.
# A tree idle past the grace is reaped exactly as before. Both removal paths ask: the ordinary one (occupancy_dispose)
# and the after-merge one (after_merge_vetoes_clear). The locked step does not re-walk the tree: the mutex is never
# held across a tree walk (gc_worktree_occupancy.sh).
#
# N: HSTACK_WORKTREE_REAP_GRACE_MINUTES when set, else ``worktrees.reap_grace_minutes`` of the main checkout's
# ``.hstack.yaml`` (the base: that checkout stays on the default branch), else 30. 0 turns the guard off.

GC_REAP_GRACE_MINUTES=""
# Nine digits at most (gc_recent_activity.py MAX_GRACE_MINUTES): a longer number overflows bash's integer compare.
GC_REAP_GRACE_PATTERN='^(0|[1-9][0-9]{0,8})$'
skipped_recent_activity=0
skipped_activity_unprovable=0
GC_ACTIVITY_PATHS=()
GC_ACTIVITY_UNPROVABLE_PATHS=()

# recent_activity_start <main checkout>: resolve the grace once per sweep; a malformed value stops the sweep (exit 2).
recent_activity_start() {
  local out rc=0 env_grace="${HSTACK_WORKTREE_REAP_GRACE_MINUTES:-}"
  if [ -n "$env_grace" ]; then
    [[ "$env_grace" =~ $GC_REAP_GRACE_PATTERN ]] \
      || die "HSTACK_WORKTREE_REAP_GRACE_MINUTES must be a whole number of minutes from 0 (off) to 999999999, got '$env_grace'" 2
    GC_REAP_GRACE_MINUTES="$env_grace"
    return 0
  fi
  out="$(python3 "$_self_dir/gc_recent_activity.py" grace --config "$1/.hstack.yaml" 2>&1)" || rc=$?
  [ "$rc" -eq 0 ] && [[ "$out" =~ $GC_REAP_GRACE_PATTERN ]] \
    || die "cannot resolve worktrees.reap_grace_minutes (rc=$rc): $out; no worktree was examined" 2
  GC_REAP_GRACE_MINUTES="$out"
}

# recent_activity_vetoes <path> <branch>: records the keep and returns 0 when the tree was active within the grace or
# its activity cannot be read; returns 1 when it has been idle for the whole grace, or the grace is 0 (off).
# A worktree with a cut read is counted as not judged (note_kept), so it is in neither list of paths here.
recent_activity_vetoes() {
  local path="$1" branch="$2" out rc=0 detail
  [ -n "$GC_REAP_GRACE_MINUTES" ] || die "internal error: recent_activity_start did not run before the survey"
  [ "$GC_REAP_GRACE_MINUTES" != 0 ] || return 1
  out="$(python3 "$_self_dir/gc_recent_activity.py" check --path "$path" \
    --grace-minutes "$GC_REAP_GRACE_MINUTES" 2>&1)" || rc=$?
  case "$rc:$out" in
    0:clear) return 1 ;;
    0:recent\ *)
      detail="${out#recent }"
      note_kept recent-activity "$path" "$branch"
      log "      active within the ${GC_REAP_GRACE_MINUTES} min reap grace: $detail"
      [ "$GC_WORKTREE_OUTCOME" = kept:not-judged ] || GC_ACTIVITY_PATHS+=("$path") ;;
    *)
      detail="${out#unprovable }"
      [ "$rc" -eq 0 ] || detail="gc_recent_activity.py failed (rc=$rc): $out"
      warn activity-unprovable "$path" "its last activity could not be read: $detail; kept"
      note_kept activity-unprovable "$path" "$branch"
      log "      its last activity could not be read, so it is kept: $detail"
      [ "$GC_WORKTREE_OUTCOME" = kept:not-judged ] || GC_ACTIVITY_UNPROVABLE_PATHS+=("$path") ;;
  esac
  return 0
}

# A JSON array of the paths given, each escaped.
_activity_paths_json() {
  local path sep=""
  for path in "$@"; do
    printf '%s"%s"' "$sep" "$(json_escape "$path")"
    sep=","
  done
}

# The empty-array expansions below are written for bash 3.2's ``set -u`` (macOS /bin/bash).
recent_activity_json() {
  printf '"reap_grace_minutes":%d,"kept_recent_activity":%d,"kept_recent_activity_paths":[%s],' \
    "$GC_REAP_GRACE_MINUTES" "$skipped_recent_activity" "$(_activity_paths_json ${GC_ACTIVITY_PATHS[@]+"${GC_ACTIVITY_PATHS[@]}"})"
  printf '"kept_activity_unprovable":%d,"kept_activity_unprovable_paths":[%s],' \
    "$skipped_activity_unprovable" "$(_activity_paths_json ${GC_ACTIVITY_UNPROVABLE_PATHS[@]+"${GC_ACTIVITY_UNPROVABLE_PATHS[@]}"})"
}

recent_activity_log() {
  log "kept for activity within the ${GC_REAP_GRACE_MINUTES} min reap grace: $skipped_recent_activity; activity unreadable: $skipped_activity_unprovable"
}
