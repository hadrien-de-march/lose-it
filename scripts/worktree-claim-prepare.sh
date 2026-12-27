# shellcheck shell=bash
# worktree-claim helpers: quarantine a bad slot, bring a claimed slot to
# origin/main, stamp and export the claim. Sourced by worktree-claim.sh
# (split out of cmd_claim for the size cap, #1489).

# Stamp the session token and claimant PID in the worktree and record the claim session
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_stamp_session() {
  # hstack#5683: a slot finished outside the mutex had its agent stamped under it (the shared git config).
  [[ "$CLAIM_SPLIT_UNLOCKED" -eq 1 ]] || _claim_stamp_agent || return 1
  # Persist session token and the HOLDER PID used by
  # ``hstack worktree gc`` to detect dead-claim slots. This bash
  # process is short-lived (callers run ``eval "$(bash ... claim)"``),
  # so ``$$`` would be dead as soon as the export lines return and GC
  # would misclassify every active claim as DEAD_CLAIM. ``PPID`` is the
  # long-lived caller that continues holding the slot, 0 once it has ended.
  # hstack#6441: keep both markers out of `git add -A` in a consumer, whose .gitignore does not list them. First, so a
  # claim that fails between the two leaves no token that git would add.
  _claim_exclude_markers "$wt_path"
  if ! echo "$token" > "$wt_path/.hstack-session-token" || ! _claim_holder_pid > "$wt_path/.hstack-claim-pid"; then
    echo "ERROR: worktree-claim: cannot write ${_CLAIM_MARKER_FILES} in '${wt_path}'; claim not exported." >&2
    return 1
  fi
  # The claim pid above is usually a short-lived shell; record the
  # long-lived agent session so clean --auto-safe / gc can see it alive.
  _record_claim_session "$ld"
  return 0
}

# Record the claiming agent against the slot's home branch, in the shared git config: under the mutex.
_claim_stamp_agent() {
  if ! git -C "$REPO" config "branch.worktree-home/${sname}.hstack-agent" "$agent"; then
    echo "ERROR: worktree-claim: cannot record agent '${agent}' for slot '${sname}'; claim not exported." >&2
    return 1
  fi
}

# Stamp the claim time and the slot's worktree and root paths in its lock
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_record_slot_paths() {
  date -u +"%Y-%m-%dT%H:%M:%SZ" > "$ld/claimed_at"
  echo "$wt_path" > "$ld/worktree_path"
  if [[ "$reused_existing_claim" -eq 0 || ! -s "$ld/slot_root_path" ]]; then
    echo "$wt_path" > "$ld/slot_root_path"
  fi
  return 0
}

