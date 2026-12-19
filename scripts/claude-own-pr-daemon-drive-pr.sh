# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 20 of 25 (drive-pr). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# The PR's current head SHA, or empty (falling through to the LLM) when it cannot be read
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_dispatch_head() {
  # Capture stderr + rc for the head and verdict lookups so an
  # auth/rate-limit/network glitch shows up in the daemon log as
  # something operators can diagnose — not a silent fall-through
  # to the LLM. The substitutions remain set-e-safe (rc captured
  # via ``|| _rc=$?`` instead of failing the assignment).
  # (hstack#772 cycle-3 MEDIUM-3.)
  # rc MUST be captured in the parent shell, not inside a $(...)
  # substitution — Bash runs the substitution in a subshell, so an
  # ``|| _head_rc=$?`` clause inside it only updates the subshell
  # copy and the parent still sees rc=0. Run the lookup as a
  # standalone command and capture rc + stderr separately.
  # (hstack#776 cycle-1 MEDIUM-2.)
  local _head_stderr="" _head_rc=0
  gh pr view "$pr" --repo "$REPO" --json headRefOid --jq '.headRefOid' \
    >/tmp/_head_stdout_$$ 2>/tmp/_head_stderr_$$ || _head_rc=$?
  _head_stderr="$(cat /tmp/_head_stderr_$$ 2>/dev/null || true)"
  rm -f /tmp/_head_stderr_$$
  _current_head="$(cat /tmp/_head_stdout_$$ 2>/dev/null || true)"
  rm -f /tmp/_head_stdout_$$
  if (( _head_rc != 0 )) || [[ -z "$_current_head" ]]; then
    log_err "drive_pr: PR #$pr action=${_dispatch_action} — dispatch head lookup failed (repo=${REPO} rc=${_head_rc} stderr=$(_clip_for_log "$_head_stderr")); skipping daemon defer routing, falling through to LLM."
    _current_head=""
  fi
  return 0
}


# Orchestrate the defer; a held or retry-only outcome ends the drive, any other failure falls through to the
# LLM
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_run_daemon_defer() {
  if _daemon_orchestrate_defer "$pr" "$_defer_mode" "$_current_head"; then
    log "drive_pr: PR #$pr daemon-orchestrated ${_defer_mode} defer succeeded"
    _release_writer_lease_if_held "drive_pr ${_defer_mode} defer complete"
    __r__drive_pr_run_daemon_defer=0
    return 0
  else
    local _defer_rc=$?
    if [[ "$_defer_rc" -eq "$DAEMON_DO_NOT_MERGE_HELD_RC" ]]; then
      log "PR #$pr held by do-not-merge (operator hold); skipping merge, will resume if removed."
      _release_writer_lease_if_held "drive_pr ${_defer_mode} defer held by do-not-merge"
      __r__drive_pr_run_daemon_defer=0
      return 0
    elif [[ "$_defer_rc" -eq "$DAEMON_DEFER_NO_PARENT_FALLBACK_RC" ]]; then
      log_err "drive_pr: PR #$pr daemon-orchestrated ${_defer_mode} defer hit a retry-only failure after opening the follow-up; refusing parent LLM fallback so explicit-watch mode cannot orphan the follow-up."
      _release_writer_lease_if_held "drive_pr ${_defer_mode} defer retry-only failure"
      __r__drive_pr_run_daemon_defer=1
      return 0
    fi
    log_err "drive_pr: PR #$pr daemon-orchestrated ${_defer_mode} defer FAILED; falling through to LLM session"
  fi
  return 0
}


