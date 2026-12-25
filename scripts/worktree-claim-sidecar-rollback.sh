# shellcheck shell=bash
# worktree-claim-sidecar.sh, part 2 of 3: the autofix rollback of a partial migration and the bulk sidecar-migrate-stale command.
# Sourced by worktree-claim-sidecar.sh in file order (split for the size cap, #1489); not executable on its own.

_rollback_path_state() {
  # Walk up to the nearest existing ancestor so an unsearchable parent
  # fails loud instead of collapsing into "target absent".
  local target="${1:-}"
  [[ -n "$target" ]] || {
    printf 'absent\n'
    return 0
  }
  if [[ -e "$target" || -L "$target" ]]; then
    printf 'present\n'
    return 0
  fi

  local probe="$target"
  while true; do
    probe="$(dirname "$probe")"
    if [[ "$probe" == "$target" ]]; then
      printf 'absent\n'
      return 0
    fi
    if [[ -e "$probe" || -L "$probe" ]]; then
      if [[ -d "$probe" && ! -x "$probe" ]]; then
        printf 'inaccessible:%s\n' "$probe"
      else
        printf 'absent\n'
      fi
      return 0
    fi
  done
}

_rollback_remove_path_strict() {
  local target="${1:-}"
  local label="${2:-path}"
  local cause="${3:-unspecified failure}"
  [[ -n "$target" ]] || return 0

  local target_state
  target_state="$(_rollback_path_state "$target")"
  case "$target_state" in
    absent)
      return 0
      ;;
    inaccessible:*)
      echo "ERROR: _migrate_slot_to_incident: ${cause}. PARTIAL STATE: could not determine whether ${label} '$target' exists during rollback because ancestor '${target_state#inaccessible:}' is not searchable. Operator MUST inspect before reuse." >&2
      return 1
      ;;
  esac

  local __r__rollback_rm_path=''
  _rollback_rm_path
  [[ -z "$__r__rollback_rm_path" ]] || return "$__r__rollback_rm_path"
  _rollback_verify_removed
}

# Confirm the rollback-owned path is really gone, or report what is left
# Split out of _rollback_remove_path_strict for the size cap (#1489) and called in place, so it runs in
# _rollback_remove_path_strict's scope.
_rollback_verify_removed() {
  target_state="$(_rollback_path_state "$target")"
  case "$target_state" in
    absent)
      return 0
      ;;
    present)
      echo "ERROR: _migrate_slot_to_incident: ${cause}. PARTIAL STATE: rollback reported ${label} '$target' removed but it still exists on disk. Operator MUST inspect before reuse." >&2
      return 1
      ;;
    inaccessible:*)
      echo "ERROR: _migrate_slot_to_incident: ${cause}. PARTIAL STATE: could not verify removal of ${label} '$target' because ancestor '${target_state#inaccessible:}' is not searchable. Operator MUST inspect before reuse." >&2
      return 1
      ;;
  esac
}


# Remove the rollback-owned path, reporting a failed removal as partial state
# Split out of _rollback_remove_path_strict for the size cap (#1489) and called in place, so it runs in
# _rollback_remove_path_strict's scope.
_rollback_rm_path() {
  local rm_err rm_diag
  rm_err="$(mktemp)" || {
    echo "ERROR: _migrate_slot_to_incident: ${cause}. PARTIAL STATE: could not allocate stderr capture while removing ${label} '$target' during rollback. Operator MUST inspect before reuse." >&2
    { __r__rollback_rm_path=1; return 0; }
  }
  if ! rm -rf "${target:?}" 2>"$rm_err"; then
    rm_diag="$(cat "$rm_err" 2>/dev/null || true)"
    rm -f "$rm_err"
    echo "ERROR: _migrate_slot_to_incident: ${cause}. PARTIAL STATE: could not remove ${label} '$target' during rollback ($(printf '%s' "$rm_diag" | _compact_diag)). Operator MUST inspect before reuse." >&2
    { __r__rollback_rm_path=1; return 0; }
  fi
  rm -f "$rm_err"
  return 0
}


