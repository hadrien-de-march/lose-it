# shellcheck shell=bash
# worktree-claim-sidecar.sh, part 1 of 3: restoring a git pointer from a snapshot and migrating a slot to the incident sidecar.
# Sourced by worktree-claim-sidecar.sh in file order (split for the size cap, #1489); not executable on its own.

_read_incident_snapshot_field() {
  local snapshot_path="${1:-}"
  local field_name="${2:-}"
  [[ -n "$snapshot_path" && -n "$field_name" && -f "$snapshot_path" ]] || return 1
  local line
  while IFS= read -r line || [[ -n "$line" ]]; do
    case "$line" in
      "${field_name}: "*) printf '%s\n' "${line#"${field_name}: "}"; return 0 ;;
    esac
  done < "$snapshot_path"
  return 1
}

_resolve_worktree_gitdir_for_check() {
  local worktree_dir="${1:-}"
  local gitdir_path="${2:-}"
  [[ -n "$worktree_dir" && -n "$gitdir_path" ]] || return 1
  case "$gitdir_path" in
    /*) printf '%s\n' "$gitdir_path" ;;
    *) printf '%s\n' "${worktree_dir}/${gitdir_path}" ;;
  esac
}

_restore_worktree_git_pointer_from_snapshot() {
  local restored_wt_dir="${1:-}"
  [[ -n "$restored_wt_dir" ]] || {
    echo "ERROR: _restore_worktree_git_pointer_from_snapshot: missing restored worktree dir." >&2
    return 1
  }
  local snapshot_path="${restored_wt_dir}/.git.incident-snapshot"
  [[ -f "$snapshot_path" ]] || return 0

  local original_gitdir="" resolved_gitdir="" __r__rewrite_and_verify_git_pointer=''
  if ! original_gitdir="$(_read_incident_snapshot_field "$snapshot_path" "original_gitdir")"; then
    echo "ERROR: _restore_worktree_git_pointer_from_snapshot: '$snapshot_path' is missing original_gitdir." >&2
    return 1
  fi
  if [[ -z "$original_gitdir" || "$original_gitdir" == "?" ]]; then
    echo "ERROR: _restore_worktree_git_pointer_from_snapshot: '$snapshot_path' recorded an unusable original_gitdir ('$original_gitdir')." >&2
    return 1
  fi
  if ! resolved_gitdir="$(_resolve_worktree_gitdir_for_check "$restored_wt_dir" "$original_gitdir")"; then
    echo "ERROR: _restore_worktree_git_pointer_from_snapshot: could not resolve original gitdir '$original_gitdir' for restored worktree '$restored_wt_dir'." >&2
    return 1
  fi
  if [[ ! -d "$resolved_gitdir" ]]; then
    echo "ERROR: _restore_worktree_git_pointer_from_snapshot: original gitdir '$original_gitdir' (resolved to '$resolved_gitdir') no longer exists, so rollback cannot fully restore linked-worktree state." >&2
    return 1
  fi
  _rewrite_and_verify_git_pointer
  [[ -z "$__r__rewrite_and_verify_git_pointer" ]] || return "$__r__rewrite_and_verify_git_pointer"
  return 0
}

# Rewrite the restored worktree's .git pointer and check git sees a work tree there again
# Split out of _restore_worktree_git_pointer_from_snapshot for the size cap (#1489) and called in place, so it
# runs in _restore_worktree_git_pointer_from_snapshot's scope.
_rewrite_and_verify_git_pointer() {
  local rewrite_diag=""
  if ! rewrite_diag="$({ printf 'gitdir: %s\n' "$original_gitdir" > "${restored_wt_dir}/.git"; } 2>&1)"; then
    echo "ERROR: _restore_worktree_git_pointer_from_snapshot: could not rewrite '${restored_wt_dir}/.git' ($(printf '%s' "$rewrite_diag" | _compact_diag))." >&2
    { __r__rewrite_and_verify_git_pointer=1; return 0; }
  fi
  local git_probe_diag=""
  if ! git_probe_diag="$(git -C "$restored_wt_dir" rev-parse --is-inside-work-tree 2>&1 >/dev/null)"; then
    local git_probe_suffix="."
    if [[ -n "$git_probe_diag" ]]; then
      git_probe_suffix=" ($(printf '%s' "$git_probe_diag" | _compact_diag))."
    fi
    echo "ERROR: _restore_worktree_git_pointer_from_snapshot: rewritten .git pointer for '$restored_wt_dir' did not restore a valid git worktree${git_probe_suffix}" >&2
    { __r__rewrite_and_verify_git_pointer=1; return 0; }
  fi
  return 0
}


_migrate_slot_to_incident() {
  # Move a wedged slot's state (lock dir + on-disk worktree) to the
  # sidecar incident namespace so the original slot is free for the
  # next ``claim``. Preserves all forensic breadcrumbs (fail_reason,
  # blocked_by_path, original paths, timestamp) so the operator can
  # inspect the incident after the fact.
  #
  # Args: $1 = lock dir path; $2 = worktree path (may not exist);
  #       $3 = fail_reason string; $4 = optional blocked_by_path;
  #       $5 = optional stale-claim fingerprint to revalidate before mutation.
  #
  # Return codes (issue #638 Option B — fail-loud-with-autofix):
  #   0 = migration succeeded; slot is freed and incident sits in
  #       ``$INCIDENTS_WORKTREE_DIR/<id>``.
  #   1 = failure with NO partial state on disk. Either we never
  #       touched anything (pre-mv failure) or the autofix rollback
  #       fully restored the original worktree at ``$wt_path`` and
  #       cleaned the sidecar half-state. Caller MAY safely log + skip
  #       to the next slot (next claim retries cleanly).
  #   2 = PARTIAL STATE on disk: the worktree mv ran, a later step
  #       failed, AND the autofix rollback ALSO failed. The original
  #       slot is now broken (worktree gone, lock still claimed) and
  #       the incident sidecar holds an incomplete clone. Caller MUST
  #       fail loud — silent skip would let the operator's next
  #       ``claim`` create a fresh worktree at ``$wt_path`` over the
  #       half-state and corrupt the incident.
  local ld="${1:-}" wt_path="${2:-}" reason="${3:-unknown}" blocked="${4:-}" stale_fingerprint="${5:-}"
  # Every caller crosses this boundary, including legacy quarantine and
  # failed fresh claims. Preserving bytes by renaming still breaks live jobs.
  _worktree_is_inactive "$wt_path" "incident migration" || return 1
  if [[ -n "$stale_fingerprint" ]]; then
    _stale_lock_is_unchanged "$ld" "$stale_fingerprint" || return 1
  fi
  [[ -n "$ld" ]] || { echo "ERROR: _migrate_slot_to_incident: missing lock dir argument." >&2; return 1; }
  local sname ts incident_id incident_lock_dir incident_wt_dir __r__incident_allocate_and_stamp=''
  sname="$(_slot_from_lock_dir "$ld")"
  ts="$(_incident_timestamp)"

  _incident_allocate_and_stamp
  [[ -z "$__r__incident_allocate_and_stamp" ]] || return "$__r__incident_allocate_and_stamp"

  # ORDER IS LOAD-BEARING — close the race where a concurrent
  # ``claim`` grabs the just-freed slot while the old git worktree
  # admin entry is still registered. Sequence:
  #
  #   1. mv the worktree dir away from its original path. The git
  #      admin entry now points at a missing disk path, so
  #      ``worktree prune --expire now`` can safely remove it.
  #   2. ``git worktree prune --expire now`` cleans the admin entry.
  #   3. mv the lock dir, which atomically frees the slot.
  #
  # After step 3 a concurrent claim sees no lock, no admin entry,
  # and no pre-existing worktree path — it proceeds cleanly. A
  # failure on the final lock mv leaves the worktree and admin entry
  # already cleaned; the ORIGINAL lock sits in place without a
  # backing worktree. The operator sees the lock on ``release
  # <slot> --force`` and recovers — far cheaper than the race that
  # creates bogus ``worktree_add_failed`` incidents for every
  # concurrent claimant.
  # ``_wt_moved`` tracks whether the on-disk worktree mv ran. Every
  # post-mv failure path attempts ``_rollback_partial_migration`` so
  # callers don't have to clean up half-state by hand. Distinguish
  # rc=1 (no partial state — safe to retry slot) from rc=2 (autofix
  # failed — operator must inspect).
  local _wt_moved=0 __r__incident_move_worktree='' __r__incident_stamp_durable_metadata='' __r__incident_prune_registry='' __r__incident_free_slot=''
  _incident_move_worktree
  [[ -z "$__r__incident_move_worktree" ]] || return "$__r__incident_move_worktree"

  _incident_stamp_durable_metadata
  [[ -z "$__r__incident_stamp_durable_metadata" ]] || return "$__r__incident_stamp_durable_metadata"

  _incident_prune_registry
  [[ -z "$__r__incident_prune_registry" ]] || return "$__r__incident_prune_registry"

  _incident_free_slot
  [[ -z "$__r__incident_free_slot" ]] || return "$__r__incident_free_slot"

  echo "worktree-claim: migrated wedged slot '${sname:-?}' to incident '$incident_id' (reason=${reason}); slot freed for next claim." >&2
  return 0
}

# Move the lock into the sidecar, which frees the slot (step 3); a failure rolls the migration back
# Split out of _migrate_slot_to_incident for the size cap (#1489) and called in place, so it runs in
# _migrate_slot_to_incident's scope.
_incident_free_slot() {
  if ! mv "$ld" "$incident_lock_dir" 2>/dev/null; then
    # Lock mv failure AFTER prune: the worktree is already in the
    # sidecar and the admin entry is gone. Rolling back the worktree
    # to its original path is still possible (admin entry will
    # rebuild on next ``git worktree add``); attempt it so the slot
    # is recoverable in-place.
    _rollback_partial_migration "$wt_path" "$incident_wt_dir" "$incident_lock_dir" "$_wt_moved" \
      "could not mv lock '$ld' → '$incident_lock_dir' after prune. Worktree is already in sidecar; ORIGINAL lock sits in place"
    { __r__incident_free_slot=$?; return 0; }
  fi
  return 0
}


# Create the sidecar namespace, allocate the incident id and its two dirs, and stamp the lock with the
# incident metadata
# Split out of _migrate_slot_to_incident for the size cap (#1489) and called in place, so it runs in
# _migrate_slot_to_incident's scope.
_incident_allocate_and_stamp() {
  if ! mkdir -p "$INCIDENTS_TMP_DIR" "$INCIDENTS_WORKTREE_DIR" 2>/dev/null; then
    echo "ERROR: _migrate_slot_to_incident: could not mkdir sidecar namespace." >&2
    { __r__incident_allocate_and_stamp=1; return 0; }
  fi
  if ! incident_id="$(_next_incident_id "$sname" "$ts")"; then
    { __r__incident_allocate_and_stamp=1; return 0; }
  fi
  incident_lock_dir="${INCIDENTS_TMP_DIR}/${incident_id}"
  incident_wt_dir="${INCIDENTS_WORKTREE_DIR}/${incident_id}"

  if ! _write_incident_metadata_dir "$ld" "$ts" "$reason" "$blocked" "$sname" "$wt_path"; then
    echo "ERROR: _migrate_slot_to_incident: could not stamp incident metadata into '$ld' before migration." >&2
    { __r__incident_allocate_and_stamp=1; return 0; }
  fi
  return 0
}


# Move the worktree dir into the sidecar (step 1 of the load-bearing order)
# Split out of _migrate_slot_to_incident for the size cap (#1489) and called in place, so it runs in
# _migrate_slot_to_incident's scope.
_incident_move_worktree() {
  if [[ -n "$wt_path" && -e "$wt_path" ]]; then
    if ! mv "$wt_path" "$incident_wt_dir" 2>/dev/null; then
      echo "ERROR: _migrate_slot_to_incident: could not mv worktree '$wt_path' → '$incident_wt_dir'. Lock preserved in place; investigate filesystem." >&2
      { __r__incident_move_worktree=1; return 0; }
    fi
    _wt_moved=1
  fi
  return 0
}


# Prune the stale admin entry before the slot is freed; a failure rolls the migration back
# Split out of _migrate_slot_to_incident for the size cap (#1489) and called in place, so it runs in
# _migrate_slot_to_incident's scope.
_incident_prune_registry() {
  # Prune the now-stale admin entry BEFORE we free the slot. A
  # concurrent claim that races in immediately after the subsequent
  # lock mv must see a CLEAN registry — ``git worktree add $wt_path``
  # would otherwise trip on the dangling entry and create a bogus
  # ``worktree_add_failed`` incident. Prune failure here is fatal:
  # freeing the slot while the admin entry lingers would hand the
  # race to every concurrent claimant.
  local prune_err prune_diag
  prune_err="$(mktemp)" || {
    _rollback_partial_migration "$wt_path" "$incident_wt_dir" "$incident_lock_dir" "$_wt_moved" \
      "could not allocate prune stderr file"
    { __r__incident_prune_registry=$?; return 0; }
  }
  if ! git -C "$REPO" worktree prune --expire now >/dev/null 2>"$prune_err"; then
    prune_diag="$(cat "$prune_err" 2>/dev/null || true)"
    rm -f "$prune_err"
    _rollback_partial_migration "$wt_path" "$incident_wt_dir" "$incident_lock_dir" "$_wt_moved" \
      "race-closing 'git worktree prune --expire now' failed for incident '$incident_id' before the lock mv: $(printf '%s' "$prune_diag" | _compact_diag)"
    { __r__incident_prune_registry=$?; return 0; }
  fi
  rm -f "$prune_err"
  return 0
}


# Create the durable incident dir, mirror the metadata into it and snapshot the git state, before the prune
# Split out of _migrate_slot_to_incident for the size cap (#1489) and called in place, so it runs in
# _migrate_slot_to_incident's scope.
_incident_stamp_durable_metadata() {
  # Write the durable incident breadcrumbs BEFORE the prune, so the
  # snapshot helper can still read the (soon-to-be-pruned) linked-
  # worktree admin dir via the ``.git`` pointer — the prune would
  # otherwise delete ``admin_dir/HEAD`` and the snapshot would
  # degrade to ``original_branch=?`` / ``original_head_sha=?``.
  if [[ ! -d "$incident_wt_dir" ]]; then
    if ! mkdir -p "$incident_wt_dir" 2>/dev/null; then
      _rollback_partial_migration "$wt_path" "$incident_wt_dir" "$incident_lock_dir" "$_wt_moved" \
        "could not mkdir durable incident dir '$incident_wt_dir'"
      { __r__incident_stamp_durable_metadata=$?; return 0; }
    fi
  fi
  if ! _write_incident_metadata_dir "${incident_wt_dir}/${INCIDENT_METADATA_DIR_NAME}" "$ts" "$reason" "$blocked" "$sname" "$wt_path"; then
    _rollback_partial_migration "$wt_path" "$incident_wt_dir" "$incident_lock_dir" "$_wt_moved" \
      "incident metadata mirror failed for '$incident_wt_dir'"
    { __r__incident_stamp_durable_metadata=$?; return 0; }
  fi
  if [[ -e "${incident_wt_dir}/.git" ]]; then
    if ! _preserve_incident_worktree_git_metadata "$incident_wt_dir"; then
      _rollback_partial_migration "$wt_path" "$incident_wt_dir" "$incident_lock_dir" "$_wt_moved" \
        "could not preserve incident git snapshot inside '$incident_wt_dir'"
      { __r__incident_stamp_durable_metadata=$?; return 0; }
    fi
  fi
  return 0
}
