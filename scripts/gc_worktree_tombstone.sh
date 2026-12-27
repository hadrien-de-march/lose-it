#!/usr/bin/env bash
# Sourced by gc-merged-pr-worktrees.sh: a removal that a kill cannot leave half done (hstack#5444).
#
# ``git worktree remove`` deletes a checkout file by file. Under load that walk outran the
# 300 s the mutex may be held: on a consumer's shared Mac at load 43-48 (2026-11-29 18:28 Paris) the bound
# stopped it with 32,555 of 58,008 tracked files of a merged worktree deleted, and left a
# half-deleted checkout, still registered at its slot path, that every later sweep kept as
# dirty. So the locked step no longer deletes anything. Under the mutex it re-validates the
# worktree and then MOVES it with ``git worktree move`` -- one rename(2) on the same volume,
# which git refuses for a locked worktree -- to ``<parent>/.gc-worktree-reaping/<name>.<pid>.<epoch>``,
# a tombstone. The slow delete is git's own unforced ``git worktree remove`` of the tombstone
# (``reclaim_worktree``, so with the one ``--force`` of an authorised --free-after-merge-hours
# disposal and without it otherwise), run after the mutex is released, right after the locked
# step's CONTENT re-read is repeated on the tombstone. A tombstone git declines, or that re-read keeps,
# is moved back to its path under the mutex. Inside a caller's mutation transaction the tombstone
# is left for a sweep that does not hold the mutex.
#
# A kill at any point therefore leaves the untouched worktree or a tombstone, never a
# half-deleted checkout at the worktree's own path. The next sweep finishes every tombstone
# before it surveys (``gc_resume_tombstones``). There is still no ``git worktree prune``: it is
# not scopeable to one registration (see gc_worktree_reclaim.sh).

GC_REAPING_DIR_NAME=".gc-worktree-reaping"

# 0 when <path> is a tombstone: a direct child of a reaping directory.
gc_is_tombstone_path() {
  local parent="${1%/*}"
  [ "${parent##*/}" = "$GC_REAPING_DIR_NAME" ]
}

# The recovery record of tombstone <2> in the repository of <1>: one file per destination, in the repository's
# private directory, holding the exact destination NUL-terminated. The detach writes it under the mutex before the
# move; only a registration it names is finished as a tombstone. A worktree someone else placed in a reaping
# directory is not one this collector detached, whatever its name, and goes through the ordinary survey (#5446).
GC_TOMBSTONE_RECORD_DIR_NAME="hstack-gc-tombstones"
gc_tombstone_record() {
  local common digest
  common="$(git -C "$1" rev-parse --path-format=absolute --git-common-dir)" || return 1
  digest="$(printf '%s' "$2" | git hash-object --stdin)" || return 1
  printf '%s/%s/%s' "$common" "$GC_TOMBSTONE_RECORD_DIR_NAME" "$digest"
}

# 0 when <path> is a tombstone this collector detached: in a reaping directory AND named by its recovery record
# (REPO_ROOT's repository). 1 = not one; 2 = its record exists but could not be read in full. Also 0, asking git
# nothing, for one already counted as not judged: like every tombstone, it is no candidate of the survey.
gc_is_authorized_tombstone() {
  local cut
  gc_is_tombstone_path "$1" || return 1
  for cut in ${GC_CUT_TOMBSTONES[@]+"${GC_CUT_TOMBSTONES[@]}"}; do [ "$cut" != "$1" ] || return 0; done
  if [ -n "$GC_READ_PATH" ]; then gc_tombstone_is_recorded "$1"; else gc_scoped_tombstone_lookup "$1"; fi
}

gc_tombstone_is_recorded() {
  local record recorded
  record="$(gc_tombstone_record "$REPO_ROOT" "$1")" || return 2
  [ -e "$record" ] || return 1
  IFS= read -r -d '' recorded <"$record" || return 2
  [ "$recorded" = "$1" ]
}

# LOCKED, before the move: write the recovery record of tombstone <2>.
gc_write_tombstone_record() {
  local record
  record="$(gc_tombstone_record "$1" "$2")" || return 1
  mkdir -p -- "${record%/*}" && printf '%s\0' "$2" >"$record"
}

