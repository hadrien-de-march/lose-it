# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 22 of 25 (drive-pr-session-and-followups). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Pause the poll loop until the extra-usage cap resets, when the session log says when that is
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_pause_until_cap_resets() {
  # No fallback slot left (already on fallback, or no tokens.env
  # configured) OR ``_session_hit_usage_cap`` already swapped
  # this cycle. Pause the poll loop until the cap window resets
  # instead of spinning sessions that fail in <5s.
  local _reset_token _reset_tz _reset_epoch
  _reset_token="$(_extract_resets_at_token "$pr_log" "$_session_log_start_offset" 2>/dev/null || true)"
  _reset_tz="$(_extract_resets_at_tz "$pr_log" "$_session_log_start_offset" 2>/dev/null || true)"
  if [[ -z "$_reset_token" ]]; then
    # hstack#692 follow-up MEDIUM-1: silent no-op when the
    # extra-usage signature fires but the reset-time token
    # cannot be parsed (grep misses, CLI changes wording).
    # Log loudly per the 'no hidden failures' principle so
    # operators see why the daemon kept spinning.
    log "drive_pr: PR #$pr extra-usage cap signature found in session log but '_extract_resets_at_token' returned empty — cannot pause poll loop; daemon will keep spinning sessions until the CLI message changes or quota resets. Inspect $pr_log for the actual log format."
  else
    _reset_epoch="$(_parse_resets_at_to_epoch "$_reset_token" "$_reset_tz" 2>/dev/null || true)"
    if [[ -z "$_reset_epoch" ]]; then
      # MEDIUM-1 continued: token parsed but epoch resolution
      # failed (unknown timezone name, malformed token, no
      # python3). Log instead of silently falling through.
      log "drive_pr: PR #$pr extra-usage cap signature parsed reset-token='$_reset_token' tz='${_reset_tz:-Europe/Paris (default)}' but '_parse_resets_at_to_epoch' returned empty — cannot pause poll loop. Verify python3 + zoneinfo can resolve the timezone name."
    else
      _pause_until_epoch "$_reset_epoch" "$pr" || true
      if [[ "$action" == "CI_FAILED" && "$_retry_rolled_back" -eq 0 && "$_hit_usage_cap" -eq 0 ]]; then
        rollback_ci_retry_count "$pr" "drive_pr" || true
      fi
    fi
  fi
  return 0
}


# Wait for the claude session and account for it: an unaccounted wrapper strands the session, a clean one
# drops its record
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_await_session() {
  if _own_pr_await_child_or_strand "$claude_pid" "$_claude_stranded" "$pr" "$claude_pid_file"; then
    rc=0
  else
    rc=$?
  fi
  if (( rc == OWN_PR_CHILD_UNACCOUNTED )); then
    # The wrapper says it could not account for claude's process group -- see
    # its own diagnostic in the PR log for which of the two cases it was.
    # EVERYTHING that marks this PR as still being written stays: dropping the
    # record and releasing the slot here is exactly the false clean stop this
    # PR exists to remove.
    log_err "drive_pr: PR #${pr} claude session wrapper ${claude_pid} could not account for its process group (exit ${rc}); treating this session as STRANDED -- record, marker and worktree slot are KEPT"
    # Remembered HERE, before any write is attempted. Everything below may
    # fail to persist it; this variable cannot.
    _claude_unaccounted=1
    # Written down, because this status is a fact only THIS shell ever sees.
    # Without it a later stop reads the wrapper's absence as proof that the
    # group ended and retires the only record of it. ONE helper, shared with
    # the cleanup path, so the two observers of this status cannot disagree
    # about what recording it means (agent-review HIGH on hstack#1633
    # round 39).
    _own_pr_persist_unaccounted_verdict "$pr" "$claude_pid" "$claude_pid_file" "$rc"
    _claude_stranded=1
  fi
  if (( _claude_stranded == 0 )); then
    # A drop that fails leaves corrupt persistent state behind: the record
    # is KEPT (the helper keeps it) and this drive's status goes non-zero
    # rather than the session's own status being reported as a clean run
    # (round-14 review MEDIUM on hstack#1633).
    if ! _own_pr_drop_own_child_record "$claude_pid_file" "$claude_pid"; then
      log_err "drive_pr: PR #${pr} child record ${claude_pid_file} could not be dropped cleanly after the session; KEPT for inspection and this drive exits non-zero"
      if (( rc == 0 )); then rc=1; fi
    fi
    claude_pid=""
  fi
  return 0
}