_rollback_partial_migration() {
  # Autofix for partial ``_migrate_slot_to_incident`` failures
  # (issue #638 Option B). Called from every post-worktree-mv error
  # path; restores the original worktree to its starting position
  # and removes the half-created sidecar so the slot stays usable.
  #
  # Args: $1 = original wt path; $2 = incident wt dir;
  #       $3 = incident lock dir; $4 = _wt_moved flag (0|1);
  #       $5 = caller's failure-cause one-liner (no trailing dot).
  #
  # Return: 1 if the autofix fully restored the pre-migration state
  # (or nothing needed restoring), 2 if a manual operator inspection
  # is required because the rollback could not complete.
  local original_wt_path="${1:-}"
  local incident_wt_dir="${2:-}"
  local incident_lock_dir="${3:-}"
  local wt_moved="${4:-0}"
  local cause="${5:-unspecified failure}"

  local __r__rollback_unmoved_migration=''
  _rollback_unmoved_migration
  [[ -z "$__r__rollback_unmoved_migration" ]] || return "$__r__rollback_unmoved_migration"

  # Worktree mv DID run. Try to mv it back.
  if [[ -z "$original_wt_path" ]]; then
    echo "ERROR: _migrate_slot_to_incident: ${cause}. PARTIAL STATE: worktree moved to '$incident_wt_dir' but the original path is unknown (caller passed empty wt_path); cannot autofix. Operator MUST inspect '$incident_wt_dir' and decide whether to restore manually." >&2
    return 2
  fi

  if [[ -e "$original_wt_path" ]]; then
    # Something already exists at the original path — refuse to clobber.
    echo "ERROR: _migrate_slot_to_incident: ${cause}. PARTIAL STATE: cannot autofix-rollback worktree '$incident_wt_dir' → '$original_wt_path' because the target path already exists (concurrent recreation?). Operator MUST inspect both paths." >&2
    return 2
  fi

  local rollback_mv_diag=""
  if ! rollback_mv_diag="$(mv "$incident_wt_dir" "$original_wt_path" 2>&1)"; then
    echo "ERROR: _migrate_slot_to_incident: ${cause}. PARTIAL STATE: autofix-rollback 'mv $incident_wt_dir → $original_wt_path' failed ($(printf '%s' "$rollback_mv_diag" | _compact_diag)); the original worktree is now stranded under the incident dir. Operator MUST inspect '$incident_wt_dir' and recover manually." >&2
    return 2
  fi

  local __r__rollback_reattach_and_clean=''
  _rollback_reattach_and_clean
  [[ -z "$__r__rollback_reattach_and_clean" ]] || return "$__r__rollback_reattach_and_clean"
  echo "worktree-claim: ${cause}; autofix-rolled-back worktree '$incident_wt_dir' → '$original_wt_path'. Slot is in its pre-migration state; safe to retry." >&2
  return 1
}

# Reattach the restored worktree's git pointer and remove the half-created sidecar metadata
# Split out of _rollback_partial_migration for the size cap (#1489) and called in place, so it runs in
# _rollback_partial_migration's scope.
_rollback_reattach_and_clean() {
  local restored_snapshot_path="${original_wt_path}/.git.incident-snapshot"
  if [[ -f "$restored_snapshot_path" ]]; then
    if ! _restore_worktree_git_pointer_from_snapshot "$original_wt_path"; then
      echo "ERROR: _migrate_slot_to_incident: ${cause}. PARTIAL STATE: rollback restored files to '$original_wt_path' but could not reattach the linked-worktree git metadata. Operator MUST inspect the restored slot before reuse." >&2
      { __r__rollback_reattach_and_clean=2; return 0; }
    fi
  fi

  # Rollback succeeded — clean up any half-created sidecar metadata.
  if ! _rollback_remove_path_strict "${original_wt_path}/${INCIDENT_METADATA_DIR_NAME}" "restored incident metadata mirror" "$cause"; then
    { __r__rollback_reattach_and_clean=2; return 0; }
  fi
  if ! _rollback_remove_path_strict "$restored_snapshot_path" "incident git snapshot" "$cause"; then
    { __r__rollback_reattach_and_clean=2; return 0; }
  fi
  if ! _rollback_remove_path_strict "$incident_lock_dir" "incident lock dir" "$cause"; then
    { __r__rollback_reattach_and_clean=2; return 0; }
  fi
  return 0
}


# The worktree never moved: remove the rollback-owned incident dirs and report that nothing else changed
# Split out of _rollback_partial_migration for the size cap (#1489) and called in place, so it runs in
# _rollback_partial_migration's scope.
_rollback_unmoved_migration() {
  # Nothing to roll back if the worktree mv never ran — the lock is
  # still in place. We may still have created a metadata-only
  # ``$incident_wt_dir/.hstack-incident`` stub before prune; remove
  # the whole per-incident dir because this function fully owns it in
  # the ``wt_moved=0`` path. If that cleanup itself fails, surface
  # rc=2 — the caller cannot pretend the rollback left no residue.
  if [[ "$wt_moved" -eq 0 ]]; then
    if ! _rollback_remove_path_strict "$incident_wt_dir" "rollback-owned incident dir" "$cause"; then
      { __r__rollback_unmoved_migration=2; return 0; }
    fi
    if ! _rollback_remove_path_strict "$incident_lock_dir" "rollback-owned incident lock dir" "$cause"; then
      { __r__rollback_unmoved_migration=2; return 0; }
    fi
    echo "ERROR: _migrate_slot_to_incident: ${cause}. No on-disk state was modified; slot left as-is for the next claim." >&2
    { __r__rollback_unmoved_migration=1; return 0; }
  fi
  return 0
}