# Drop the recovery record of <2> once it is no longer a tombstone (removed, or moved back). A record that cannot be
# dropped is a named problem, like a reaping directory that cannot be removed: under --quiet --json a stderr line
# alone is no surface, and the sweep would report complete (#6727 review). The worktree removal itself still counts.
gc_forget_tombstone() {
  local record="" err=""
  if record="$(gc_tombstone_record "$1" "$2")" && err="$(rm -f -- "$record" 2>&1)"; then
    return 0
  fi
  warn tombstone-record-kept "$2" \
    "could not remove the recovery record '${record:-unresolved}' in '$1': ${err:-the repository could not be read}"
}

# LOCKED. Move one re-validated worktree to a fresh tombstone beside it. Sets GC_RECLAIM_STATE
# to detached (GC_RECLAIM_DETAIL = the tombstone), or to refused/unverified as a failed removal.
gc_detach_worktree() {
  local root="$1" path="$2" dir tomb pre out rc=0
  dir="${path%/*}/$GC_REAPING_DIR_NAME"
  tomb="$dir/${path##*/}.$$.$(date +%s)"
  pre="$(observe_worktree "$root" "$path")"
  gc_removal_not_attempted "$pre" "git worktree move to $tomb" && return 0
  out="$(gc_move_worktree "$root" "$path" "$dir" "$tomb")" || rc=$?
  if [ "$rc" -ne 0 ]; then
    removal_failure_state "$root" "$path" "$rc" "git worktree move to $tomb: $out" "$pre"
    return 0
  fi
  GC_RECLAIM_STATE="detached"
  GC_RECLAIM_DETAIL="$tomb"
}

# Prints the diagnostic of ``mkdir -p <dir>``, the recovery record and ``git worktree move <path> <tomb>``, and
# returns its status. A move that did not happen leaves no record behind, and a destination that already exists (a
# dangling symlink included) is refused before any record is written, so it is never authorized (#6727 review).
gc_move_worktree() {
  local root="$1" path="$2" dir="$3" tomb="$4" errfile rc=0
  if [ -e "$tomb" ] || [ -L "$tomb" ]; then
    printf 'refusing to move %s: the tombstone destination %s already exists' "$path" "$tomb"
    return 1
  fi
  errfile="$(scratch_file)"
  { mkdir -p -- "$dir" && gc_write_tombstone_record "$root" "$tomb" && git -C "$root" worktree move "$path" "$tomb"; } \
    2>"$errfile" || rc=$?
  if [ "$rc" -ne 0 ] && [ ! -e "$tomb" ]; then
    gc_forget_tombstone "$root" "$tomb" 2>>"$errfile"
  fi
  tr '\n' ' ' <"$errfile"
  rm -f "$errfile"
  return "$rc"
}

# UNLOCKED. Delete one tombstone with git's own removal, and record the outcome under the
# worktree's ORIGINAL path. One git declined goes back to that path; any other failure stays a
# tombstone for the next sweep to finish.
gc_reap_tombstone() {
  local path="$1" branch="$2" state="$3" size_kb="$4" tomb="$5" reason
  if reason="$(gc_tombstone_recheck_reason "$tomb")"; then
    gc_restore_tombstone "$path" "$tomb"
    note_kept "$reason" "$path" "$branch"
    return 0
  fi
  reclaim_worktree "$REPO_ROOT" "$tomb"
  case "$GC_RECLAIM_STATE" in
    removed)
      gc_forget_tombstone "$REPO_ROOT" "$tomb"
      gc_tidy_reaping_dir "$tomb"
      gc_record_locked_outcome "$path" "$branch" "$state" "$size_kb" removed "$tomb" ;;
    refused)
      gc_restore_tombstone "$path" "$tomb"
      note_not_reclaimed "$path" "$branch" "$state" ;;
    *)
      GC_RECLAIM_DETAIL="the worktree was moved to the tombstone $tomb first, so its own path holds nothing half-deleted; the next sweep finishes the tombstone: $GC_RECLAIM_DETAIL"
      note_not_reclaimed "$path" "$branch" "$state" ;;
  esac
}

# The CONTENT half of the locked step's last read, repeated on the tombstone right before git's delete,
# so nothing written into it after the move is lost -- ignored content included, which git deletes
# silently. The occupancy half (claim, process, keep marker) was read at the worktree's own path under
# the mutex; its marker proof is keyed by that path, so it is not re-read here.
gc_tombstone_recheck_reason() {
  if [ "$AFTER_MERGE_FORCE" -eq 1 ]; then
    tracked_dirty_reason "$1"
  else
    dirty_reason "$1"
  fi
}