# The head already has a defer comment: run the recovery merge before any parent fallback session
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_existing_defer_recovery() {
  local _existing_finish_script="$DRIVE_REPO_PATH/scripts/pr-finish-deferred-merge.sh"
  if [[ -x "$_existing_finish_script" ]]; then
    local _existing_finish_output="" _existing_finish_rc=0
    set +e
    _existing_finish_output="$(bash "$_existing_finish_script" "$pr" --repo "$REPO" --lease-repo-root "$DRIVE_REPO_PATH" 2>&1)"
    _existing_finish_rc=$?
    set -e
    if [[ -n "$_existing_finish_output" ]]; then
      printf '%s\n' "$_existing_finish_output" | sed "s/^/drive_pr: PR #$pr existing-defer recovery: /" >>"$LOGFILE"
    fi
    if _finish_output_is_do_not_merge_held "$_existing_finish_rc" "$_existing_finish_output"; then
      log "PR #$pr held by do-not-merge (operator hold); skipping merge, will resume if removed."
      _release_writer_lease_if_held "drive_pr existing defer held by do-not-merge"
      __r__drive_pr_existing_defer_recovery=0
      return 0
    fi
    if (( _existing_finish_rc == 0 )); then
      _release_writer_lease_if_held "drive_pr existing defer recovery complete"
      __r__drive_pr_existing_defer_recovery=0
      return 0
    fi
  fi
  return 0
}


# Clear the CI retry state and build the /own-pr prompt
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_own_pr_prompt() {
  # CI has progressed past the pre-review gate (action is
  # PASS/FAIL/STALE/INPROGRESS — anything but CI_FAILED). Clear
  # retry markers for this PR so a future pre-review failure on
  # any branch gets a fresh CI_FAIL_MAX_RETRIES budget. Without
  # this, retry counts leak across distinct failures on later
  # commits to the same branch — after two earlier CI_FAILED
  # retries an unrelated later failure was immediately USERBLOCKED
  # instead of getting the configured retry budget. (hstack#520
  # cycle-2 MEDIUM-3.)
  if ! clear_ci_retry_state "$pr" "drive_pr"; then
    log_err "drive_pr: PR #$pr continuing after retry-state cleanup failure; stale counter/cache state may affect future CI_FAILED classification until the state dir is repaired."
  fi
  # Phase 3d: also clear the INFRA-class retry budget. Reaching
  # this branch means the action is PASS/FAIL/STALE/INPROGRESS —
  # CI is past the pre-review gate, so any earlier infra failures
  # have been superseded and the next CI_FAILED_INFRA should get
  # a fresh $INFRA_RETRY_CAP budget.
  if ! clear_ci_infra_retry_state "$pr" "drive_pr"; then
    log_err "drive_pr: PR #$pr continuing after infra-retry-state cleanup failure; stale infra counter/cache may shorten the next CI_FAILED_INFRA budget until the state dir is repaired."
  fi
  prompt="/own-pr $pr"
  _maybe_auto_label_ultramerge "$pr"
  if _pr_has_ultramerge_label "$pr"; then
    prompt+=" ultramerge"
  fi
  return 0
}


