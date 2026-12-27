#!/usr/bin/env bash
# Sourced by gc-merged-pr-worktrees.sh: recording what one sweep decided NOT to
# remove. Split out at the fleet file-size cap, beside gc_worktree_verdict.sh
# and gc_worktree_reclaim.sh. Both functions update the collector's counters
# and report through gc_sweep_lib.sh's ``log``/``warn``/``die``.

note_kept() {
  local reason="$1" path="$2" branch="$3"
  # A read of this worktree was cut (gc_worktree_read_bound.sh): whatever was concluded, it was not judged.
  [ ! -s "${GC_READS_CUT_FILE:-}" ] || reason=not-judged
  keep_counter_for "$reason"
  printf -v "$KEEP_COUNTER" '%d' "$((${!KEEP_COUNTER} + 1))"
  GC_WORKTREE_OUTCOME="kept:$reason"
  log "KEEP  $reason  $path ($branch)"
  note_kept_explain "$reason"
  return 0
}

# Set KEEP_COUNTER to the name of the counter a keep reason increments (no subshell, so die exits).
keep_counter_for() {
  local pair
  for pair in dirty=skipped_dirty ignored-files=skipped_ignored status-unreadable=skipped_unreadable \
    open=skipped_open locked=skipped_locked query-failed=query_failed detached=skipped_detached \
    no-pr=skipped_nopr commit-unverified=skipped_unverified undetermined=undetermined \
    keep-marker=skipped_marker keep-marker-stale=skipped_marker_stale live-process=skipped_live claimed=skipped_claimed \
    occupancy-unprovable=undetermined pr-finish-unreadable=undetermined merged-recently=skipped_recent \
    branch-elsewhere=skipped_elsewhere recent-activity=skipped_recent_activity \
    activity-unprovable=skipped_activity_unprovable not-judged=skipped_not_judged; do
    if [ "${pair%%=*}" = "$1" ]; then
      KEEP_COUNTER="${pair#*=}"
      return 0
    fi
  done
  die "internal error: unknown keep reason: $1"
}

# The explanatory second log line a few keep reasons carry.
note_kept_explain() {
  case "$1" in
    ignored-files) log "      git-ignored content present; git deletes it with the worktree, and --reap-ignored opts into that" ;;
    locked) log "      git reports an operator LOCK on it ($LOCK_INFO); a lock is an explicit human decision and outranks every verdict here" ;;
    keep-marker) log "      a .<name>-keep marker still protects this tree (no expired deadline or finished named PR)" ;;
    keep-marker-stale) log "      an empty marker (no until=, no pr=) past ${KEEP_MARKER_STALE_DAYS} d; it expires at ${KEEP_MARKER_EXPIRE_DAYS:-0} d (0 = never) unless it gains until=<instant> or pr=<n>" ;;
    claimed) log "      $GC_CLAIM_PID_FILE names a live process, or process 1 where the holder is not known: a session may still hold this slot" ;;
    merged-recently) log "      the PR finished less than ${FREE_AFTER_MERGE_HOURS} h ago; it is freed once it has been merged or closed that long" ;;
    branch-elsewhere) log "      another worktree has this branch checked out" ;;
    commit-unverified) log "      the PR verdict is about the branch NAME; this checkout holds a commit that PR never contained" ;;
  esac
}

# ``authorize_or_keep``, ``resolve_pr_state`` and ``no_pr_verdict`` -- the three
# verdict-layer decisions -- live in ``gc_worktree_verdict.sh`` beside the
# questions they answer, and record their keeps through ``note_kept`` above.

# REFUSED and UNVERIFIED are two sentences because they are two facts: only the
# first changed nothing, OBSERVED or never attempted (three-state contract in
# ``gc_worktree_reclaim.sh``). Neither adds to the freed total, and neither
# restates git own EXIT STATUS: the specifics come from the observed detail.
note_not_reclaimed() {
  local path="$1" branch="$2" state="$3"
  GC_WORKTREE_OUTCOME="$GC_RECLAIM_STATE"
  if [ "$GC_RECLAIM_STATE" = "refused" ]; then
    refused=$((refused + 1))
    warn remove-refused "$path" \
      "nothing was deleted: git declined it and the checkout was RE-READ afterwards and found unchanged, or the removal was not attempted ($branch): $GC_RECLAIM_DETAIL"
    log "REFUSED $state  $path ($branch, left in place)"
    return 0
  fi
  unverified=$((unverified + 1))
  warn remove-unverified "$path" \
    "the outcome of the removal could NOT be confirmed either way, so this worktree may ALREADY be partly or wholly deleted and is counted neither as reclaimed nor as left in place ($branch): $GC_RECLAIM_DETAIL"
  log "UNVERIFIED $state  $path ($branch, outcome unconfirmed)"
  return 0
}

