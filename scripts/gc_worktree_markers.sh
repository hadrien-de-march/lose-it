#!/usr/bin/env bash
# Sourced by gc-merged-pr-worktrees.sh: when an EMPTY keep marker stops protecting a worktree, and what then
# became of that worktree (hstack#4478). Split out beside gc_worktree_occupancy.sh at the fleet file-size cap.
#
# OPERATOR RULING 2026-11-17 ~14:05 Paris: an empty marker expires after 14 days (DECIDED on hstack#4478).
#
# An EMPTY ``.<name>-keep`` marker -- no ``until=`` line and no ``pr=`` line, so a marker holding only a human note
# counts as empty -- whose modification time is at least --keep-marker-expire-days old (default 14) no longer
# vetoes. Its worktree is then an ordinary candidate and EVERY other test still applies: a live claim or process, a
# tracked, untracked or (without --reap-ignored) ignored change, an open PR, a commit no finished PR or the base
# contains, git's own lock, any other marker. A marker carrying ``until=`` or ``pr=`` is read exactly as before.
# To keep a tree longer, write ``until=<ISO instant with a zone>`` or ``pr=<n>`` into the marker (or touch it: its
# age is its modification time). --keep-marker-stale-days (default 7) still names an empty marker that is getting
# old, ``keep-marker-stale``, before it expires.
#
# gc_keep_markers.py decides the expiry and records it in the marker audit as ``released-empty-expired``. This file
# only REPORTS what then became of each such tree; it changes no removal decision. Every expired-marker tree lands
# in exactly ONE of these, each read from the outcome the sweep itself recorded (``GC_WORKTREE_OUTCOME``, set by
# note_kept, note_not_reclaimed and the locked step) so the lists agree with the sweep's own counters (hstack#4486):
#
#   marker_expired_reaped      removed (``removed`` moved; in a dry run, would be removed)
#   marker_expired_kept        kept, ``kept_by`` the real keep reason; ``refused`` when git declined the removal and
#                              the checkout was re-read unchanged (counted in ``refused``)
#   marker_expired_unverified  the removal outcome could not be confirmed (counted in ``unverified``): never "kept"
#   marker_expired_unresolved  ``outcome`` gone (not on disk at the locked step), failed (the locked step ended with
#                              no verdict) or unrecorded (no outcome at all: an internal defect, warned)
#
# Separately, ``kept_marker_paths`` names EVERY tree a still-valid marker kept, whatever expired markers it also
# carries, so it always matches the ``kept_marker`` count.

KEEP_MARKER_STALE_DAYS=7
KEEP_MARKER_EXPIRE_DAYS=14
GC_WORKTREE_OUTCOME=""
GC_KEPT_MARKER_PATHS=()
GC_MARKER_EXPIRED_REAPED=()
GC_MARKER_EXPIRED_UNVERIFIED=()
# Pair lists, flattened: path, then its kept_by / outcome (bash 3.2 has no arrays of records).
GC_MARKER_EXPIRED_KEPT=()
GC_MARKER_EXPIRED_UNRESOLVED=()

# Both day counts are positive whole numbers. Stale at or past expiry is allowed: no marker is then named stale.
marker_knobs_check() {
  [[ "$KEEP_MARKER_STALE_DAYS" =~ ^[1-9][0-9]*$ ]] \
    || die "--keep-marker-stale-days must be a positive whole number of days, got '$KEEP_MARKER_STALE_DAYS'" 2
  [[ "$KEEP_MARKER_EXPIRE_DAYS" =~ ^[1-9][0-9]*$ ]] \
    || die "--keep-marker-expire-days must be a positive whole number of days, got '$KEEP_MARKER_EXPIRE_DAYS'" 2
}

# The number of records in the marker audit so far.
marker_report_lines() {
  awk 'END {print NR + 0}' "$GC_MARKER_REPORT_FILE"
}

# 0 when a record past line $1 of the marker audit is an expired empty marker. The reader appends a worktree's
# records only while the unlocked survey reads that worktree (the locked re-check appends none), so the records
# past the count taken before ``consider`` are that worktree's own. A path is JSON-escaped in the audit, so a quote
# inside one cannot spell this status.
marker_expired_since() {
  awk -v from="$1" 'NR > from && index($0, "\"status\": \"released-empty-expired\"") { hit = 1 } END { exit !hit }' \
    "$GC_MARKER_REPORT_FILE"
}

# ``consider`` one worktree, then record what became of it when a valid marker kept it or its marker expired.
consider_with_marker_outcome() {
  local path="$1" before_lines before_removed="$removed"
  before_lines="$(marker_report_lines)"
  GC_WORKTREE_OUTCOME=""
  consider "$@"
  if [ "$removed" -gt "$before_removed" ]; then
    GC_WORKTREE_OUTCOME=reaped
  fi
  if [ "$GC_WORKTREE_OUTCOME" = kept:keep-marker ]; then
    GC_KEPT_MARKER_PATHS+=("$path")
  fi
  if marker_expired_since "$before_lines"; then
    marker_record_expired "$path"
  fi
}

