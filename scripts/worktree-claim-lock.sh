# shellcheck shell=bash
# worktree-claim helpers: take a pool slot's lock for cmd_claim. Sourced by worktree-claim.sh
# (split out of cmd_claim for the size cap, #1489).

# Try one pool slot for cmd_claim: take or reuse its lock, create or repair its worktree, bring it to the
# default branch, and print the claim's exports
# Split out of cmd_claim for the size cap (#1489) and called in place, so it runs in cmd_claim's scope (one
# iteration of its loop).
_claim_try_slot() {
  local sname ld reused_existing_claim=0 had_preexisting_worktree=0 __r__claim_slot_identity=''
  local claim_split_added=0 claim_split_created_branch=0  # this claim added the worktree / its home branch
  _claim_slot_identity
  [[ -z "$__r__claim_slot_identity" ]] || return "$__r__claim_slot_identity"
  _claim_refuse_own_populating_slot || return 0

  local __r__claim_take_slot_lock=''
  _claim_take_slot_lock
  [[ -z "$__r__claim_take_slot_lock" ]] || return "$__r__claim_take_slot_lock"

  # wt_path is where the claim works on the slot: its staging path until it is ready (worktree-claim-stage.sh).
  local wt_path="${WORKTREE_ROOT}/${sname}" slot_path="${WORKTREE_ROOT}/${sname}"

  local __r__claim_skip_regular_clone=''
  _claim_skip_regular_clone
  [[ -z "$__r__claim_skip_regular_clone" ]] || return "$__r__claim_skip_regular_clone"

  _claim_record_slot_paths


  local __r__claim_create_worktree=''
  _claim_create_worktree
  [[ -z "$__r__claim_create_worktree" ]] || { _claim_stage_tidy; return "$__r__claim_create_worktree"; }
  # hstack#5683: the slot is taken; a top-level claim finishes it outside the mutex (worktree-claim-split.sh).
  ! _claim_split_hands_off || return 0
  _claim_try_slot_finish
}

# The rest of a slot's claim once its lock is taken and its worktree added: populate, bring it to origin/main, move
# it to the slot path, stamp it and print the exports. Runs in _claim_try_slot's scope: under the mutex, or in the
# unlocked parent from the scope a locked child handed off (_claim_split_finish), where each failure step takes a
# bounded hold of its own. A slot given up on while staged leaves no empty staging dir (_claim_stage_tidy).
_claim_try_slot_finish() {
  local rc=0
  _claim_try_slot_finish_steps || rc=$?
  _claim_stage_tidy
  return "$rc"
}

_claim_try_slot_finish_steps() {
  _claim_split_populate || return 0
  _claim_require_linked_worktree
  [[ -z "$__r__claim_try_slot" ]] || return 0

  local __r__claim_prepare_fresh_claim=''
  _claim_prepare_fresh_claim
  [[ -z "$__r__claim_prepare_fresh_claim" ]] || return "$__r__claim_prepare_fresh_claim"

  _claim_require_checkout_mode || return 0
  _claim_stage_publish || return 0  # the slot path appears only now, ready
  _claim_stamp_session || return 1
  # Under the mutex: a claim admitting itself there read the free space before it scans the reservations, so one
  # retired in between would be counted in neither.
  _claim_split_locked _claim_split_clear_populating || { __r__claim_try_slot=1; return 0; }

  _claim_print_exports
  { __r__claim_try_slot=0; return 0; }
  return 0
}

# Abort the claim when the slot path is still not a linked git worktree
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_require_linked_worktree() {
  [[ -f "$wt_path/.git" ]] || _claim_split_locked _claim_refuse_unlinked_worktree
  return 0
}

# Quarantine the slot whose path is not a linked git worktree and stop the claim.
_claim_refuse_unlinked_worktree() {
  if [[ ! -f "$wt_path/.git" ]]; then
    if ! quarantine_slot "not_linked_worktree" "$wt_path"; then
      echo "ERROR: quarantine of slot '$sname' failed (not a linked worktree at '$wt_path'). Aborting claim so operator can investigate." >&2
      { __r__claim_try_slot=1; return 0; }
    fi
    echo "ERROR: claimed slot '$sname' is not a linked git worktree: $wt_path" >&2
    echo "ERROR: recovery: verify '$wt_path' is the expected slot path, then" \
         "'bash ${_wc_entry} release $sname' before re-claiming." >&2
    { __r__claim_try_slot=1; return 0; }
  fi
  return 0
}