# On a fresh claim, check a pre-existing worktree is safe to force-reset and bring the slot to origin/main
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_prepare_fresh_claim() {
  # Reset newly claimed or reclaimed slots to a clean origin/main home branch.
  # Same-session idempotent reclaim must not wipe active in-flight work.
  #
  # Three-way output routing on every git command here:
  #   * stdout → &2 so progress / "Switched to branch …" /
  #     "Reset branch …" do not leak to cmd_claim's stdout (which
  #     the caller evals — hstack#77).
  #   * stderr captured into ``$reset_err`` so genuine failures
  #     surface with context. Silent ``2>/dev/null || true`` would
  #     let a failed ``git fetch`` or ``checkout -B`` leave the
  #     worktree on stale/wrong state without diagnostic.
  #   * non-zero exit quarantines the slot (preserves the lock dir
  #     with ``fail_reason`` breadcrumbs) and CONTINUES to the next
  #     slot, instead of aborting the claim. Previously a reset
  #     failure did ``rm -rf "$ld" && return 1`` which dropped the
  #     lock, exited cmd_claim, and let the next claim attempt land
  #     on the same poisoned slot and hit the identical failure
  #     indefinitely (hstack#185). Quarantining keeps the pool
  #     productive while preserving forensic breadcrumbs.
  if [[ "$reused_existing_claim" -eq 0 ]] && [[ -d "$wt_path/.git" || -f "$wt_path/.git" ]]; then
    reset_err="${TMPDIR:-/tmp}/hstack-wt-reset-$$.err"

    # Pre-reset safety probe (hstack#185). If the worktree already
    # exists on disk and is NOT cleanly on its home branch, decide
    # whether a force-reset can safely clobber it (no unpublished
    # commits, no live CWD inside it) or whether it must be
    # quarantined. Quarantine-and-continue is the key behavior that
    # prevents the infinite-retry loop on an orphaned dirty worktree
    # that hstack#185 documented.
    local pre_probe_branch="" pre_probe_requires_safety_check=0
    _claim_probe_needs_safety_check
    local __r__claim_quarantine_unsafe_preexisting=''
    _claim_quarantine_unsafe_preexisting
    [[ -z "$__r__claim_quarantine_unsafe_preexisting" ]] || { __r__claim_prepare_fresh_claim="$__r__claim_quarantine_unsafe_preexisting"; return 0; }
    [[ -z "$__r__claim_try_slot" ]] || { __r__claim_prepare_fresh_claim=0; return 0; }

    local __r__claim_bring_to_origin_main=''
    _claim_bring_to_origin_main
    [[ -z "$__r__claim_bring_to_origin_main" ]] || { __r__claim_prepare_fresh_claim="$__r__claim_bring_to_origin_main"; return 0; }
    [[ -z "$__r__claim_try_slot" ]] || { __r__claim_prepare_fresh_claim=0; return 0; }
  fi
  return 0
}

# Print the export lines the caller evals to enter the claimed slot
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_print_exports() {
  _wc_event claim "$wt_path" "" --reused "${reused_existing_claim:-0}"  # the event log; writes to stderr only
  # Export for eval
  echo "export WORKTREE_PATH=\"$wt_path\""
  echo "export HSTACK_CLAIM_TOKEN=\"$token\""
  if [[ "$claim_token_env_var_name" != "HSTACK_CLAIM_TOKEN" ]]; then
    echo "export ${claim_token_env_var_name}=\"$token\""
  fi
  echo "export HSTACK_WORKTREE_SLOT=\"$sname\""
  if [[ "$worktree_slot_env_var_name" != "HSTACK_WORKTREE_SLOT" ]]; then
    echo "export ${worktree_slot_env_var_name}=\"$sname\""
  fi
  _sparse_print_mode_exports "$wt_path"
  return 0
}

# Bring the slot to a clean tree on its home branch at origin/main; quarantine and skip it when that fails
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_bring_to_origin_main() {
  # Integrity reset. ``-f`` on checkout so a safe-to-force-reset
  # worktree (no unpublished commits, no live CWD) with dirty
  # tracked files gets restored to home without the "Your local
  # changes … would be overwritten" barrier that hstack#185 hit.
  # integrity_failure: which step failed and what git said, for the claim's failed-slot list (hstack#3726).
  local integrity_ok=1 integrity_failure="" reset_base=""
  # A pre-existing worktree is judged (hstack#3733) and moved to its staging path, to be reset away from the slot path.
  _claim_stage_out || { __r__claim_bring_to_origin_main=0; return 0; }
  _run_best_effort_reset "git fetch origin" \
    bash "$_wc_dir/git-fetch-locked.sh" -C "$wt_path" fetch origin  # host fetch lock + race retry (hstack#5742)
  # worktrees.sparse (hstack#4316): the cone is set before the checkout, so files outside it are never written.
  CLAIM_MODE_READ_FAILED=0
  _run_integrity_reset "git sparse-checkout (worktrees.sparse=${SPARSE_ENABLED})" _claim_sparse_set "$wt_path" || integrity_ok=0
  _run_integrity_reset "git checkout -f -B worktree-home/${sname} origin/main" \
    _claim_checkout_home_at_one_reading "worktree-home/${sname}" || integrity_ok=0
  if [[ "$integrity_ok" -eq 1 ]]; then
    _run_integrity_reset "git checkout -- ." \
      git -C "$wt_path" checkout -- . \
      || integrity_ok=0
  fi
  if [[ "$integrity_ok" -eq 1 ]]; then
    _run_integrity_reset "git clean -fdx" \
      git -C "$wt_path" clean -fdx \
      || integrity_ok=0
  fi
  rm -f "$reset_err"
  local postcondition_violation=""
  if [[ "$integrity_ok" -eq 1 ]] \
     && postcondition_violation="$(_worktree_claim_postcondition_violation "$wt_path" "worktree-home/${sname}" "$reset_base")"; then
    echo "ERROR: worktree-claim: POSTCONDITION violated for slot '$sname' at '$wt_path': ${postcondition_violation}. Refusing to export a slot that is not a clean tree on its home branch." >&2
    integrity_ok=0
    integrity_failure="post-condition violated: ${postcondition_violation}"
  fi
  [[ "$integrity_ok" -eq 1 ]] || _claim_split_locked _claim_quarantine_failed_integrity
  return 0
}

