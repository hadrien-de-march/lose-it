# shellcheck shell=bash
# worktree-claim-sidecar.sh, part 3 of 3: the incidents command (list, show, purge, gc).
# Sourced by worktree-claim-sidecar.sh in file order (split for the size cap, #1489); not executable on its own.

cmd_incidents() {
  # Operator UX for the incident sidecar. Subcommands:
  #   list              — one-line per incident: slot, timestamp, reason.
  #   show <id>         — dump the forensic files for a single incident.
  #   purge <id>        — rm -rf a specific incident's tmp + worktree dirs.
  #   gc <days>         — rm incidents older than <days> days (forensic
  #                       retention policy; defaults to 30 when unset).
  local sub="${1:-list}"
  shift || true
  case "$sub" in
    list)
      _incidents_list "$@"
      ;;
    show)
      _incidents_show "$@"
      ;;
    purge)
      _incidents_purge "$@"
      ;;
    gc)
      _incidents_gc "$@"
      ;;
    *)
      echo "Usage: incidents {list|show <id>|purge <id>|gc <days>}" >&2
      return 1
      ;;
  esac
}

# ``incidents list``: print one line per incident: id, failed_at, reason, original worktree path. Split out of cmd_incidents for the size cap (#1489).
_incidents_list() {
  local any=0
  local id metadata_dir
  # Stream ``_list_incident_ids`` via a fifo so we can capture
  # its exit code. A bare ``done < <(_list_incident_ids)`` would
  # silently hide ``mktemp``/``sort``/I-O failures as "empty
  # output" and the CLI would lie with ``No incidents recorded.``
  local ids_output ids_rc=0
  ids_output="$(_list_incident_ids)" || ids_rc=$?
  if [[ "$ids_rc" -ne 0 ]]; then
    echo "ERROR: incidents list: _list_incident_ids failed (exit=$ids_rc). Investigate /tmp + $WORKTREE_ROOT/.incidents access." >&2
    return 1
  fi
  while IFS= read -r id; do
    [[ -n "$id" ]] || continue
    metadata_dir="$(_incident_metadata_dir_for_id "$id")" || continue
    any=1
    # Read each breadcrumb file through ``_read_incident_field``
    # so a real I/O failure surfaces an ERROR (and aborts the
    # list) instead of silently rendering as ``?``. Missing
    # files ARE allowed — they render as ``-`` — the distinction
    # is between "file not there" (normal) and "file there but
    # unreadable" (corruption we must not hide).
    local reason failed_at original
    reason="$(_read_incident_field "$metadata_dir/fail_reason")" || return 1
    failed_at="$(_read_incident_field "$metadata_dir/failed_at")" || return 1
    original="$(_read_incident_field "$metadata_dir/original_worktree_path")" || return 1
    printf '%-60s %-26s %-30s %s\n' "$id" "$failed_at" "$reason" "$original"
  done <<<"$ids_output"
  [[ "$any" -eq 1 ]] || echo "No incidents recorded."
}

# ``incidents show``: dump the forensic files of incident $1 and say what its worktree dir holds. Split out of cmd_incidents for the size cap (#1489).
_incidents_show() {
  local id="${1:-}"
  [[ -n "$id" ]] || { echo "Usage: incidents show <id>" >&2; return 1; }
  _require_safe_incident_id "$id" || return 1
  local metadata_dir
  metadata_dir="$(_incident_metadata_dir_for_id "$id")" || { echo "No such incident: $id" >&2; return 1; }
  echo "# Incident: $id"
  for f in fail_reason blocker_reason failed_at blocked_by_path slot_name original_worktree_path; do
    if [[ -f "$metadata_dir/$f" ]]; then
      printf '%s: ' "$f"
      cat "$metadata_dir/$f"
    fi
  done
  _incident_show_worktree_state
}