# hstack#4484: read the slot's checkout mode BEFORE anything is stamped or exported. A read that fails stops the
# claim with no export (_claim_stop_unreadable_mode sets __r__claim_try_slot) and returns 1. A slot this claim just
# reset holds no work, so it is quarantined like a slot whose reset failed; a slot the session already held keeps
# its work and its lock in place (moving it would take that work from its owner, hstack#3743).
_claim_require_checkout_mode() {
  _claim_read_checkout_mode "$wt_path" && return 0
  _claim_split_locked _claim_refuse_unreadable_mode
  return 1
}

# The slot whose checkout mode could not be read: stop the claim, quarantining a slot this claim just reset.
_claim_refuse_unreadable_mode() {
  if [[ "$reused_existing_claim" -eq 1 ]]; then
    _claim_stop_unreadable_mode "This session already held it, so it was left in place, still held."
  elif quarantine_slot "checkout_mode_unreadable" "$wt_path"; then
    _claim_drop_abandoned_branch
    _claim_stop_unreadable_mode "It was quarantined, as every slot whose reset fails is ('bash ${_wc_entry} incidents list')."
  else
    _claim_stop_unreadable_mode "Quarantining it failed too (see above): inspect '${wt_path}' and its lock '${ld}'."
  fi
  return 1
}

# Resolve physical slot identity before acquiring or reusing its lock, including same-session claims.
_claim_slot_identity() {
  local owner
  sname=$(_slot_name "$agent" "$i")
  if ! owner="$(_slot_declared_agent "$sname")"; then
    __r__claim_slot_identity=1
    return 0
  fi
  if [[ -n "$owner" && "$owner" != "$agent" ]]; then
    slot_skip_reasons+=("${sname}: belongs to agent ${owner}")
    __r__claim_slot_identity=0
    return 0
  fi
  ld=$(_lock_dir "$sname")
  if [[ -d "${WORKTREE_ROOT}/${sname}/.git" || -f "${WORKTREE_ROOT}/${sname}/.git" ]]; then
    had_preexisting_worktree=1
  fi
}

# Take the slot lock (fresh, migrated legacy quarantine, our own earlier claim, or a safely reclaimed stale
# lock), or record why the slot is skipped
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_take_slot_lock() {
  # Try atomic claim. After mkdir succeeds, write heartbeat FIRST then token,
  # so a concurrent claimant that races in between mkdir and token-write
  # sees a non-stale heartbeat and correctly skips the slot instead of
  # wiping our dir. Without this ordering, _is_stale() returns true for a
  # lock dir that has no heartbeat yet, causing the racer to rm -rf our slot.
  _claim_stage_note_taking "$sname" "$token"  # first, so a claim stopped at its hold bound gives this slot back
  if mkdir "$ld" 2>/dev/null; then
    touch "$ld/heartbeat"
    echo "$token" > "$ld/token"
  # Legacy in-place quarantine: the pre-sidecar design preserved
  # the lock here with a ``fail_reason`` breadcrumb. Under the
  # current sidecar default (``HSTACK_WORKTREE_SIDECAR`` unset or
  # any value other than ``0``), migrate the wedged state on the
  # fly and proceed with the claim; operators who want the legacy
  # in-place behaviour set ``HSTACK_WORKTREE_SIDECAR=0`` to opt
  # out (issue #638 flipped the default from opt-in to opt-out).
  elif [[ -f "$ld/fail_reason" ]]; then
    local __r__claim_migrate_legacy_quarantine=''
    _claim_migrate_legacy_quarantine
    [[ -z "$__r__claim_migrate_legacy_quarantine" ]] || { __r__claim_take_slot_lock="$__r__claim_migrate_legacy_quarantine"; return 0; }
    [[ -z "$__r__claim_try_slot" ]] || { __r__claim_take_slot_lock=0; return 0; }
  else
    _claim_take_existing_lock
  fi
  return 0
}

# The slot's lock already exists and is not a legacy quarantine: reuse our own earlier claim, reclaim a stale
# lock when safe, or record that another session holds it.
# Split out of _claim_take_slot_lock for the size cap (#1489): it is that function's former trailing elif
# chain, called as its last statement, so it answers through __r__claim_take_slot_lock.
_claim_take_existing_lock() {
  local elsewhere=""
  if [[ -f "$ld/token" ]] && [[ "$(cat "$ld/token")" == "$token" ]]; then
    _touch_heartbeat "$sname"
    if _claim_lock_is_elsewhere; then
      slot_skip_reasons+=("  - $sname: this session holds it at ${elsewhere}, in another pool root")
      { __r__claim_take_slot_lock=0; return 0; }
    fi
    reused_existing_claim=1
  elif _is_stale "$sname"; then
    local __r__claim_reclaim_stale_lock=''
    _claim_reclaim_stale_lock
    [[ -z "$__r__claim_reclaim_stale_lock" ]] || { __r__claim_take_slot_lock="$__r__claim_reclaim_stale_lock"; return 0; }
  else
    _claim_note_held_slot
    { __r__claim_take_slot_lock=0; return 0; }
  fi
  return 0
}