# Count this CI_FAILED retry (refusing when the counter cannot be read or written) and build its prompt
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_ci_failed_prompt() {
  # Phase 3d: a CODE-class CI failure means the prior infra-class
  # state (if any) is no longer load-bearing. Clear it now so the
  # next CI_FAILED_INFRA on this PR gets a fresh $INFRA_RETRY_CAP
  # budget; this matches the spec's "When CODE-class CI failure
  # on the same PR ... ci-infra-retry-count is reset to 0" rule.
  if ! clear_ci_infra_retry_state "$pr" "drive_pr"; then
    log_err "drive_pr: PR #$pr continuing after infra-retry-state cleanup failure on CI_FAILED transition; stale infra counter may shorten the next CI_FAILED_INFRA budget until the state dir is repaired."
  fi
  # Bump the shared per-PR retry counter BEFORE spawning so a hung
  # claude session can't bypass the cap by never returning. The
  # counter lives in one PR-scoped file, so `lookup-failed` vs
  # resolved-branch probes cannot fork the retry budget.
  # (hstack#520 cycle-1 HIGH; hstack#535 follow-up MEDIUM-1.)
  local retry_count_file prior_retries retry_mode retry_count_after
  retry_count_file="$(_ci_retry_count_file "$pr")"
  if ! prior_retries=$(read_ci_retry_count "$pr" "drive_pr"); then
    log_err "drive_pr: PR #$pr refusing to spawn CI_FAILED prompt because retry counter state is unreadable."
    _release_writer_lease_if_held "drive_pr pre-spawn abort"
    __r__drive_pr_ci_failed_prompt=1
    return 0
  fi
  retry_count_after=$((prior_retries + 1))
  if ! printf '%s\n' "$retry_count_after" > "$retry_count_file"; then
    log_err "drive_pr: PR #$pr could not write retry counter $retry_count_file — refusing to spawn CI_FAILED prompt because the retry cap would no longer be enforceable."
    _release_writer_lease_if_held "drive_pr pre-spawn abort"
    __r__drive_pr_ci_failed_prompt=1
    return 0
  fi
  retry_mode="under-cap-retry"
  if (( prior_retries >= CI_FAIL_MAX_RETRIES )); then
    retry_mode="at-cap-final-summary"
  fi
  prompt="/own-pr-ci-failed $pr retry-mode=${retry_mode} retry-count-before-spawn=${prior_retries} retry-count-after-spawn=${retry_count_after} retry-cap=${CI_FAIL_MAX_RETRIES}"
  _maybe_auto_label_ultramerge "$pr"
  if _pr_has_ultramerge_label "$pr"; then
    prompt+=" ultramerge"
  fi
  return 0
}


# Rerun an infra-class failure without an LLM session, unless the PR asked to override the classification
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_route_infra() {
  # Phase 3d: short-circuit CI_FAILED_INFRA. No LLM spawn — we just
  # invoke ``gh run rerun --failed`` on the cached failed run-id and
  # bump the infra-retry counter. Cap-reached posts a USER DECISION
  # REQUIRED comment instead of spawning. ``_drive_pr_ci_failed_infra``
  # owns lease release, registry emission, and the counter bookkeeping.
  if [[ "$action" == "CI_FAILED_INFRA" ]]; then
    local _infra_head_sha=""
    local _infra_cache_file
    _infra_cache_file="$(_ci_classification_cache_file "$pr")"
    if [[ -r "$_infra_cache_file" ]]; then
      _infra_head_sha=$(jq -r '.head_sha // ""' "$_infra_cache_file" 2>/dev/null || echo "")
    fi
    if [[ -z "$_infra_head_sha" ]]; then
      _infra_head_sha=$("$GH" pr view "$pr" --repo "$REPO" --json headRefOid --jq '.headRefOid' 2>/dev/null || echo "")
    fi
    if ci_infra_override_requested "$pr" "$_infra_head_sha"; then
      log "PR #$pr CI_FAILED_INFRA override-infra-classification detected for head ${_infra_head_sha:-unknown}; routing through standard CI_FAILED flow."
      if ! clear_ci_infra_retry_state "$pr" "drive_pr override-infra-classification"; then
        log_err "drive_pr: PR #$pr continuing after infra override cleanup failure; stale infra state may shorten the next CI_FAILED_INFRA budget until the state dir is repaired."
      fi
      action="CI_FAILED"
    else
      _drive_pr_ci_failed_infra "$pr" "$lease_acquired"
      __r__drive_pr_route_infra=$?
      return 0
    fi
  fi
  return 0
}