# Move a tombstone git declined back to <path> under the mutex. A failure is named and leaves it intact.
gc_restore_tombstone() {
  local path="$1" tomb="$2" out rc=0
  if [ "$GC_LOCKED_BY_CALLER" -eq 1 ]; then
    out="$(gc_restore_body "$REPO_ROOT" "$tomb" "$path")" || rc=$?
  else
    out="$(python3 "$_self_dir/worktree_mutation_lock.py" --exec-bounded "$GC_HOLD_BOUND_SECONDS" \
      "$BASH" "$_self_dir/gc-merged-pr-worktrees.sh" --locked-restore "$REPO_ROOT" "$tomb" "$path" \
      "$QUIET" "$GC_PROBLEMS_FILE")" || rc=$?
  fi
  if [ "$rc" -eq 0 ] && [ "$out" = restored ]; then
    return 0
  fi
  warn tombstone-not-restored "$tomb" \
    "this tombstone of $path was not removed, and moving it back failed (status $rc): $out; its content is intact at $tomb"
}

# The locked half of a restore; prints ``restored`` or why not.
gc_restore_body() {
  local root="$1" tomb="$2" path="$3" err rc=0
  if ! gc_is_tombstone_path "$tomb" || ! gc_is_linked_worktree "$root" "$tomb"; then
    printf '%s is not a registered tombstone of %s' "$tomb" "$root"
    return 0
  fi
  if [ -e "$path" ] || [ -L "$path" ]; then
    printf '%s exists again' "$path"
    return 0
  fi
  err="$(git -C "$root" worktree move "$tomb" "$path" 2>&1)" || rc=$?
  if [ "$rc" -eq 0 ]; then
    gc_forget_tombstone "$root" "$tomb"
    printf 'restored'
  else
    printf 'git worktree move failed (rc=%s): %s' "$rc" "$(printf '%s' "$err" | tr '\n' ' ')"
  fi
}