cmd_sidecar_migrate_stale() {
  # Bulk operator-driven recovery: walk every legacy in-place
  # quarantine lock owned by this repo (``${LOCK_PREFIX}-*.lock``
  # with a ``fail_reason`` breadcrumb) and migrate each to the
  # incident sidecar via ``_migrate_slot_to_incident``. This is the
  # complement to the on-claim auto-migration gated by
  # ``HSTACK_WORKTREE_SIDECAR=1`` — that path only drains a slot
  # once a fresh ``claim`` happens to touch it, while this bulk
  # command drains every wedge in one pass without launching a
  # claim. Optional first arg filters by agent slug prefix.
  #
  # Always migrates regardless of ``HSTACK_WORKTREE_SIDECAR`` —
  # the operator typed ``sidecar-migrate-stale`` on purpose, the
  # env-var gate exists to keep claim's default opt-in safe.
  local filter="${1:-}"
  local migrated=0 skipped=0 failed=0
  for slot_dir in "${LOCK_PREFIX}"-*.lock; do
    [[ -d "$slot_dir" ]] || continue
    [[ -f "$slot_dir/fail_reason" ]] || { skipped=$((skipped + 1)); continue; }
    local sname
    sname="$(_slot_from_lock_dir "$slot_dir")"
    if [[ -n "$filter" ]]; then
      [[ "$sname" == "$filter" || "$sname" == "$filter"-* ]] || continue
    fi
    # A dead claim's staged, quarantined tree goes back first, to be migrated with its lock: this slot's, no other's.
    if ! _claim_stage_reap "$sname" || _claim_stage_quarantine_elsewhere "$slot_dir" "$sname"; then
      failed=$((failed + 1))
      continue
    fi
    local __r__migrate_stale_slot=''
    _migrate_stale_slot
    [[ -z "$__r__migrate_stale_slot" ]] || return "$__r__migrate_stale_slot"
  done
  echo "Migrated $migrated legacy quarantine(s); skipped $skipped non-quarantine lock(s); $failed failure(s)."
  if [[ "$failed" -gt 0 ]]; then
    return 1
  fi
}

# Migrate one legacy in-place quarantine to the sidecar, counting the outcome; a partial state stops the bulk
# run
# Split out of cmd_sidecar_migrate_stale for the size cap (#1489) and called in place, so it runs in
# cmd_sidecar_migrate_stale's scope.
_migrate_stale_slot() {
  local qreason qpath legacy_path_arg
  qreason="$(cat "$slot_dir/fail_reason" 2>/dev/null || echo "unknown")"
  qpath="$(cat "$slot_dir/worktree_path" 2>/dev/null || echo "")"
  legacy_path_arg="$qpath"
  if [[ -z "$legacy_path_arg" ]]; then
    legacy_path_arg="${WORKTREE_ROOT}/${sname}"
  fi
  local expected_slot_root="${WORKTREE_ROOT}/${sname}"
  if ! _worktree_path_matches_expected_root "$legacy_path_arg" "$expected_slot_root" "sidecar-migrate-stale migration for slot '$sname'"; then
    echo "ERROR: sidecar-migrate-stale: refusing to migrate slot '$sname' because lock worktree_path '$legacy_path_arg' does not match expected slot root '$expected_slot_root'." >&2
    { __r__migrate_stale_slot=1; return 0; }
  fi
  local _bulk_mig_rc=0
  _migrate_slot_to_incident "$slot_dir" "$legacy_path_arg" "$qreason" "$legacy_path_arg" || _bulk_mig_rc=$?
  _count_stale_migration_outcome
  [[ -z "$__r__migrate_stale_slot" ]] || return 0
  return 0
}

# Count one migration outcome; a partial state stops the bulk run with a summary
# Split out of _migrate_stale_slot for the size cap (#1489) and called in place, so it runs in
# _migrate_stale_slot's scope.
_count_stale_migration_outcome() {
  case "$_bulk_mig_rc" in
    0)
      migrated=$((migrated + 1))
      echo "Migrated legacy quarantine: slot=$sname reason=$qreason"
      ;;
    1)
      # Autofix rolled back; legacy quarantine still in place
      # and bulk run can move on to the next slot.
      failed=$((failed + 1))
      echo "ERROR: migration failed for slot '$sname' (fail_reason=$qreason); autofix-rolled-back cleanly. Slot remains in legacy in-place quarantine." >&2
      ;;
    2|*)
      # PARTIAL STATE — fail loud and stop the bulk run; the
      # operator must inspect before another claim/migration
      # against this pool.
      failed=$((failed + 1))
      echo "ERROR: PARTIAL STATE migrating slot '$sname' (fail_reason=$qreason). Aborting bulk migration so the half-state is not compounded." >&2
      echo "Bulk migrate-stale aborted: migrated=$migrated skipped=$skipped failed=$failed (partial state on slot '$sname')"
      { __r__migrate_stale_slot=1; return 0; }
      ;;
  esac
  return 0
}