# Say whether the incident dir holds a moved worktree, only forensic metadata, or nothing
# Split out of _incidents_show for the size cap (#1489) and called in place, so it runs in _incidents_show's
# scope.
_incident_show_worktree_state() {
  # Distinguish "worktree contents preserved" from "metadata-only
  # incident dir". ``_migrate_slot_to_incident`` always
  # ``mkdir -p $incident_wt_dir`` to host the durable
  # ``.hstack-incident`` mirror, even for incidents like
  # ``worktree_add_failed`` where there was no on-disk worktree
  # to move. Reporting "worktree preserved" purely on
  # ``$wt`` existence misleads operators into looking for a
  # checkout that was never moved. Inspect the dir's contents
  # past the metadata dir to decide.
  local wt="${INCIDENTS_WORKTREE_DIR}/${id}"
  if [[ -d "$wt" ]]; then
    # Distinguish "worktree contents preserved" from
    # "metadata-only dir". Capture ``ls -A`` exit code so an
    # unreadable dir surfaces a real error instead of silently
    # rendering as the metadata-only state.
    local ls_err ls_rc=0
    ls_err="${TMPDIR:-/tmp}/hstack-incident-show-ls-$$.err"
    : >"$ls_err"
    local wt_listing
    wt_listing="$(ls -A "$wt" 2>"$ls_err")" || ls_rc=$?
    if [[ "$ls_rc" -ne 0 ]]; then
      echo "ERROR: incidents show: could not list '$wt' (exit=$ls_rc: $(cat "$ls_err" 2>/dev/null | _compact_diag))." >&2
      rm -f "$ls_err"
      return 1
    fi
    rm -f "$ls_err"
    local non_meta
    non_meta="$(printf '%s\n' "$wt_listing" | grep -v -x "$INCIDENT_METADATA_DIR_NAME" | grep -v -x "\.git\.incident-snapshot" || true)"
    if [[ -n "$non_meta" ]]; then
      echo "worktree preserved at: $wt"
    else
      echo "worktree: (no original on-disk worktree was moved — incident dir holds only forensic metadata at $wt/$INCIDENT_METADATA_DIR_NAME)"
    fi
  elif [[ -e "$wt" ]]; then
    echo "worktree preserved at: $wt (non-directory)"
  else
    echo "worktree: (not moved to sidecar — original had no on-disk path)"
  fi
}


# ``incidents purge``: remove incident $1's tmp and worktree dirs. Split out of cmd_incidents for the size cap (#1489).
_incidents_purge() {
  local id="${1:-}"
  [[ -n "$id" ]] || { echo "Usage: incidents purge <id>" >&2; return 1; }
  _require_safe_incident_id "$id" || return 1
  local inc="${INCIDENTS_TMP_DIR}/${id}" wt="${INCIDENTS_WORKTREE_DIR}/${id}"
  [[ -d "$inc" || -d "$wt" ]] || { echo "No such incident: $id" >&2; return 1; }
  local purge_err purge_rc=0
  if [[ -d "$inc" ]]; then
    purge_err="$(rm -rf "$inc" 2>&1)" || purge_rc=$?
    if [[ "$purge_rc" -ne 0 ]]; then
      echo "ERROR: incidents purge: rm -rf '$inc' failed (exit=$purge_rc): $(printf '%s' "$purge_err" | _compact_diag). Incident data left on disk." >&2
      return 1
    fi
  fi
  if [[ -d "$wt" ]]; then
    purge_err="$(rm -rf "$wt" 2>&1)" || purge_rc=$?
    if [[ "$purge_rc" -ne 0 ]]; then
      echo "ERROR: incidents purge: rm -rf '$wt' failed (exit=$purge_rc): $(printf '%s' "$purge_err" | _compact_diag). Incident data left on disk." >&2
      return 1
    fi
  fi
  echo "Purged incident: $id"
}

