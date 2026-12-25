#!/usr/bin/env bash
# Sourced by gc-merged-pr-worktrees.sh: WHERE the sweep holds the host-wide
# worktree mutation mutex (hstack#2981). Split out beside gc_worktree_reclaim.sh
# at the fleet file-size cap.
#
# The sweep holds NO mutex while it surveys. The slow part of a run -- one
# ``gh pr list`` NETWORK call per worktree, ``git status --untracked-files=all``
# and ``du`` -- is all read-only, and holding the mutex across it starved every
# ``worktree-claim.sh claim`` on the host for the length of the sweep. A dry run
# never takes it at all.
#
# Each worktree the survey AUTHORISED is handed to ``--locked-remove``, a
# re-execution of the driver under the mutex for that one path, bounded by
# HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS. What re-validates there is
# not the PR state -- re-querying GitHub under the mutex is exactly the cost
# this file exists to avoid -- but the thing the PR verdict is ABOUT: the
# commit. Every authorisation in gc_worktree_verdict-pr.sh is tied to the HEAD
# commit it read (``AUTHORIZED_HEAD``): the commit WAS the PR head, or is
# already contained in the base. A PR verdict about a commit does not go stale
# while that commit stays checked out, so the locked step removes only when
# the worktree still exists, its HEAD is still that commit, and a fresh
# ``dirty_reason`` still finds nothing to keep (tracked, untracked and, unless
# --reap-ignored, ignored content). Anything else is a KEEP named with its
# reason. git itself still refuses a locked or dirty worktree at the removal.
#
# The locked step does NOT delete (hstack#5444): it moves the re-validated
# worktree to a tombstone, and git's own removal of the tombstone runs after the
# mutex is released (gc_worktree_tombstone.sh). A delete that outran the bound
# was stopped part way and left a half-deleted checkout at the worktree's path.
#
# Started inside a caller's transaction (the mutex context is inherited), the
# same step runs in-process under the mutex the caller already holds.

# The longest one candidate's locked step may hold the mutex. UNVALIDATED: the
# 300s bound ``worktree-claim.sh clean`` uses; the step is one rev-parse, two
# ``git status``, one ``lsof`` and one ``git worktree move`` (measured on a consumer's
# Mac at load 28, 2026-11-29: about 2.5 s together).
GC_HOLD_BOUND_SECONDS="${HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS:-300}"
GC_LOCKED_BY_CALLER=0

# Called once by the driver before the survey: take nothing, but verify an
# inherited transaction (whose candidates are then removed in-process) and
# reject a bad bound even when no worktree turns out to be a candidate.
gc_locking_start() {
  if [[ -n "${HSTACK_WORKTREE_MUTATION_FD+x}" || -n "${HSTACK_WORKTREE_MUTATION_PID+x}" ]]; then
    _worktree_mutation_start "$@" || exit 1
    GC_LOCKED_BY_CALLER=1
  fi
  [[ "$GC_HOLD_BOUND_SECONDS" =~ ^[1-9][0-9]*$ ]] \
    || die "HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS must be a positive whole number of seconds, got '$GC_HOLD_BOUND_SECONDS'" 2
}

# An internal entry point is not authorisation: ``--locked-remove`` takes any argv, so
# the path must be a LINKED worktree registered in <root> (never the main checkout,
# which is the first ``git worktree list`` entry). A list that cannot be read fails
# closed and is recorded as a warning.
gc_is_linked_worktree() {
  local root="$1" path="$2" raw err rc=0 attr first=1
  raw="$(scratch_file)"
  err="$(scratch_file)"
  # ``-z`` and a NUL-delimited read, like the survey's ``list_worktrees``: a path may hold a
  # newline, and a captured string or a line read would split it into two bogus entries.
  # A file, not a pipe: under pipefail an early-exiting reader SIGPIPEs the writer.
  git -C "$root" worktree list --porcelain -z >"$raw" 2>"$err" || rc=$?
  if [ "$rc" -ne 0 ]; then
    warn worktree-list-unreadable "$path" "git -C $root worktree list --porcelain -z failed (rc=$rc): $(tr '\n' ' ' <"$err")"
    rm -f "$raw" "$err"
    return 1
  fi
  rc=1
  while IFS= read -r -d '' attr; do
    case "$attr" in
      "worktree $path") [ "$first" -eq 0 ] && rc=0; break ;;
      "worktree "*) first=0 ;;
    esac
  done <"$raw"
  rm -f "$raw" "$err"
  [ "$rc" -eq 0 ] && return 0
  warn not-a-linked-worktree "$path" "refusing to remove it: it is not a linked worktree registered in $root"
  return 1
}

# Print the branch checked out in <path> NOW, in the survey's form: the short
# name, or DETACHED. A read error (anything but "not on a branch") is recorded
# as a warning and returns 1, so the caller keeps the worktree.
worktree_branch_now() {
  local path="$1" ref rc=0
  ref="$(git -C "$path" symbolic-ref -q HEAD 2>&1)" || rc=$?
  case "$rc" in
    0) printf '%s' "${ref#refs/heads/}" ;;
    1) printf 'DETACHED' ;;
    *)
      warn branch-unreadable "$path" "git symbolic-ref -q HEAD failed (rc=$rc): $ref"
      return 1
      ;;
  esac
}