# Quarantine and skip a slot whose integrity steps failed even with --force
# Split out of _claim_bring_to_origin_main for the size cap (#1489) and called in place, so it runs in
# _claim_bring_to_origin_main's scope.
_claim_quarantine_failed_integrity() {
  if [[ "$integrity_ok" -eq 0 ]]; then
    # Even with -f, reset failed (git repo corruption, disk full,
    # permissions). Quarantine so the next claim doesn't hit the
    # same wall.
    if ! quarantine_slot "integrity_reset_failed" "$wt_path"; then
      echo "ERROR: quarantine of slot '$sname' failed after integrity-reset failure. Aborting claim so operator can investigate — a partially-migrated slot may have left a dangling git worktree registration." >&2
      { __r__claim_try_slot=1; return 0; }
    fi
    if [[ "$CLAIM_MODE_READ_FAILED" -eq 1 ]]; then
      _claim_drop_abandoned_branch
      _claim_stop_unreadable_mode "It was quarantined, as every slot whose reset fails is ('bash ${_wc_entry} incidents list')."
      return 0
    fi
    echo "worktree-claim: integrity reset failed for slot '$sname' even with --force. Continuing to next slot (hstack#185)." >&2
    slot_skip_reasons+=("  - $sname: auto-quarantined after integrity reset failed — inspect '$wt_path' for git corruption / permission issues, then 'bash ${_wc_entry} release $sname --force' (HSTACK_WORKTREE_SIDECAR=0 opted out of the default sidecar auto-migration; unset it or set to 1 to re-enable).")
    _claim_note_failed_slot "integrity reset failed and the slot was quarantined: ${integrity_failure:-no reason recorded}"
    _claim_drop_abandoned_branch
    { __r__claim_bring_to_origin_main=0; return 0; }
  fi
  return 0
}

# hstack#3726: a slot the claim gave up on must not leave its worktree-home/ branch behind. Each one left raised
# the next claim's scan bound (_claim_scan_bound counts branches), and one walk left 534 in the shared checkout.
# The branch goes only when it is an orphan (_slot_branch_drop_if_orphan): it never carries a commit origin/main
# lacks, and nothing still holds it. Otherwise it is kept and the reason said. Runs in _claim_try_slot's scope.
_claim_drop_abandoned_branch() {
  local keep_reason="" branch_tip="" rc=0
  _slot_branch_drop_if_orphan "$sname" || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    echo "worktree-claim: deleted branch 'worktree-home/${sname}' (tip ${branch_tip}, on origin/main) and its config along with the abandoned slot." >&2
  else
    echo "worktree-claim: kept branch 'worktree-home/${sname}' of the abandoned slot: ${keep_reason}." >&2
  fi
  return 0
}