# ``--deadline-epoch E``: the time cap of a sweep (a caller's, e.g. ``worktree-claim.sh clean --max-seconds``).
# It is checked only BETWEEN worktrees: a worktree whose consideration has started is finished, its locked
# step and its tombstone's delete included, so a cap never stops a removal part way (hstack#5444). The
# worktrees not examined are counted and reported; they are the next sweep's, not a problem of this one.
GC_DEADLINE_EPOCH=""
GC_NOT_EXAMINED=0

gc_set_deadline() {
  # At most 12 digits: far inside the shell's integer range, so the comparison below can never wrap.
  [[ "$1" =~ ^[1-9][0-9]{0,11}$ ]] \
    || die "--deadline-epoch must be a whole number of seconds since the epoch of at most 12 digits, got '$1'" 2
  GC_DEADLINE_EPOCH="$1"
}

# 0 once the sweep's deadline has passed; never when the sweep has none.
gc_deadline_reached() {
  [ -n "$GC_DEADLINE_EPOCH" ] && [ "$(date +%s)" -ge "$GC_DEADLINE_EPOCH" ]
}

# consider_with_marker_outcome, unless the sweep's deadline has passed (then the worktree is counted, untouched).
gc_consider_unless_capped() {
  if gc_deadline_reached; then
    # The main checkout and a tombstone are never candidates (consider skips them), so they are not counted.
    if [ "$1" != "$PRIMARY" ] && ! gc_is_authorized_tombstone "$1"; then
      GC_NOT_EXAMINED=$((GC_NOT_EXAMINED + 1))
      GC_ROTATION_RESUME_PATH="${GC_ROTATION_RESUME_PATH:-$1}"
    fi
    return 0
  fi
  consider_with_marker_outcome "$@"
}

gc_cap_json() {
  printf '"capped":%s,"not_examined":%d,' "$([ "$GC_NOT_EXAMINED" -gt 0 ] && printf true || printf false)" \
    "$GC_NOT_EXAMINED"
}

gc_cap_log() {
  [ "$GC_NOT_EXAMINED" -eq 0 ] \
    || log "time cap reached (--deadline-epoch $GC_DEADLINE_EPOCH): $GC_NOT_EXAMINED worktree(s) not examined by this sweep; the next sweep examines them"
}

# Rotation (2026-12-07): a capped sweep that always starts at the same worktree never reaches the tail of the list
# (measured on the shared host: 25 of 115 trees decided per run). The sweep starts where the previous capped one
# stopped: the offset is kept in the repository common git directory (GC_WORKTREE_ROTATION_FILE overrides it), and
# a capped sweep sets it to the index of its first unexamined worktree in a FRESH list (a removal shifts the records
# after it). A complete sweep leaves it where it was.
GC_ROTATION_FILE=""
GC_ROTATION_START=0
GC_ROTATION_TOTAL=0
GC_ROTATION_RESUME_PATH=""

# The offset file of this repository; prints nothing and warns when the git directory cannot be read.
gc_rotation_file() {
  local dir
  if [ -n "${GC_WORKTREE_ROTATION_FILE:-}" ]; then printf '%s' "$GC_WORKTREE_ROTATION_FILE"; return 0; fi
  dir="$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --git-common-dir 2>&1)" || {
    warn rotation-unreadable "$REPO_ROOT" "cannot locate the git directory for the rotation offset: $dir; the sweep starts at the first worktree"
    return 0
  }
  printf '%s/hstack-gc-rotation-offset' "$dir"
}