# The locked step's body; the caller holds the mutex. Prints the outcome on
# its first line -- detached, refused, unverified, gone or kept:<reason> --
# and GC_RECLAIM_DETAIL after it (for detached, the tombstone path).
gc_locked_remove_body() {
  local root="$1" path="$2" expected="$3" expected_branch="$4" head branch reason
  if [ ! -d "$path" ]; then
    printf 'gone\n'
    return 0
  fi
  if ! gc_is_linked_worktree "$root" "$path"; then
    printf 'kept:undetermined\n'  # not a linked worktree of root
    return 0
  fi
  if ! head="$(worktree_head "$path")"; then
    printf 'kept:undetermined\n'
    return 0
  fi
  if ! branch="$(worktree_branch_now "$path")"; then
    printf 'kept:undetermined\n'
    return 0
  fi
  # The PR verdict is about the surveyed BRANCH at the surveyed commit. A switch to
  # another branch (or to/from a detached HEAD) at the SAME commit is a different
  # checkout that verdict never spoke for, so it is kept like a new commit is.
  if [ "$head" != "$expected" ] || [ "$branch" != "$expected_branch" ]; then
    printf 'kept:commit-unverified\n'
    return 0
  fi
  # A cut read keeps the worktree whatever the others answered (gc_worktree_read_bound.sh, hstack#7502).
  if reason="$(locked_recheck_reason "$path")" || [ -s "${GC_READS_CUT_FILE:-}" ]; then
    printf 'kept:%s\n' "${reason:-undetermined}"
    return 0
  fi
  gc_detach_worktree "$root" "$path"
  printf '%s\n%s' "$GC_RECLAIM_STATE" "$GC_RECLAIM_DETAIL"
}