# Skip a pre-existing worktree that is not safe to force-reset, and go on to the next slot index (never retry it:
# the legacy ``rm -rf "$ld" && return 1`` looped forever on one such slot, hstack#185).
# Such a worktree holds somebody's work: a PR branch whose claim lapsed, uncommitted or unpublished changes, a
# process in it. Under the sidecar default it is LEFT IN PLACE: quarantine_slot would move it into .incidents/, and
# on 2026-10-29 that took seven live PR worktrees from their owners (hstack#3743). The HSTACK_WORKTREE_SIDECAR=0
# opt-out keeps its in-place quarantine, which moves nothing. Quarantine-by-move stays for a slot whose reset failed
# (_claim_bring_to_origin_main). Split out of _claim_try_slot for the size cap (#1489) and called in place, so it
# runs in _claim_try_slot's scope.
_claim_quarantine_unsafe_preexisting() {
  [[ "$pre_probe_requires_safety_check" -eq 1 ]] || return 0
  _worktree_is_safe_to_force_reset "$wt_path" "worktree-home/${sname}" && return 0
  local blocker_reason
  blocker_reason="$(_worktree_force_reset_blocker_reason "$wt_path" "worktree-home/${sname}")"
  rm -f "$reset_err"
  if [[ "${HSTACK_WORKTREE_SIDECAR:-1}" != "0" ]]; then
    _claim_split_locked _claim_skip_unsafe_preexisting "$blocker_reason"
  elif ! _claim_split_locked _claim_stamp_unsafe_preexisting "$blocker_reason"; then
    { __r__claim_try_slot=1; return 0; }
  fi
  { __r__claim_quarantine_unsafe_preexisting=0; return 0; }
}

# Leave the unsafe pre-existing worktree where it is, on its branch and head, and release the lock this claim took.
# Like a slot something holds, it does not count toward the failed-slot stop (hstack#3726). $1 is why it is unsafe.
_claim_skip_unsafe_preexisting() {
  local where="pre-existing worktree at '${wt_path}' on branch '${pre_probe_branch:-detached}'"
  echo "NOTE: skipping slot '${sname}': its ${where} is not safe to force-reset: $1. It holds somebody's work, so it is left in place and the claim goes on to the next slot index (hstack#3743)." >&2
  slot_skip_reasons+=("  - ${sname}: ${where} is not safe to force-reset: $1; left in place and the index skipped. Once nothing needs that work, return the worktree to worktree-home/${sname} or remove it ('git -C ${REPO} worktree remove ${wt_path}') to free the index")
  rm -rf "$ld"
  return 0
}

# The HSTACK_WORKTREE_SIDECAR=0 opt-out: quarantine the slot in place, its lock kept with breadcrumbs, the worktree
# untouched. Fails when the quarantine could not be written. $1 is why the worktree is unsafe; it is said on stderr
# and in the claim's skip reasons (the in-place stamp has no blocker_reason field: only an incident sidecar does).
_claim_stamp_unsafe_preexisting() {
  if ! quarantine_slot "poisoned_unlocked_slot" "$wt_path"; then
    echo "ERROR: quarantine of slot '$sname' failed (see prior diagnostics). Aborting claim so operator can investigate — a partially-migrated slot may have left a dangling git worktree registration." >&2
    return 1
  fi
  echo "worktree-claim: quarantined slot '$sname' — pre-existing worktree at '$wt_path' on branch '${pre_probe_branch:-detached}' is not safe to force-reset: $1. Continuing to next slot (hstack#185)." >&2
  slot_skip_reasons+=("  - $sname: auto-quarantined poisoned slot — pre-existing worktree at '$wt_path' on branch '${pre_probe_branch:-detached}' is not safe to force-reset: $1. Inspect, clean, then 'bash ${_wc_entry} release $sname --force' (HSTACK_WORKTREE_SIDECAR=0 opted out of the default sidecar auto-migration; unset it or set to 1 to re-enable).")
  _claim_note_failed_slot "pre-existing worktree not safe to force-reset, so the slot was quarantined: $1"
  return 0
}