# 0, with the caller's `elsewhere` set, when this session's lock names an existing worktree of the same slot name in
# ANOTHER pool root, or a path that cannot be read. Every pool root of a repository shares the slot locks, so reusing
# that lock here would rename or drop the only thing that protects the other worktree, and the next claim there would
# hand it to another session. A recorded worktree that is gone needs no lock: the slot is built here, as before.
_claim_lock_is_elsewhere() {
  [[ -e "$ld/worktree_path" ]] || return 1
  _read_lock_field elsewhere "$ld/worktree_path" || { elsewhere="a path that cannot be read (above)"; return 0; }
  [[ "${elsewhere##*/}" == "$sname" && -e "$elsewhere/.git" && ! "$elsewhere" -ef "${WORKTREE_ROOT}/${sname}" ]]
}

# Record why a slot held by another session is skipped
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_note_held_slot() {
  # Fresh lock exists, not ours, not stale. Could be:
  #   (a) actively held by another session
  #   (b) auto-quarantined from a prior poisoned-slot detection
  #       (hstack#185) — lock dir carries ``fail_reason`` breadcrumbs
  #   (c) lock metadata unreadable / corrupt
  #
  # Distinguish three token-read outcomes so the operator can tell
  # whether the slot is genuinely held, or the lock metadata is
  # unreadable (permission / corruption):
  #   * readable + non-empty → truncated prefix for log context
  #   * readable + empty     → "(token file empty)"
  #   * unreadable           → emits the cat stderr via the skip
  #     reason AND the specific error, instead of collapsing to
  #     ``?`` and hiding the cause (fail-loud rule).
  local held_token="" read_err=""
  if read_err="$(cat "$ld/token" 2>&1 >/dev/null)"; then
    held_token="$(head -c 24 "$ld/token" 2>/dev/null || printf '')"
    if [[ -z "$held_token" ]]; then
      slot_skip_reasons+=("  - $sname: held by another session, but token file '$ld/token' is empty — lock metadata may be corrupt; consider 'bash ${_wc_entry} release $sname --force' if this persists")
    else
      slot_skip_reasons+=("  - $sname: held by another session (token prefix: $held_token); wait for release${POOL_BUMP_HINT}")
    fi
  else
    slot_skip_reasons+=("  - $sname: lock at '$ld' exists but token file is unreadable — cat stderr: ${read_err}; investigate permissions/filesystem before forcing a release")
  fi
  return 0
}

# A stale lock: retake it only when the slot is inactive, safe to reclaim and its lock unchanged since
# inspection
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_reclaim_stale_lock() {
  local existing_wt_path stale_fingerprint
  _claim_may_inspect_stale || return 0
  if ! stale_fingerprint="$(_lock_fingerprint "$ld")"; then
    WORKTREE_CLAIM_AUTO_CLEAN_REFUSED=1
    slot_skip_reasons+=("  - $sname: stale lock metadata unreadable: $stale_fingerprint; leave ownership intact")
    { __r__claim_reclaim_stale_lock=0; return 0; }
  fi
  existing_wt_path="$(cat "$ld/worktree_path")"
  # Probe the physical slot too: a missing/wrong metadata path must
  # never hide a live process in the path this claim will reset.
  if ! _worktree_is_inactive "${WORKTREE_ROOT}/${sname}" "stale claim"; then
    slot_skip_reasons+=("  - $sname: stale heartbeat but live or unknown process use; slot preserved at ${WORKTREE_ROOT}/${sname}")
    { __r__claim_reclaim_stale_lock=0; return 0; }
  fi
  local stale_slot_root="${WORKTREE_ROOT}/${sname}"
  # Judge the physical slot as well as the recorded path: wrong or
  # missing metadata must not let a dirty slot through to the reset.
  if ! _worktree_lock_is_safe_to_reclaim "$stale_slot_root" \
     || { [[ "$existing_wt_path" != "$stale_slot_root" ]] && ! _worktree_lock_is_safe_to_reclaim "$existing_wt_path"; }; then
    _claim_preserve_unsafe_stale
    [[ -z "$__r__claim_reclaim_stale_lock" ]] || return 0
  else
    _claim_retake_stale_lock
    [[ -z "$__r__claim_reclaim_stale_lock" ]] || return 0
  fi
  return 0
}