# ``--locked-remove <repo-root> <path> <head> <branch> <reap-ignored> <quiet> <problems-file>``:
# internal to the sweep, re-executed under the mutex by ``gc_locked_remove``.
# Its warnings go to the PARENT's problems file, so they count toward the
# sweep's INCOMPLETE verdict exactly as an in-process warning would.
gc_locked_remove_main() {
  [ $# -eq 13 ] && [[ "$4" =~ ^[0-9a-f]{40,64}$ ]] && [ -n "$5" ] && [ -f "$8" ] && [ -f "$9" ] && [ -f "${10}" ] \
    || die "--locked-remove is internal: expected <repo-root> <path> <head> <branch> <reap-ignored> <quiet> <problems-file> <marker-proof> <marker-report> <stale-days> <after-merge-force> <after-merge-markers>, got $(($# - 1)) argument(s)" 2
  _worktree_mutation_start "$@" || exit 1
  rm -f "$GC_PROBLEMS_FILE"
  REAP_IGNORED="$6"
  QUIET="$7"
  GC_PROBLEMS_FILE="$8"
  GC_MARKER_PROOF_FILE="$9"
  GC_MARKER_REPORT_FILE="${10}"
  KEEP_MARKER_STALE_DAYS="${11}"
  AFTER_MERGE_FORCE="${12}"
  AFTER_MERGE_MARKERS="${13}"
  # shellcheck disable=SC2034  # read by gc_worktree_read_bound.sh: this step's reads are limited too
  GC_READ_PATH="$3"
  gc_locked_remove_body "$2" "$3" "$4" "$5"
  exit 0
}

# Inside a caller's transaction an after-merge disposal of <path> <branch> <state> is deferred BEFORE its detach:
# its untracked leftovers would make the tombstone one no later sweep may finish, while at its own path the next
# sweep authorizes it again (#5446 review). Returns 0 having deferred it, 1 otherwise. AFTER_MERGE_FORCE belongs to
# gc_worktree_aftermerge.sh; a sweep that never sourced it is no after-merge disposal (as in gc_worktree_reclaim.sh).
gc_defer_caller_after_merge() {
  [ "$GC_LOCKED_BY_CALLER" -eq 1 ] && [ "${AFTER_MERGE_FORCE:-0}" -eq 1 ] || return 1
  GC_WORKTREE_OUTCOME=deferred
  log "DEFERRED $3  $1 ($2): an after-merge disposal waits, at its own path, for a sweep outside the caller's mutation transaction"
}

# Detach one authorised worktree under the mutex, delete its tombstone after
# it, and record what happened. Always returns 0: a locked step that ended
# without a verdict is a recorded problem (the sweep is INCOMPLETE) and the
# worktree is left as it was; the sweep goes on to the later worktrees.
gc_locked_remove() {
  local path="$1" branch="$2" state="$3" size_kb="$4" out rc=0
  gc_defer_caller_after_merge "$path" "$branch" "$state" && return 0
  if [ "$GC_LOCKED_BY_CALLER" -eq 1 ]; then
    out="$(gc_locked_remove_body "$REPO_ROOT" "$path" "$AUTHORIZED_HEAD" "$branch")" || rc=$?
  else
    out="$(python3 "$_self_dir/worktree_mutation_lock.py" --exec-bounded "$GC_HOLD_BOUND_SECONDS" \
      "$BASH" "$_self_dir/gc-merged-pr-worktrees.sh" --locked-remove "$REPO_ROOT" "$path" \
      "$AUTHORIZED_HEAD" "$branch" "$REAP_IGNORED" "$QUIET" "$GC_PROBLEMS_FILE" \
      "$GC_MARKER_PROOF_FILE" "$GC_MARKER_REPORT_FILE" "$KEEP_MARKER_STALE_DAYS" "$AFTER_MERGE_FORCE" "$AFTER_MERGE_MARKERS")" || rc=$?
  fi
  if [ "$rc" -ne 0 ] || [ -z "$out" ]; then
    warn locked-step-failed "$path" \
      "the locked re-validation/detach ended with status $rc (124 = it held the mutex past the ${GC_HOLD_BOUND_SECONDS}s bound, HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS) and no verdict; it was not removed by this sweep (had its move to a tombstone completed, the next sweep finishes that tombstone), and the sweep went on to the later worktrees"
    GC_WORKTREE_OUTCOME=failed
    return 0
  fi
  if [ "${out%%$'\n'*}" = detached ] && [ "$GC_LOCKED_BY_CALLER" -eq 1 ]; then
    GC_WORKTREE_OUTCOME=deferred
    log "DEFERRED $state  $path ($branch): moved to the tombstone ${out#*$'\n'}; its delete waits for a sweep outside the caller's mutation transaction"
    return 0
  fi
  if [ "${out%%$'\n'*}" = detached ]; then
    gc_reap_tombstone "$path" "$branch" "$state" "$size_kb" "${out#*$'\n'}"
    return 0
  fi
  gc_record_locked_outcome "$path" "$branch" "$state" "$size_kb" "$out"
}

# Append the reap of <path> (<size_kb> private KiB, empty when unmeasured) to the per-host worktree event log
# (programme actor-budgets-2026-12, row 1). A failed write warns naming the log and never fails the sweep.
# Every variable is read with a default: a harness that sources only these parts runs under ``set -u``.
# The writer sits beside this file; made absolute, since the sweep changes directory.
GC_EVENTS_DIR="${BASH_SOURCE[0]%/*}"
[ "$GC_EVENTS_DIR" != "${BASH_SOURCE[0]}" ] || GC_EVENTS_DIR=.
case "$GC_EVENTS_DIR" in /*) ;; *) GC_EVENTS_DIR="$PWD/$GC_EVENTS_DIR" ;; esac
gc_event_reap() {
  local path="$1" size_kb="$2" private="null:the sweep could not size it" rc=0
  [ -z "$size_kb" ] || private="kib:$size_kb"
  python3 "$GC_EVENTS_DIR/worktree_events.py" record --event reap --path "$path" --private "$private" \
    --repo-root "${REPO_ROOT:-}" --pid "$$" >&2 || rc=$?
  # A plain stderr line, not ``warn``: a recorded problem would mark the sweep INCOMPLETE for a log write.
  [ "$rc" -eq 0 ] || printf 'WARN  event-log-unwritten  %s: the reap was not logged (worktree_events.py rc=%s, log %s); the removal itself stands\n' \
    "$path" "$rc" "${HSTACK_WORKTREE_EVENTS_LOG:-${HOME:-~}/.hstack/worktree-claim/events.jsonl}" >&2
  return 0
}

# Log the reap of a removed worktree: under the mutex through its tombstone <tomb> when it was detached first,
# else under its own <path> (see gc_record_locked_outcome).
gc_event_removed_reap() {
  if [ -n "$3" ]; then
    gc_record_tombstone_reap "$3" "$2"
  else
    gc_event_reap "$1" "$2"
  fi
}

# Fold one locked step's printed outcome into the driver's counters. A sixth argument names the tombstone the
# worktree was detached to: its reap is then logged under the mutation mutex (gc_record_tombstone_reap), because a
# claim may reuse the slot while the unlocked delete runs, and a reap logged under the slot after that claim would
# read the replacement released (QTP#23379, from QTP#23381).
gc_record_locked_outcome() {
  local path="$1" branch="$2" state="$3" size_kb="$4" outcome="${5%%$'\n'*}"
  GC_RECLAIM_DETAIL=""
  [[ "$5" == *$'\n'* ]] && GC_RECLAIM_DETAIL="${5#*$'\n'}"
  case "$outcome" in
    removed)
      removed=$((removed + 1))
      add_freed "$size_kb"
      gc_event_removed_reap "$path" "$size_kb" "${6:-}"
      log "REMOVED $state  $path ($branch, $(size_label "$size_kb"))" ;;
    refused|unverified) GC_RECLAIM_STATE="$outcome"; note_not_reclaimed "$path" "$branch" "$state" ;;
    gone) GC_WORKTREE_OUTCOME=gone; log "GONE  $path ($branch): no longer on disk when its removal was taken under the mutex" ;;
    kept:*) note_kept "${outcome#kept:}" "$path" "$branch" ;;
    *) die "internal error: unknown locked-step outcome '$outcome' for $path" ;;
  esac
}