# Run the session with the active token slot's OAuth token, when one is configured
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_use_active_token() {
  # Token rotation: inject CLAUDE_CODE_OAUTH_TOKEN from the active
  # slot in $TOKENS_FILE (when configured) so the daemon can observe
  # and swap to a fallback when the primary's daily cap is hit.
  # Without this, the child uses the keychain OAuth credentials and
  # the daemon has no way to switch billing accounts on cap hits.
  local _active_slot _active_token
  _active_slot="$(_current_active_slot)"
  _active_token="$(_token_for_slot "$_active_slot" || true)"
  if [[ -n "$_active_token" ]]; then
    export CLAUDE_CODE_OAUTH_TOKEN="$_active_token"
  fi
  # The agent wrapper drops the login of a session unless its launcher names it.
  export HSTACK_AGENT_KEEP_VARIABLES="CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY"
  return 0
}


# Claim a child worktree; refuse to run /own-pr in the shared checkout (rolling back a CI_FAILED retry count)
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_claim_child_cwd() {
  # hstack#1330 HIGH-3: call the claim helper DIRECTLY (NOT in a ``$(...)``
  # capture) so worktree-claim.sh records THIS long-lived spawn subshell's
  # pid into ``.hstack-claim-pid``; a ``$(...)`` subshell's pid would be
  # dead before ``claude`` starts and the committed-worktree GC would
  # reclaim the slot mid-session.
  if _claim_child_worktree "$pr" "$_child_claim_result_file"; then
    _child_cwd="$(sed -n '1p' "$_child_claim_result_file")"
    _child_worktree_slot="$(sed -n '2p' "$_child_claim_result_file")"
    _child_worktree_token="$(sed -n '3p' "$_child_claim_result_file")"
  fi
  rm -f "$_child_claim_result_file"
  if ! _assert_child_cwd_not_shared "$_child_cwd"; then
    printf '%s drive_pr: PR #%s NOT spawned — refused to run /own-pr in the shared checkout (hstack#1330); see errors above\n' \
      "$(date -u +%FT%TZ)" "$pr" >>"$LOGFILE"
    # hstack#1330 MEDIUM: a CI_FAILED spawn bumps the per-PR retry counter
    # BEFORE this subshell (so a hung session can't bypass the cap). When
    # the child never launches because no external worktree could be
    # claimed, this attempt did NOT consume a real /own-pr-ci-failed retry
    # — roll the counter back so repeated pool exhaustion cannot silently
    # burn the budget to USERBLOCKED with zero sessions ever run.
    if [[ "$action" == "CI_FAILED" ]]; then
      rollback_ci_retry_count "$pr" "drive_pr worktree-claim failed pre-spawn" || true
    fi
    # ``exit`` fires the EXIT ``cleanup`` trap: releases the writer
    # lease, the PR marker, and any claimed worktree slot.
    exit 1
  fi
  return 0
}


# Start the background lease keep-alive when this drive holds a writer lease
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_start_lease_keepalive() {
  if [[ -n "${HSTACK_PR_WRITER_LEASE_TOKEN:-}" && -f "$LEASE_SCRIPT" ]]; then
    local lease_beat_interval=""
    if ! lease_beat_interval="$(_own_pr_lease_heartbeat_interval)"; then
      lease_beat_interval=60
      log_err "drive_pr: PR #${pr} in-line lease keep-alive falls back to 60s; the override above is ignored, not honoured"
    fi
    ( _drive_pr_lease_keepalive_loop ) &
    lease_heartbeat_pid=$!
  fi
  return 0
}


# Beat the PR writer lease every lease_beat_interval seconds while drive_pr's child runs; on a failed beat,
# record it and TERM the child (lease_owner_pid). Run in its own background subshell, as it always was (#1489).
_drive_pr_lease_keepalive_loop() {
  local lease_sleep_pid=""
  trap '[[ -n "${lease_sleep_pid:-}" ]] && kill "$lease_sleep_pid" >/dev/null 2>&1 || true; exit 0' INT TERM
  while true; do
    sleep "$lease_beat_interval" &
    lease_sleep_pid=$!
    wait "$lease_sleep_pid" || exit 0
    lease_sleep_pid=""
    local heartbeat_output=""
    if ! heartbeat_output="$(python3 "$LEASE_SCRIPT" heartbeat "$pr" \
      --repo-root "$DRIVE_REPO_PATH" \
      --token "$HSTACK_PR_WRITER_LEASE_TOKEN" 2>&1)"; then
      printf '%s drive_pr: PR #%s writer lease heartbeat failed: %s\n' \
        "$(date -u +%FT%TZ)" "$pr" "$heartbeat_output" >>"$LOGFILE"
      touch "$lease_heartbeat_failed_file" >/dev/null 2>&1 || true
      # The SUPERVISOR is signalled, and nothing else. This subshell used
      # to read the record and send the claude session a process-group
      # SIGTERM of its own: a pid it did not own, read from a file, at a
      # moment nothing had checked -- and since round 29 that pid names
      # the resident WRAPPER, whose group is the supervisor's, so the
      # negative form would have signalled this daemon's own subshells.
      # The supervisor's EXIT trap already ends the session properly (it
      # signals its own un-reaped wrapper and waits for it), so asking IT
      # to leave is both sufficient and the only pid this loop may name.
      kill -TERM "$lease_owner_pid" >/dev/null 2>&1 || true
      exit 1
    fi
  done
}