# File one expired-marker tree under the single state its recorded outcome names.
marker_record_expired() {
  local path="$1" said="its empty keep marker had expired (${KEEP_MARKER_EXPIRE_DAYS} d)"
  case "$GC_WORKTREE_OUTCOME" in
    reaped)
      GC_MARKER_EXPIRED_REAPED+=("$path")
      log "      $said, so it no longer protected the tree" ;;
    kept:* | refused)
      GC_MARKER_EXPIRED_KEPT+=("$path" "${GC_WORKTREE_OUTCOME#kept:}")
      log "      $said, but ${GC_WORKTREE_OUTCOME#kept:} still keeps the tree" ;;
    unverified)
      GC_MARKER_EXPIRED_UNVERIFIED+=("$path")
      log "      $said; the removal outcome is UNVERIFIED (see the WARN above), so it is not counted as kept" ;;
    gone | failed | deferred)
      GC_MARKER_EXPIRED_UNRESOLVED+=("$path" "$GC_WORKTREE_OUTCOME")
      log "      $said; the locked step ended $GC_WORKTREE_OUTCOME" ;;
    *)
      warn marker-outcome-unrecorded "$path" \
        "the empty keep marker had expired but the sweep recorded no outcome for this tree ('$GC_WORKTREE_OUTCOME'); reported as unresolved"
      GC_MARKER_EXPIRED_UNRESOLVED+=("$path" unrecorded) ;;
  esac
}

# A JSON array body of the given paths, escaped.
marker_json_paths() {
  local sep="" item
  for item in "$@"; do
    printf '%s"%s"' "$sep" "$(json_escape "$item")"
    sep=","
  done
}

# A JSON array body of {"path", "<$1>"} records from the flattened pairs after $1.
marker_json_pairs() {
  local key="$1" sep=""
  shift
  while [ $# -ge 2 ]; do
    printf '%s{"path":"%s","%s":"%s"}' "$sep" "$(json_escape "$1")" "$key" "$(json_escape "$2")"
    sep=","
    shift 2
  done
}

# The marker fields of the --json report. The ``+`` expansions keep an EMPTY array legal under ``set -u`` in
# bash 3.2, the macOS system bash.
marker_report_json() {
  printf '"kept_marker_stale":%d,"markers":[%s],"keep_marker_expire_days":%d,"kept_marker_paths":[%s],' \
    "$skipped_marker_stale" "$(awk 'NR > 1 {printf ","} {printf "%s", $0}' "$GC_MARKER_REPORT_FILE")" \
    "$KEEP_MARKER_EXPIRE_DAYS" "$(marker_json_paths ${GC_KEPT_MARKER_PATHS[@]+"${GC_KEPT_MARKER_PATHS[@]}"})"
  printf '"marker_expired_reaped":%d,"marker_expired_reaped_paths":[%s],' "${#GC_MARKER_EXPIRED_REAPED[@]}" \
    "$(marker_json_paths ${GC_MARKER_EXPIRED_REAPED[@]+"${GC_MARKER_EXPIRED_REAPED[@]}"})"
  printf '"marker_expired_kept":%d,"marker_expired_kept_paths":[%s],' "$((${#GC_MARKER_EXPIRED_KEPT[@]} / 2))" \
    "$(marker_json_pairs kept_by ${GC_MARKER_EXPIRED_KEPT[@]+"${GC_MARKER_EXPIRED_KEPT[@]}"})"
  printf '"marker_expired_unverified":%d,"marker_expired_unverified_paths":[%s],' \
    "${#GC_MARKER_EXPIRED_UNVERIFIED[@]}" \
    "$(marker_json_paths ${GC_MARKER_EXPIRED_UNVERIFIED[@]+"${GC_MARKER_EXPIRED_UNVERIFIED[@]}"})"
  printf '"marker_expired_unresolved":%d,"marker_expired_unresolved_paths":[%s],' \
    "$((${#GC_MARKER_EXPIRED_UNRESOLVED[@]} / 2))" \
    "$(marker_json_pairs outcome ${GC_MARKER_EXPIRED_UNRESOLVED[@]+"${GC_MARKER_EXPIRED_UNRESOLVED[@]}"})"
}

# The marker line of the text summary.
marker_report_log() {
  log "keep markers: valid=$skipped_marker stale=$skipped_marker_stale; empty past ${KEEP_MARKER_EXPIRE_DAYS} d: $([ "$APPLY" -eq 1 ] && printf 'reaped' || printf 'would reap')=${#GC_MARKER_EXPIRED_REAPED[@]} kept-by-another-test=$((${#GC_MARKER_EXPIRED_KEPT[@]} / 2)) unverified=${#GC_MARKER_EXPIRED_UNVERIFIED[@]} gone-or-failed=$((${#GC_MARKER_EXPIRED_UNRESOLVED[@]} / 2))"
}