# gc_rotation_apply <list>: rewrite the NUL-delimited (path, branch, lock) records to start at the kept offset.
gc_rotation_apply() {
  local list="$1" saved="" path branch lock rotated
  local -a records=()
  while IFS= read -r -d '' path && IFS= read -r -d '' branch && IFS= read -r -d '' lock; do
    records+=("$path" "$branch" "$lock")
  done <"$list"
  GC_ROTATION_TOTAL=$(( ${#records[@]} / 3 ))
  GC_ROTATION_FILE="$(gc_rotation_file)"
  [ -n "$GC_ROTATION_FILE" ] && [ -e "$GC_ROTATION_FILE" ] && saved="$(tr -d '[:space:]' <"$GC_ROTATION_FILE")"
  if [ -n "$saved" ] && ! [[ "$saved" =~ ^(0|[1-9][0-9]{0,8})$ ]]; then
    warn rotation-malformed "$GC_ROTATION_FILE" "holds '$saved', not an offset; the sweep starts at the first worktree"
    saved=""
  fi
  [ "$GC_ROTATION_TOTAL" -gt 0 ] && GC_ROTATION_START=$(( ${saved:-0} % GC_ROTATION_TOTAL ))
  [ "$GC_ROTATION_START" -gt 0 ] || return 0
  rotated="$(scratch_file)"
  printf '%s\0' "${records[@]:GC_ROTATION_START*3}" "${records[@]:0:GC_ROTATION_START*3}" >"$rotated" \
    || die "could not write the rotated worktree list to $rotated" 3
  mv "$rotated" "$list" || die "could not replace $list with the rotated worktree list" 3
}

# After a capped sweep: the offset of its first unexamined worktree in a fresh list, so the next sweep starts there.
# The new offset is written beside the old one and renamed over it, so a full disk never truncates the kept offset.
# A failure that the problem recorder cannot record either (the same full disk) exits 1: never a silent success.
gc_rotation_save() {
  local next pending err status
  [ "$GC_NOT_EXAMINED" -gt 0 ] && [ -n "$GC_ROTATION_FILE" ] && [ -n "$GC_ROTATION_RESUME_PATH" ] || return 0
  next="$(gc_rotation_index "$GC_ROTATION_RESUME_PATH")" || {
    status=$?
    [ "$status" -ne 2 ] || die "could not record rotation-unreadable for $GC_ROTATION_FILE while resolving $GC_ROTATION_RESUME_PATH; the cause is on stderr above" 1
    return 0
  }
  if ! pending="$(mktemp "${GC_ROTATION_FILE}.XXXXXX" 2>&1)"; then
    warn rotation-unwritable "$GC_ROTATION_FILE" "could not stage the rotation offset $next: $pending; the kept offset is unchanged" \
      || die "could not record rotation-unwritable for $GC_ROTATION_FILE; staging the offset $next failed: $pending" 1
    return 0
  fi
  if ! err="$(printf '%s\n' "$next" 2>&1 >"$pending")" || ! err="$(mv -f "$pending" "$GC_ROTATION_FILE" 2>&1)"; then
    rm -f "$pending"
    warn rotation-unwritable "$GC_ROTATION_FILE" "could not save the rotation offset $next: $err; the kept offset is unchanged" \
      || die "could not record rotation-unwritable for $GC_ROTATION_FILE; saving the offset $next failed: $err" 1
    return 0
  fi
  log "rotation: this sweep started at record $GC_ROTATION_START of $GC_ROTATION_TOTAL; the next starts at $next"
}

# gc_rotation_index <path>: the record index of <path> in a fresh worktree list; warns and fails when it cannot:
# 1 when the warning was recorded, 2 when the problem recorder could not record it either.
gc_rotation_index() {
  local fresh index=0 path branch lock
  if ! fresh="$(scratch_file 2>&1)"; then
    warn rotation-unreadable "$REPO_ROOT" "cannot allocate scratch space for the fresh worktree list: $fresh; the rotation offset was not updated" || return 2
    return 1
  fi
  if ! list_worktrees >"$fresh"; then
    rm -f "$fresh"
    warn rotation-unreadable "$REPO_ROOT" "cannot list the worktrees again after the sweep; the rotation offset was not updated" || return 2
    return 1
  fi
  while IFS= read -r -d '' path && IFS= read -r -d '' branch && IFS= read -r -d '' lock; do
    [ "$path" = "$1" ] && { rm -f "$fresh"; printf '%d' "$index"; return 0; }
    index=$((index + 1))
  done <"$fresh"
  rm -f "$fresh"
  warn rotation-unreadable "$1" "the first unexamined worktree is no longer registered; the rotation offset was not updated" || return 2
  return 1
}