# ``--locked-restore <repo-root> <tombstone> <path> <quiet> <problems-file>``: internal, re-executed
# under the mutex by ``gc_restore_tombstone``; its warnings go to the PARENT's problems file.
gc_locked_restore_main() {
  [ $# -eq 6 ] && gc_is_tombstone_path "$3" && [ -f "$6" ] \
    || die "--locked-restore is internal: expected <repo-root> <tombstone> <path> <quiet> <problems-file>, got $(($# - 1)) argument(s)" 2
  _worktree_mutation_start "$@" || exit 1
  rm -f "$GC_PROBLEMS_FILE"
  QUIET="$5"
  GC_PROBLEMS_FILE="$6"
  # shellcheck disable=SC2034  # read by gc_worktree_read_bound.sh: this step's reads are limited too
  GC_READ_PATH="$3"
  gc_restore_body "$2" "$3" "$4"
  exit 0
}

# Before the survey: finish every tombstone registered in REPO_ROOT that an earlier sweep left. Only a registration
# its recovery record names is one; any other, even in a reaping directory, is left to the ordinary survey.
gc_resume_tombstones() {
  local list path branch lock
  list="$(scratch_file)"
  list_worktrees >"$list" \
    || die "the worktree list of $REPO_ROOT could not be read to finish the tombstones of earlier sweeps; see the refusal above" 3
  while IFS= read -r -d '' path && IFS= read -r -d '' branch && IFS= read -r -d '' lock; do
    gc_read_scope_begin "$path"
    GC_READ_JUDGING=1 gc_resume_registration "$path" "$branch" "$lock"
    gc_read_scope_end "$path"
  done <"$list"
  rm -f "$list"
}

# One registration of the resume: finished when it is a tombstone, left to the survey otherwise.
gc_resume_registration() {
  local rc=0
  gc_is_authorized_tombstone "$1" || rc=$?
  gc_tombstone_not_judged "$1" "$2" && return 0
  [ "$rc" -ne 2 ] || warn tombstone-unreadable "$1" \
    "its recovery record could not be read, so it is not finished as a tombstone; the ordinary survey judges it"
  [ "$rc" -eq 0 ] || return 0
  # The cap is checked BETWEEN tombstones: a started removal is finished, a later one is the next sweep's.
  if gc_deadline_reached; then
    GC_NOT_EXAMINED=$((GC_NOT_EXAMINED + 1))
    return 0
  fi
  gc_finish_tombstone "$1" "$2" "$3"
}

# One leftover tombstone. Clean: git's unforced removal. Only DELETED tracked files (a removal
# stopped part way), or no directory left in a readable reaping directory: ``--force``, because
# everything still there is committed content an earlier sweep re-validated before it moved it
# here. Anything else -- a modified, untracked or (unless --reap-ignored) IGNORED file -- is left in
# place and named, never deleted. Inside a caller's mutation transaction nothing is deleted: the
# tombstone waits for a sweep that does not hold the mutex.
gc_finish_tombstone() {
  local tomb="$1" branch="$2" lock="$3" out="" size_kb="" force=1 kept=0
  if [ -n "$lock" ]; then
    warn tombstone-locked "$tomb" "an operator locked this tombstone ($lock); it is left in place"
    return 0
  fi
  if [ "$GC_LOCKED_BY_CALLER" -eq 1 ]; then
    log "DEFERRED tombstone  $tomb ($branch): its delete waits for a sweep outside the caller's mutation transaction"
    return 0
  fi
  if [ -d "$tomb" ]; then
    # Measured BEFORE the content read: a file written during the size walk must reach the read that sets --force.
    size_kb="$(measure_kb "$tomb")" || size_kb=""
    out="$(gc_tombstone_leftover "$tomb")" || kept=1
    gc_tombstone_not_judged "$tomb" "$branch" && return 0
    [ "$kept" -eq 0 ] || return 0
    [ -n "$out" ] || force=0
  elif ! gc_reaping_dir_readable "$tomb"; then
    return 0
  fi
  if [ "$APPLY" -eq 0 ]; then
    removed=$((removed + 1))
    add_freed "$size_kb"
    log "WOULD FINISH tombstone  $tomb ($branch, $(size_label "$size_kb"))"
    return 0
  fi
  GC_READ_JUDGING=0 gc_remove_tombstone "$tomb" "$branch" "$size_kb" "$force"
}

# Prints a tombstone's porcelain status -- ignored content included unless --reap-ignored -- and
# returns 0 when it may be finished (empty, or only deleted tracked files); otherwise names why
# it is kept and returns 1.
gc_tombstone_leftover() {
  local tomb="$1" out
  if [ ! -e "$tomb/.git" ]; then
    warn tombstone-unreadable "$tomb" "its .git file is gone, so git can neither read nor remove it; it is left in place"
    return 1
  fi
  if [ "$REAP_IGNORED" -eq 1 ]; then
    out="$(porcelain_status "$tomb")" || return 1
  else
    out="$(porcelain_status "$tomb" --ignored)" || return 1
  fi
  if [ -n "$out" ] && ! gc_status_only_deletions "$out"; then
    warn tombstone-holds-content "$tomb" "it holds content that is not a deleted tracked file, so it is left in place: ${out%%$'\n'*}"
    return 1
  fi
  printf '%s' "$out"
}

# A missing tombstone directory means a finished delete only when its reaping directory can be
# read: on an unmounted volume its absence proves nothing, so the registration is kept.
gc_reaping_dir_readable() {
  local dir="${1%/*}"
  if [ -d "$dir" ] && [ -r "$dir" ] && [ -x "$dir" ]; then
    return 0
  fi
  warn tombstone-unreadable "$1" "its reaping directory $dir cannot be read (an unmounted volume?), so the tombstone's absence proves nothing; its registration is kept"
  return 1
}

# Remove one leftover tombstone; <force> 1 passes ONE --force (never a locked worktree's -f -f).
gc_remove_tombstone() {
  local tomb="$1" branch="$2" size_kb="$3" force="$4"
  if [ "$force" -eq 1 ]; then
    AFTER_MERGE_FORCE=1 reclaim_worktree "$REPO_ROOT" "$tomb"
  else
    AFTER_MERGE_FORCE=0 reclaim_worktree "$REPO_ROOT" "$tomb"
  fi
  if [ "$GC_RECLAIM_STATE" = removed ]; then
    gc_forget_tombstone "$REPO_ROOT" "$tomb"
    gc_tidy_reaping_dir "$tomb"
    removed=$((removed + 1))
    add_freed "$size_kb"
    gc_record_tombstone_reap "$tomb" "$size_kb"
    log "REMOVED tombstone  $tomb ($branch, $(size_label "$size_kb"))"
    return 0
  fi
  note_not_reclaimed "$tomb" "$branch" tombstone
}

# Log the reap of a finished leftover tombstone (gc_tombstone_reap_event) UNDER the worktree mutation mutex, the
# one every claim holds while it creates its slot and logs its claim: a claim of the same slot can then never
# fall between the existence check and the append. Only the log write is locked; the delete already ran unlocked.
# A failed locked step warns on stderr only, like gc_event_reap: the removal itself stands.
gc_record_tombstone_reap() {
  local tomb="$1" size_kb="$2" rc=0
  if [ "${GC_LOCKED_BY_CALLER:-0}" -eq 1 ]; then
    gc_tombstone_reap_event "$tomb" "$size_kb"
    return 0
  fi
  # shellcheck disable=SC2016  # the inner script expands its own positional arguments
  python3 "$GC_EVENTS_DIR/worktree_mutation_lock.py" --exec-bounded "${GC_HOLD_BOUND_SECONDS:-300}" "$BASH" -c \
    '. "$1/gc_worktree_locked.sh" && . "$1/gc_worktree_tombstone.sh" && REPO_ROOT="$2" && gc_tombstone_reap_event "$3" "$4"' \
    gc-tombstone-reap "$GC_EVENTS_DIR" "${REPO_ROOT:-}" "$tomb" "$size_kb" || rc=$?
  [ "$rc" -eq 0 ] || printf 'WARN  event-log-unwritten  %s: the locked reap record ended with status %s (124 = past the %ss mutex bound); the removal itself stands\n' \
    "$tomb" "$rc" "${GC_HOLD_BOUND_SECONDS:-300}" >&2
  return 0
}

# LOCKED. A tombstone ``<parent>/<reaping-dir>/<name>.<pid>.<epoch>`` was moved from ``<parent>/<name>``, the path
# its claim was logged under; the earlier sweep that moved it logged nothing, so its reap is logged under that
# path, or ``worktree_events.py net`` would count the tree as held forever (hstack#5601). When a newer checkout
# already sits there, its claim superseded the old one in the log, so the reap goes under the tombstone path:
# the freed bytes still count and the live replacement is never read as released. Parameter expansion only, no
# command substitution, so a name ending in a newline keeps every byte. A name without the numeric ``.<pid>.<epoch>``
# suffix the detach writes was not made by it, so no origin is derived: stripping two dotted components of, say,
# ``loseit-3.v2.backup`` would credit the reap to ``loseit-3`` and could clear an unrelated claim (hstack#5605). Only the
# ASCII suffix goes through the regex, never the slot name: under a UTF-8 locale ``.`` cannot match a byte that is
# not valid UTF-8, and a slot name may hold one (#5616 review). The ten digits are spelled out because a ``[0-9]``
# range collates by locale: under en_US.UTF-8 it also accepts ``²`` and the fullwidth digits (#5616).
gc_tombstone_reap_event() {
  local name="${1##*/}" parent="${1%/*}" origin stem suffix suffix_re='^\.[0123456789]+\.[0123456789]+$'
  stem="${name%.*.*}"
  suffix="${name#"$stem"}"
  if [ -z "$stem" ] || ! [[ "$suffix" =~ $suffix_re ]]; then
    printf 'WARN  unknown tombstone origin for %q: expected a .<pid>.<epoch> suffix, recording the reap under the tombstone path\n' "$1" >&2
    gc_event_reap "$1" "$2"
    return 0
  fi
  origin="${parent%/*}/$stem"
  if [ -e "$origin" ] || [ -L "$origin" ]; then
    gc_event_reap "$1" "$2"
  else
    gc_event_reap "$origin" "$2"
  fi
}

# Remove the reaping directory of <tomb> once it is EMPTY. Another sweep may be filling it at the same moment: an
# rmdir that failed because the directory is no longer empty, or is gone, is logged. Any other failure, and a listing
# that cannot be read, is a named problem (#5446 review: under --quiet --json a log line is no surface at all).
gc_tidy_reaping_dir() {
  local dir="${1%/*}" entries err
  [ -d "$dir" ] || return 0
  entries="$(ls -A -- "$dir" 2>&1)" || {
    warn tombstone-cleanup-failed "$dir" "could not list the reaping directory: $entries"
    return 0
  }
  [ -z "$entries" ] || return 0
  err="$(rmdir -- "$dir" 2>&1)" && return 0
  if [ ! -d "$dir" ] || { entries="$(ls -A -- "$dir" 2>&1)" && [ -n "$entries" ]; }; then
    log "kept the reaping directory $dir, which another sweep filled or removed meanwhile: $err"
    return 0
  fi
  warn tombstone-cleanup-failed "$dir" "the empty reaping directory could not be removed: $err"
}

# 0 when every line of a porcelain status is a tracked file deleted in the worktree only (`` D``).
gc_status_only_deletions() {
  local line
  while IFS= read -r line; do
    [ -z "$line" ] || [ "${line:0:3}" = " D " ] || return 1
  done <<EOF
$1
EOF
  return 0
}