# The EXIT/INT/TERM trap of drive_pr's child subshell: stop the lease keep-alive, end the claude session, release
# the child worktree, drop the child record and the lease, then exit with the subshell's status. It used to be
# defined inside that subshell (as ``cleanup``) on every drive; it runs in the child's scope either way (#1489).
_drive_pr_child_cleanup() {
  local cleanup_rc=$?
  if [[ -n "$lease_heartbeat_pid" ]]; then
    kill "$lease_heartbeat_pid" >/dev/null 2>&1 || true
    wait "$lease_heartbeat_pid" >/dev/null 2>&1 || true
  fi
  # hstack#1330 HIGH-2: TERMINATE the live ``claude`` child and WAIT for
  # it to exit BEFORE releasing its worktree, on EVERY exit path
  # (heartbeat failure, cmd_stop SIGTERM, normal completion). Releasing
  # first — the pre-fix order — returned a still-occupied slot to the
  # pool whenever the child was not killed (SIGTERM did not set the
  # heartbeat-failure file), so a stop/restart could hand a second
  # ``/own-pr`` child the worktree the old session was still running in.
  # A child already known STRANDED is not waited for again; a terminate
  # that reports the group still alive after its SIGKILL backstop makes
  # the child stranded too (round-12 review HIGH on hstack#1633).
  if (( _claude_stranded == 0 )) && ! _terminate_child_claude_for_cleanup "$claude_pid_file" "$claude_pid"; then
    _claude_stranded=1
  fi
  _drive_pr_cleanup_stranded
  _drive_pr_release_child_slot
  # A drop that fails -- unreadable, mismatched or undeletable record --
  # is corrupt persistent state: the record is KEPT for inspection (the
  # helper already keeps it) and the drive's exit status is made non-zero
  # rather than the session's own status being returned as if the run
  # were clean (round-14 review MEDIUM on hstack#1633).
  if ! _own_pr_drop_own_child_record "$claude_pid_file" "$claude_pid"; then
    log_err "drive_pr: PR #${pr} child record ${claude_pid_file} could not be dropped cleanly; KEPT for inspection and this drive exits non-zero"
    if (( cleanup_rc == 0 )); then cleanup_rc=1; fi
  fi
  if [[ -f "$lease_heartbeat_failed_file" ]]; then
    rm -f "$lease_heartbeat_failed_file"
    rm -f "$marker"
    exit "$cleanup_rc"
  fi
  if [[ "$lease_acquired" -eq 1 && -n "${HSTACK_PR_WRITER_LEASE_TOKEN:-}" ]]; then
    release_pr_writer_lease "$pr" "$HSTACK_PR_WRITER_LEASE_TOKEN" "drive_pr cleanup" || true
  fi
  rm -f "$marker"
  exit "$cleanup_rc"
}

# Return the child worktree slot to the pool, once
# Split out of _drive_pr_child_cleanup for the size cap (#1489) and called in place, so it runs in
# _drive_pr_child_cleanup's scope.
_drive_pr_release_child_slot() {
  # hstack#1330: release the per-child worktree on EVERY exit path, now
  # that nothing is running inside it.
  if [[ -n "$_child_worktree_slot" ]]; then
    _release_child_worktree "$_child_worktree_slot" "$_child_worktree_token" || true
    _child_worktree_slot=""
    _child_worktree_token=""
  fi
  return 0
}


# A stranded session keeps its record, marker and slot: hand them to the stranded-child bookkeeping and exit 1
# Split out of _drive_pr_child_cleanup for the size cap (#1489) and called in place, so it runs in
# _drive_pr_child_cleanup's scope.
_drive_pr_cleanup_stranded() {
  if (( _claude_stranded == 1 )); then
    # A child that survived SIGKILL cannot be waited for, and it still
    # holds this PR's checkout. EVERYTHING that marks the PR as actively
    # written stays: the worktree slot, the writer lease (kept beating
    # while the group lives), the marker (with a STRANDED note so the next
    # poll refuses a second writer), and a child record -- written now if
    # none exists (round-14 review HIGH on hstack#1633). Exit non-zero.
    _own_pr_cleanup_stranded_child "$pr" "$marker" "$claude_pid" "$claude_pid_file" \
      "${claude_start_token:-}" "${claude_launch_marker:-}" "${HSTACK_PR_WRITER_LEASE_TOKEN:-}" "$_child_worktree_slot" \
      "$_claude_unaccounted"
    rm -f "$lease_heartbeat_failed_file"
    exit 1
  fi
  return 0
}