# The probes of a stale slot (lsof, git status) run under the mutex every claim waits on. After the first one, a walk
# that has held it for CLAIM_STALE_INSPECT_SECONDS leaves the later stale slots to the cleanup, which probes unlocked,
# and goes on to a free index. UNVALIDATED: 20 s. Runs in _claim_reclaim_stale_lock's scope.
CLAIM_STALE_INSPECT_SECONDS=20 CLAIM_STALE_INSPECTED=0
_claim_may_inspect_stale() {
  if [[ "$CLAIM_STALE_INSPECTED" -eq 0 || $((SECONDS - CLAIM_BEGAN_AT)) -lt "$CLAIM_STALE_INSPECT_SECONDS" ]]; then
    CLAIM_STALE_INSPECTED=1
    return 0
  fi
  slot_skip_reasons+=("  - $sname: stale lock not inspected: this claim has held the shared mutex for $((SECONDS - CLAIM_BEGAN_AT)) s; left to 'bash ${_wc_entry} clean --auto-safe' and the hourly reclaim")
  __r__claim_reclaim_stale_lock=0
  return 1
}

# Re-check the slot is inactive and its lock unchanged since inspection, then replace the lock with ours
# Split out of _claim_reclaim_stale_lock for the size cap (#1489) and called in place, so it runs in
# _claim_reclaim_stale_lock's scope.
_claim_retake_stale_lock() {
  if ! _worktree_is_inactive "${WORKTREE_ROOT}/${sname}" "stale reclaim" || ! _stale_lock_is_unchanged "$ld" "$stale_fingerprint"; then
    slot_skip_reasons+=("  - $sname: stale reclaim refused after inspection; original slot and lock preserved")
    { __r__claim_reclaim_stale_lock=0; return 0; }
  fi
  rm -rf "$ld"
  mkdir "$ld"
  touch "$ld/heartbeat"
  echo "$token" > "$ld/token"
  return 0
}

# Report a stale but dirty slot, which is left in place: a stale heartbeat does not prove its owner is gone
# Split out of _claim_reclaim_stale_lock for the size cap (#1489) and called in place, so it runs in
# _claim_reclaim_stale_lock's scope.
_claim_preserve_unsafe_stale() {
  # ``unsafe-stale``: heartbeat expired but the worktree carries
  # uncommitted edits or unpublished commits. A stale heartbeat is
  # NOT proof the owner is gone: an agent editing through absolute
  # paths has no CWD and no open file in the slot between edits, so
  # "stale + dirty" and "live + mid-thought" are the same observable
  # state. Moving the slot (the pre-#1682 ``unsafe_stale_auto_migrated``
  # sidecar migration) freed the path for the next claimant while the
  # owner kept writing into it. Preserve the slot in place and report
  # it; only an explicit operator ``release <slot> --force`` (which
  # quarantines tracked edits and unpublished commits to the incident
  # sidecar) may move it.
  # ``HSTACK_WORKTREE_SIDECAR`` no longer changes this branch: no
  # setting may move a slot on staleness alone (hstack#1682).
  local unsafe_stale_path="$stale_slot_root"
  [[ -n "$existing_wt_path" && "$existing_wt_path" != "$stale_slot_root" ]] && unsafe_stale_path="$stale_slot_root (recorded: $existing_wt_path)"
  echo "worktree-claim: REFUSAL_REASON=UNSAFE_STALE_PRESERVED slot '$sname' at '$unsafe_stale_path' has a stale heartbeat but carries uncommitted or unpublished work; a stale heartbeat does not prove its owner is gone, so the slot is left in place untouched. Once you have confirmed the owner is gone and rescued any untracked files, 'bash ${_wc_entry} release $sname --force' quarantines its tracked edits and unpublished commits to the incident sidecar (untracked-only files are dropped by release)." >&2
  slot_skip_reasons+=("  - $sname: stale lock but worktree not safe to reclaim (uncommitted/unpublished work at $unsafe_stale_path); preserved in place. After confirming the owner is gone and rescuing untracked files, 'bash ${_wc_entry} release $sname --force' quarantines tracked edits and unpublished commits to the incident sidecar")
  { __r__claim_reclaim_stale_lock=0; return 0; }
  return 0
}