# A pre-existing worktree needs the force-reset safety check unless it is on its home branch, clean, published
# and unused
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_probe_needs_safety_check() {
  [[ "$had_preexisting_worktree" -eq 1 && -f "$wt_path/.git" ]] || return 0
  pre_probe_branch="$(git -C "$wt_path" branch --show-current 2>/dev/null || echo "")"
  if [[ "$pre_probe_branch" != "worktree-home/${sname}" ]] \
     || _claim_probe_flags_slot _worktree_has_uncommitted_changes \
     || _claim_probe_flags_slot _worktree_has_unpublished_commits \
     || _claim_probe_flags_slot _has_live_cwd_in_worktree; then
    pre_probe_requires_safety_check=1
  fi
  return 0
}

# Succeeds when PROBE "$wt_path" answers yes (0) or cannot tell (any status but 1): either way the slot needs
# the force-reset safety check. Stated once for the three probes _claim_probe_needs_safety_check runs in turn.
_claim_probe_flags_slot() {
  local probe_status=0
  "$1" "$wt_path" || probe_status=$?
  [[ "$probe_status" -ne 1 ]]
}

# Defined inside cmd_claim before the size-cap split (#1489); hoisted to top level, unchanged.
# Stamp a failure breadcrumb into the preserved lock dir with an
# explicit fail-loud handler on every write. The breadcrumbs are
# the EVIDENCE that the lock is preserved with context — if a write
# errors (lock dir went away mid-op, filesystem full, permissions),
# the caller must see that error BEFORE we print "lock preserved".
# Otherwise the log becomes misleading instead of naming the cause.
stamp_lock_failure() {
  # LEGACY FALLBACK. Prefer ``quarantine_slot`` below, which
  # migrates the wedged state to the incident sidecar so the
  # original slot is freed for the next claim. This helper stays
  # around so that, if migration itself fails (e.g. sidecar mkdir
  # fails), we can at least preserve the forensic breadcrumbs
  # in place.
  local reason="$1"
  local blocked_path="$2"
  local ok=0
  if ! date -u +"%Y-%m-%dT%H:%M:%SZ" > "$ld/failed_at"; then
    echo "ERROR: could not write '$ld/failed_at' — lock dir is unwritable or was removed." >&2
    ok=1
  fi
  if ! printf '%s\n' "$reason" > "$ld/fail_reason"; then
    echo "ERROR: could not write '$ld/fail_reason' — lock dir is unwritable or was removed." >&2
    ok=1
  fi
  if ! printf '%s\n' "$blocked_path" > "$ld/blocked_by_path"; then
    echo "ERROR: could not write '$ld/blocked_by_path' — lock dir is unwritable or was removed." >&2
    ok=1
  fi
  return "$ok"
}