# Never launch a second writer: a live, stranded or unreadable marker stops the drive, a finished one is
# cleared
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_check_marker() {
  # An unsearchable $ACTIVE_DIR makes ``-f "$marker"`` false for a marker that
  # IS there, and the branch below would then launch a second writer onto a PR
  # that is already being driven (found by the round-34 discovery rule).
  if ! _own_pr_dir_is_inspectable "$ACTIVE_DIR" "PR #${pr}'s marker"; then
    log_err "PR #$pr NOT driven: ${ACTIVE_DIR} could not be inspected, so it cannot be established whether this PR already has a writer"
    __r__drive_pr_check_marker=1
    return 0
  fi
  [[ -f "$marker" ]] || return 0
  # ONE checked read for both the pid and the note (round-16 review HIGH).
  if ! _own_pr_read_marker "$marker"; then
    # UNREADABLE is not EMPTY: the marker may protect a live child. Keep it,
    # refuse to launch, and say so (round-15 review HIGH on hstack#1633).
    log_err "PR #$pr marker $marker could not be read; it may protect a live child -- KEEPING it and NOT launching a second writer"
    __r__drive_pr_check_marker=1
    return 0
  fi
  if [[ -n "$_MARKER_NOTE" ]]; then
    # A STRANDED child still holds this PR's checkout. Launching a second
    # writer onto it is the one thing the kept marker exists to prevent;
    # the marker goes only when a stop ends the group (round-14 review HIGH).
    log_err "PR #$pr has a STRANDED child ($_MARKER_NOTE); NOT launching a second writer -- run stop to end the process group, then the marker $marker clears"
    __r__drive_pr_check_marker=1
    return 0
  fi
  _drive_pr_marker_pid_verdict
  [[ -z "$__r__drive_pr_check_marker" ]] || return 0
  rm -f "$marker"
  return 0
}

# A marker whose session is alive (or cannot be judged) stops the drive
# Split out of _drive_pr_check_marker for the size cap (#1489) and called in place, so it runs in
# _drive_pr_check_marker's scope.
_drive_pr_marker_pid_verdict() {
  local _marker_state=0
  _own_pr_marker_pid_state "$marker" "$_MARKER_PID" || _marker_state=$?
  if (( _marker_state == 0 )); then
    log "PR #$pr already being driven by PID $_MARKER_PID — skip"
    __r__drive_pr_check_marker=1
    return 0
  fi
  if (( _marker_state == 2 )); then
    log_err "PR #$pr marker $marker could not be turned into a supervisor state; KEEPING it and NOT launching a second writer"
    __r__drive_pr_check_marker=1
    return 0
  fi
  return 0
}


# Never launch a writer while a stranded or UNACCOUNTED claude session may still occupy a checkout
# Split out of drive_pr for the size cap (#1489) and called in place, so it runs in drive_pr's scope.
_drive_pr_refuse_unaccounted() {
  # A recorded stranded stop means this daemon knows about a claude session it
  # could not account for. ``cmd_start`` and ``cmd_loop`` already refuse on it;
  # ORDINARY POLLING must too, because that record is what a drive falls back to
  # when it cannot write a PR's STRANDED note, and a guard no running loop reads
  # would not have stopped the second writer it exists to stop.
  if [[ -e "$STRANDED_FILE" || -L "$STRANDED_FILE" ]]; then
    log_err "PR #$pr NOT driven: ${STRANDED_FILE} records a claude session this daemon could not account for, so no new writer is launched; investigate what is still running, then remove that file"
    __r__drive_pr_refuse_unaccounted=1
    return 0
  fi
  # The PER-PR half of the same guard. The writer lease keeps PEER daemons off a
  # PR whose session is UNACCOUNTED, but that keep-alive dies with the daemon
  # that started it -- so after a restart this file on disk is the only thing
  # left between a fresh drive and a checkout that may still be occupied. An
  # answer that could not be read (rc=2) refuses too: it is not proof that the
  # checkout is free.
  local _pr_unaccounted_rc=0
  _own_pr_pr_has_unaccounted_record "$pr" || _pr_unaccounted_rc=$?
  if (( _pr_unaccounted_rc != 1 )); then
    log_err "PR #$pr NOT driven: a session of this PR is marked UNACCOUNTED in ${CHILD_CLAUDE_UNACCOUNTED_DIR:-<unset>} (or that could not be read), so its checkout may still be occupied; end whatever is running, then remove that mark to allow this PR to be driven again"
    __r__drive_pr_refuse_unaccounted=1
    return 0
  fi
  return 0
}