# ``incidents gc``: remove incidents older than $1 days (default 30). Split out of cmd_incidents for the size cap (#1489).
_incidents_gc() {
  local days="${1:-30}"
  [[ "$days" =~ ^[0-9]+$ ]] || { echo "Usage: incidents gc <days>" >&2; return 1; }
  local purged=0
  local now_epoch
  now_epoch="$(date +%s)"
  # See ``list`` above: capture ``_list_incident_ids`` output +
  # exit code so a helper failure surfaces instead of the gc
  # silently reporting 0 purges.
  local gc_ids_output gc_ids_rc=0
  gc_ids_output="$(_list_incident_ids)" || gc_ids_rc=$?
  if [[ "$gc_ids_rc" -ne 0 ]]; then
    echo "ERROR: incidents gc: _list_incident_ids failed (exit=$gc_ids_rc). Investigate /tmp + $WORKTREE_ROOT/.incidents access." >&2
    return 1
  fi
  while IFS= read -r id; do
    local __r__incidents_gc_one_id=''
    _incidents_gc_one_id
    [[ -z "$__r__incidents_gc_one_id" ]] || return "$__r__incidents_gc_one_id"
  done <<<"$gc_ids_output"
  echo "Purged $purged incident(s) older than ${days} days."
}

# Consider one incident for gc: its age comes from the worktree dir, else the tmp dir
# Split out of _incidents_gc for the size cap (#1489) and called in place, so it runs in _incidents_gc's scope
# (one iteration of its loop).
_incidents_gc_one_id() {
  [[ -n "$id" ]] || return 0
  local inc wt age_probe mtime cutoff_seconds
  inc="${INCIDENTS_TMP_DIR}/${id}"
  wt="${INCIDENTS_WORKTREE_DIR}/${id}"
  if [[ -d "$wt" ]]; then
    age_probe="$wt"
  elif [[ -d "$inc" ]]; then
    age_probe="$inc"
  else
    return 0
  fi
  mtime="$(_path_mtime_epoch "$age_probe")" || {
    echo "ERROR: incidents gc could not read mtime for '$age_probe'." >&2
    { __r__incidents_gc_one_id=1; return 0; }
  }
  cutoff_seconds=$(( days * 86400 ))
  local __r__incident_gc_one=''
  _incident_gc_one
  [[ -z "$__r__incident_gc_one" ]] || { __r__incidents_gc_one_id="$__r__incident_gc_one"; return 0; }
  return 0
}


# Remove one incident that is past the retention window, counting it
# Split out of _incidents_gc for the size cap (#1489) and called in place, so it runs in _incidents_gc's
# scope.
_incident_gc_one() {
  if (( now_epoch - mtime > cutoff_seconds )); then
    local gc_err gc_rc=0
    gc_err="$(rm -rf "$inc" "$wt" 2>&1)" || gc_rc=$?
    if [[ "$gc_rc" -ne 0 ]]; then
      echo "ERROR: incidents gc: rm -rf '$inc' '$wt' failed (exit=$gc_rc): $(printf '%s' "$gc_err" | _compact_diag). Incident data left on disk." >&2
      { __r__incident_gc_one=1; return 0; }
    fi
    purged=$((purged + 1))
  fi
  return 0
}

# Write blocker_reason: the caller's QUARANTINE_BLOCKER_REASON (why the slot was unsafe, e.g. the
# merged-PR proof note), so `incidents show` can explain a quarantine after the claim's stderr is gone
# (hstack#3323). Absent when the caller named no reason. Called by _write_blocked_and_slot_fields
# (worktree-claim-sidecar.sh), so target_dir is that writer's.
_write_blocker_reason_field() {
  if [[ -z "${QUARANTINE_BLOCKER_REASON:-}" ]]; then
    rm -f "${target_dir}/blocker_reason"
    return 0
  fi
  if ! printf '%s\n' "$QUARANTINE_BLOCKER_REASON" >"${target_dir}/blocker_reason"; then
    echo "ERROR: _write_incident_metadata_dir: could not write '${target_dir}/blocker_reason'." >&2
    return 1
  fi
}