quarantine_slot() {
  # Quarantine the slot so the next claim does not loop on it.
  # Two strategies:
  #
  #   - Sidecar migration (DEFAULT since #638; explicit opt-in via
  #     ``HSTACK_WORKTREE_SIDECAR=1`` or any non-``0`` value):
  #     move the lock dir + on-disk worktree to a persistent
  #     incident namespace (``/tmp/loseit-incidents-<sha>-*`` and
  #     ``$WORKTREE_ROOT/.incidents/*``), freeing the ORIGINAL slot
  #     for the next claim. Forensic breadcrumbs preserved forever
  #     under the incident id; operator recovers with the new
  #     ``worktree-claim.sh incidents {list|show|purge|gc}``
  #     subcommand. Solves the "one crash wedges the pool" class.
  #
  #   - Legacy in-place stamp (opt-OUT via
  #     ``HSTACK_WORKTREE_SIDECAR=0``): preserve the lock in place
  #     with ``fail_reason`` / ``blocked_by_path`` / ``failed_at``
  #     breadcrumbs. The slot stays wedged until an operator runs
  #     ``release <slot> --force``. Use this when you want to
  #     inspect the wedge at the original path before any migration.
  #
  # Sidecar migration is hard-contract: once it begins it has
  # already started moving on-disk state (e.g. ``mv $wt_path →
  # $incident_wt_dir``). A failed migration that silently fell
  # back to the legacy in-place stamp would leave a lock at the
  # original slot path describing a worktree that has actually
  # been moved into the sidecar — operator log would never name
  # the incident. So we do NOT fall back; we surface the
  # migration failure loud and let the caller abort the claim.
  local reason="$1"
  local blocked_path="$2"
  if [[ "${HSTACK_WORKTREE_SIDECAR:-1}" != "0" ]]; then
    local _q_mig_rc=0
    _migrate_slot_to_incident "$ld" "$blocked_path" "$reason" "$blocked_path" || _q_mig_rc=$?
    case "$_q_mig_rc" in
      0)
        echo "worktree-claim: quarantined slot '$sname' via incident sidecar (fail_reason=$reason)." >&2
        return 0
        ;;
      1)
        # Autofix rollback restored pre-migration state. Fall
        # through to ``stamp_lock_failure`` below so the original
        # slot still carries the breadcrumbs for the next claim.
        echo "worktree-claim: incident migration failed for slot '$sname' (fail_reason=$reason) but autofix-rolled-back cleanly; stamping in-place quarantine instead." >&2
        ;;
      2|*)
        # PARTIAL STATE on disk — fail loud per issue #638 Option B.
        echo "ERROR: worktree-claim: PARTIAL STATE quarantining slot '$sname' (fail_reason=$reason) — incident migration failed AND the autofix rollback could not restore the original worktree at '$blocked_path'. Inspect '${INCIDENTS_TMP_DIR}' and '${INCIDENTS_WORKTREE_DIR}' for orphaned slot state before retrying." >&2
        return 1
        ;;
    esac
  fi
  if stamp_lock_failure "$reason" "$blocked_path"; then
    echo "worktree-claim: quarantined slot '$sname' with lock at '$ld' (fail_reason=$reason). Continuing to next slot." >&2
    return 0
  fi
  return 1
}

# Two tiers:
#   * "best-effort" (fetch origin) — network-dependent; a
#     transient failure shouldn't kill the claim of an otherwise
#     usable worktree. Warn + continue with whatever origin/main
#     is locally cached.
#   * "integrity" (checkout -B, checkout -- ., clean -fdx) —
#     operate on local state and MUST succeed, otherwise the
#     worktree is on a wrong branch or has stale files. On
#     failure the slot is quarantined: the lock is preserved
#     with ``fail_reason`` breadcrumbs so subsequent claims see
#     it as quarantined instead of re-attempting the same broken
#     reset.
_run_best_effort_reset() {
  local label="$1"; shift
  _claim_split_touch  # each slow step refreshes the heartbeat (hstack#5683)
  : > "$reset_err"
  if ! "$@" >&2 2>"$reset_err"; then
    echo "::warning::worktree-claim: ${label} failed in ${wt_path} (non-fatal; worktree continues on locally-cached refs). git stderr:" >&2
    cat "$reset_err" >&2 || true
  fi
}

_run_integrity_reset() {
  local label="$1" diag; shift
  _claim_split_touch
  : > "$reset_err"
  if ! "$@" >&2 2>"$reset_err"; then
    echo "ERROR: worktree-claim: ${label} failed in ${wt_path}; refusing to export a claim for a slot whose local state is unknown. git stderr:" >&2
    cat "$reset_err" >&2 || true
    # One bounded line for the claim's failed-slot list (_claim_bring_to_origin_main's integrity_failure).
    diag="$(<"$reset_err")" || diag="(git stderr unreadable)"
    diag="${diag//$'\n'/ | }"
    integrity_failure="${label} failed: ${diag:0:300}"
    rm -f "$reset_err"
    return 1
  fi
}