_should_drive() {
  local pr="$1"
  _followup_quarantine_allows_drive "$pr" || return 1
  if [[ ! -s "$WATCHFILE" ]]; then return 0; fi
  grep -qx "$pr" "$WATCHFILE"
}

# One quarantine file per follow-up PR. The file body is the parent
# PR number whose merge must land before the follow-up is allowed to
# run. ``_should_drive`` consults it for both explicit-watch and
# all-open mode so a follow-up opened mid-cycle cannot start against
# code that is still only on the parent branch. (hstack#776 cycle-6.)
_followup_parent_quarantine_file() {
  local followup_pr="$1"
  printf '%s/%s\n' "$FOLLOWUP_PARENT_QUARANTINE_DIR" "$followup_pr"
}

_followup_branch_quarantine_file() {
  local followup_branch="$1"
  local branch_slug="${followup_branch//\//--}"
  printf '%s/branch-%s\n' "$FOLLOWUP_PARENT_QUARANTINE_DIR" "$branch_slug"
}

_quarantine_followup_until_parent_merge() {
  local followup_pr="$1" parent_pr="$2"
  if [[ -z "$followup_pr" || -z "$parent_pr" ]]; then
    log_err "_quarantine_followup_until_parent_merge: follow-up PR and parent PR are both required."
    return 1
  fi
  local quarantine_file
  quarantine_file="$(_followup_parent_quarantine_file "$followup_pr")"
  if ! printf '%s\n' "$parent_pr" >"$quarantine_file"; then
    log_err "_quarantine_followup_until_parent_merge: failed to write ${quarantine_file} for follow-up #${followup_pr} (parent PR #${parent_pr})."
    return 1
  fi
  return 0
}

_quarantine_followup_branch_until_parent_merge() {
  local followup_branch="$1" parent_pr="$2"
  if [[ -z "$followup_branch" || -z "$parent_pr" ]]; then
    log_err "_quarantine_followup_branch_until_parent_merge: follow-up branch and parent PR are both required."
    return 1
  fi
  local quarantine_file
  quarantine_file="$(_followup_branch_quarantine_file "$followup_branch")"
  if ! printf '%s\n' "$parent_pr" >"$quarantine_file"; then
    log_err "_quarantine_followup_branch_until_parent_merge: failed to write ${quarantine_file} for follow-up branch ${followup_branch} (parent PR #${parent_pr})."
    return 1
  fi
  return 0
}

_clear_followup_parent_quarantine() {
  local followup_pr="$1"
  if [[ -z "$followup_pr" ]]; then
    log_err "_clear_followup_parent_quarantine: follow-up PR is required."
    return 1
  fi
  local quarantine_file
  quarantine_file="$(_followup_parent_quarantine_file "$followup_pr")"
  [[ -e "$quarantine_file" ]] || return 0
  if ! rm -f "$quarantine_file"; then
    log_err "_clear_followup_parent_quarantine: failed to remove ${quarantine_file} for follow-up #${followup_pr}."
    return 1
  fi
  return 0
}

_clear_followup_branch_quarantine() {
  local followup_branch="$1"
  if [[ -z "$followup_branch" ]]; then
    log_err "_clear_followup_branch_quarantine: follow-up branch is required."
    return 1
  fi
  local quarantine_file
  quarantine_file="$(_followup_branch_quarantine_file "$followup_branch")"
  [[ -e "$quarantine_file" ]] || return 0
  if ! rm -f "$quarantine_file"; then
    log_err "_clear_followup_branch_quarantine: failed to remove ${quarantine_file} for follow-up branch ${followup_branch}."
    return 1
  fi
  return 0
}

_clear_followup_branch_quarantines_for_parent() {
  local parent_pr="$1"
  if [[ -z "$parent_pr" ]]; then
    log_err "_clear_followup_branch_quarantines_for_parent: parent PR is required."
    return 1
  fi
  compgen -G "${FOLLOWUP_PARENT_QUARANTINE_DIR}/branch-*" >/dev/null || return 0

  local quarantine_file branch_parent
  for quarantine_file in "$FOLLOWUP_PARENT_QUARANTINE_DIR"/branch-*; do
    branch_parent="$(head -1 "$quarantine_file" 2>/dev/null | tr -d '[:space:]')"
    if [[ "$branch_parent" != "$parent_pr" ]]; then
      continue
    fi
    if ! rm -f "$quarantine_file"; then
      log_err "_clear_followup_branch_quarantines_for_parent: failed to remove ${quarantine_file} for parent PR #${parent_pr}."
      return 1
    fi
  done
  return 0
}