# In _claim_migrate_legacy_quarantine's scope, before its lock moves: a tree that a dead claim quarantined while staged
# goes back to the slot path, to be migrated with the lock; once the lock is gone, nothing says the tree is evidence.
# Returns 1 when the claim stops (that failed, said) or skips the slot (the tree is not at the slot path, said).
_claim_unstage_legacy_quarantine() {
  if ! _claim_stage_reap; then
    __r__claim_try_slot=1
    return 1
  fi
  _claim_stage_quarantine_elsewhere "$ld" "$sname" || return 0
  slot_skip_reasons+=("  - $sname: quarantined (fail_reason=$qreason), and its worktree is not at the slot path (above); left as it is")
  __r__claim_migrate_legacy_quarantine=0
  return 1
}

# A lock still carrying a pre-sidecar fail_reason: migrate it to the incident sidecar and retake the lock, or
# record why the slot is skipped
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_migrate_legacy_quarantine() {
  local qreason qpath qfailed_at
  qreason="$(cat "$ld/fail_reason" 2>/dev/null || echo "unknown")"
  qpath="$(cat "$ld/worktree_path" 2>/dev/null || echo "?")"
  qfailed_at="$(cat "$ld/failed_at" 2>/dev/null || echo "?")"
  if [[ "${HSTACK_WORKTREE_SIDECAR:-1}" != "0" ]]; then
    _claim_unstage_legacy_quarantine || return 0
    local legacy_expected_slot_root="${WORKTREE_ROOT}/${sname}"
    local legacy_path_arg="$qpath"
    if [[ -z "$legacy_path_arg" || "$legacy_path_arg" == "?" ]]; then
      legacy_path_arg="$legacy_expected_slot_root"
    fi
    if ! _worktree_path_matches_expected_root "$legacy_path_arg" "$legacy_expected_slot_root" "worktree-claim legacy quarantine migration for slot '$sname'"; then
      slot_skip_reasons+=("  - $sname: legacy quarantine (fail_reason=$qreason, failed_at=$qfailed_at) has corrupt worktree_path '$legacy_path_arg' that does not match expected slot root '$legacy_expected_slot_root'; inspect '$ld' manually before retrying sidecar migration")
      { __r__claim_migrate_legacy_quarantine=0; return 0; }
    fi
    local _legacy_mig_rc=0
    _migrate_slot_to_incident "$ld" "$legacy_path_arg" "$qreason" "$legacy_path_arg" || _legacy_mig_rc=$?
    _claim_apply_legacy_migration_result  # its answer is in the __r__ variables
  else
    slot_skip_reasons+=("  - $sname: auto-quarantined (fail_reason=$qreason, failed_at=$qfailed_at) — inspect '$qpath' then clear with 'bash ${_wc_entry} release $sname --force' after remediation (HSTACK_WORKTREE_SIDECAR=0 opted out of the default sidecar auto-migration; unset it or set to 1 to re-enable)")
    { __r__claim_migrate_legacy_quarantine=0; return 0; }
  fi
  return 0
}

# Act on _migrate_slot_to_incident's result: retake the lock (0), skip the preserved slot (1), or abort on
# partial state (2)
# Split out of _claim_migrate_legacy_quarantine for the size cap (#1489) and called in place, so it runs in
# _claim_migrate_legacy_quarantine's scope.
_claim_apply_legacy_migration_result() {
  case "$_legacy_mig_rc" in
    0)
      if mkdir "$ld" 2>/dev/null; then
        touch "$ld/heartbeat"
        echo "$token" > "$ld/token"
      else
        slot_skip_reasons+=("  - $sname: migrated legacy quarantine to incident sidecar but could not re-mkdir lock; next claim will try again")
        { __r__claim_migrate_legacy_quarantine=0; return 0; }
      fi
      ;;
    1)
      slot_skip_reasons+=("  - $sname: legacy quarantine (fail_reason=$qreason, failed_at=$qfailed_at) could not auto-migrate to the incident sidecar, but autofix-rolled-back cleanly and preserved the in-place quarantine at '$legacy_path_arg'; inspect there or retry the claim to re-attempt migration")
      { __r__claim_migrate_legacy_quarantine=0; return 0; }
      ;;
    2|*)
      echo "ERROR: worktree-claim: PARTIAL STATE migrating legacy quarantine slot '$sname' (fail_reason=$qreason) — sidecar migration failed AND the autofix rollback could not restore the pre-migration layout at '$legacy_path_arg'. Inspect '$INCIDENTS_WORKTREE_DIR' and '$INCIDENTS_TMP_DIR' before retrying." >&2
      { __r__claim_try_slot=1; return 0; }
      ;;
  esac
  return 0
}
