# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 21 of 25 (drive-pr-child). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# drive_pr's background child: claim a child worktree, keep the writer lease alive, run the claude /own-pr
# session, account for it, and run the post-session recovery. Run as ``( _drive_pr_child ) &`` from drive_pr,
# whose locals (pr, action, prompt, marker, pr_log, lease_acquired, the lease variables) it reads (#1489).
_drive_pr_child() {
  trap - EXIT
  # The WRITE end belongs to the poll loop alone. This subshell lives as long
  # as its claude session, so a copy kept here would hold every OTHER
  # session's EOF hostage until this one finished -- the cut would arrive one
  # session at a time instead of all at once.
  _own_pr_drop_lifeline_write_end
  local lease_heartbeat_pid=""
  local lease_heartbeat_failed_file="${TMPDIR:-/tmp}/hstack-claude-lease-heartbeat-failed-${BASHPID}"
  # Keyed by PR under $STATE_DIR (see CHILD_CLAUDE_PID_DIR) so that a
  # DIFFERENT process — ``stop``, or the poll loop's kill-switch — can find
  # this claude PID and end it directly. Killing this subshell does NOT kill
  # claude: a SIGKILLed supervisor never runs the EXIT trap that would have
  # signalled it.
  # Keyed by PR *and* a per-DRIVE nonce. A single ``<pr>`` path was shared by
  # every drive of that PR and removed unconditionally, so a drive that
  # followed a SIGKILLed supervisor deleted the surviving orphan's only
  # record -- after which the kill-switch could see only the newest child and
  # still called the stop complete (review of hstack#1633). ``<pr>.<pid>``
  # (round-7) and then ``<pr>.<pid>.<start second>`` (round-8) were each
  # still DERIVABLE by a later drive -- the OS reuses pids and ``lstart`` is
  # one-second precise, so a supervisor pid recycled inside that second for
  # the same PR minted the identical path, and the ``rm -f`` that used to sit
  # below deleted the orphan's record (round-10 review HIGH). The path is now
  # minted by ``_own_pr_new_child_record_path`` from 64 random bits that no
  # other drive can reproduce, the record is CREATED with noclobber so even a
  # theoretical repeat fails loudly instead of stomping, and no ``rm`` of
  # this path happens until a record naming OUR child has been written -- see
  # ``_own_pr_drop_own_child_record``. The variable is set HERE, before the
  # lease-heartbeat subshell below is forked, because that subshell reads
  # the record by this path when the lease is lost.
  local claude_pid_file
  claude_pid_file="$(_own_pr_new_child_record_path "$pr" "$BASHPID")"
  # _claude_stranded: 1 once claude survived SIGTERM and SIGKILL: nothing below may ``wait``
  # on it, drop its record, or release its worktree (see _own_pr_await_child_or_strand and the cleanup branch).
  # _claude_unaccounted: set beside _claude_stranded when the wrapper exited UNACCOUNTED. Held in
  # MEMORY because it must survive the mark write failing -- that is the whole point (round 40).
  # _child_worktree_slot (hstack#1330): slot of the per-child EXTERNAL worktree this session runs in. Set below
  # once the claim succeeds; released in ``cleanup`` so it is freed even when the child is killed
  # (lease-heartbeat failure, cmd_stop SIGTERM, etc.).
  # _child_worktree_token (hstack#1330 round-3): the session token the scrubbed claim minted for this slot,
  # presented to the matching release so it is not refused as "owned by a different session".
  local _claude_stranded=0
  local claude_pid="" _claude_unaccounted=0 _child_worktree_slot="" _child_worktree_token=""
  rm -f "$lease_heartbeat_failed_file"
  trap _drive_pr_child_cleanup EXIT INT TERM
  _drive_pr_keep_lease_alive
  _drive_pr_cd_child_worktree
  local rc=0
  _drive_pr_use_active_token
  # Capture pr_log byte length BEFORE the session writes anything so
  # cap/throttle detectors only inspect THIS session's output. Without
  # this scoping, stale signatures from prior sessions in the
  # cumulative log (`>>` append, never truncated) trigger
  # _swap_to_fallback_slot and rollback_ci_retry_count on every later
  # non-zero exit — defeating the manual `echo primary >
  # $ACTIVE_TOKEN_FILE` reset and burning the CI retry budget.
  local _session_log_start_offset
  _session_log_start_offset="$(_session_log_resume_offset "$pr_log")"
  # hstack#1330 HIGH: launch ``claude`` as a PROCESS-GROUP LEADER so cleanup
  # can signal the WHOLE descendant tree, not just claude's immediate
  # children. ``pkill -TERM -P "$pid`` reaches only direct children; when one
  # of those (a shell claude spawned) exits, its own children (a long-lived
  # ``git``/test-server) are reparented to init and become invisible to both
  # ``pkill -P`` and ``wait`` — so the worktree slot could be released while a
  # live process still occupied the checkout. ``perl setpgrp`` makes the
  # exec'd claude a group leader (its PID == its PGID), so ``kill -SIG
  # -"$claude_pid"`` (negative pid == process group, below) hits claude AND
  # every descendant regardless of reparenting. macOS bash has no ``setsid``;
  # ``perl`` is always present and already a dependency of this fleet.
  # ONE definition of the arguments, used to LAUNCH and to build the record's
  # launch marker below. Written apart from the ``perl`` line so the two can
  # never drift: a marker that named arguments the child was not given would
  # make every later sweep read the live child as a reused PID.
  local claude_args=( --dangerously-skip-permissions -p "$prompt" )
  # RESIDENT, not exec'd (hstack#1633 round 29). The wrapper forks claude
  # into a new process group and STAYS: it holds this loop's lifeline on
  # descriptor 8 and its own un-reaped child, and when the lifeline is cut it
  # ends that child's group. A pid that is your un-reaped child cannot be
  # recycled, so this is the one place in the fleet that may signal a process
  # group at all -- see OWN_PR_CHILD_WRAPPER for the three rounds of
  # measurement that ruled out every post-hoc identity check.
  #
  # ``claude_pid`` therefore names the WRAPPER from here on: the pid of this
  # session's holder, which every record, marker note and stop reasons about,
  # and whose exit means the session is over (the wrapper ends and reaps its
  # claude before exiting). It is never SIGKILLed by this daemon -- killing
  # the holder is the one act that would strand a session with nothing left
  # to end it.
  perl -e "$OWN_PR_CHILD_WRAPPER" claude "${claude_args[@]}" \
    >>"$pr_log" 2>&1 &
  claude_pid=$!
  # PID, start instant, and the arguments this child was LAUNCHED with. A
  # bare PID is not an identity: the OS reuses numbers, so a stale record can
  # name a process this daemon never spawned, and signalling it would kill an
  # unrelated process (or, via the negative-PID form, an unrelated process
  # GROUP) while reporting a clean stop (review of hstack#1633). The start
  # instant alone was not enough either -- it has one-second precision, so a
  # PID recycled inside that second presented the same token (round-8 review
  # HIGH).
  #
  # The third field is the argv above rather than a command line read back
  # off the child, because at THIS instant the child is still mid-exec: it is
  # the ``perl`` launcher, which then execs ``claude``, which is itself a
  # PATH shim that execs the real CLI. Measured on this host, ``ps`` here
  # reports ``perl`` every single time, so a recorded OBSERVATION would never
  # match what a later sweep sees. The arguments survive every one of those
  # execs, which is why the matcher looks for them INSIDE the live command
  # line (see ``_own_pr_identity_matches_record``).
  # CHECKED for the same reason the start token below is, and against the
  # same pipeline hazard round 37 fixed in ``_own_pr_pid_ps_token``: a
  # missing or failing tr/sed yields an EMPTY marker, and a record written
  # with no argv marker is judged LEGACY by the matcher -- which keeps the
  # marker and declines to signal, so a normalization failure here silently
  # becomes a child nothing will ever end. Not flagged by review; it is the
  # round-37 rule at the one other site that shares this shape.
  local claude_launch_marker="" marker_rc=0
  claude_launch_marker="$(printf '%s ' "${claude_args[@]}" \
    | tr -s '[:space:]' ' ' | sed 's/^ //; s/ $//')" || marker_rc=$?
  _drive_pr_note_unmarked_launch
  # CHECKED. ``printf`` succeeds whatever the command substitution returned,
  # so a ``ps`` that could not inspect a live child wrote a TOKENLESS record
  # -- and every later termination sweep refuses to signal a record it cannot
  # match, so the identity guard turned into a reason not to kill the child
  # (review round 6 of hstack#1633). Nothing else can be done about it here,
  # but the operator must not learn about it from a silent survivor.
  local claude_start_token=""
  _drive_pr_finish_session
  exit "$rc"
}

# Name this child as the lease owner the keep-alive signals, then start the keep-alive
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_keep_lease_alive() {
  local lease_owner_pid="$BASHPID"
  _drive_pr_start_lease_keepalive
  return 0
}


# Claim this drive's own worktree and move into it
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_cd_child_worktree() {
  # hstack#1330: the /own-pr child runs ``git checkout <feature-branch>``.
  # Doing that in the shared Dropbox-synced checkout flips it off ``main``
  # and corrupts every other agent's working copy. Claim a dedicated
  # EXTERNAL worktree and run the child there; fail closed (never fall
  # back to the shared checkout) when no external worktree can be claimed.
  local _child_cwd=""
  _drive_pr_enter_child_worktree
  cd "$_child_cwd"
  return 0
}


# Record the session, wait for it, handle a failed session and run the post-session recovery
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_finish_session() {
  _drive_pr_record_session
  _drive_pr_await_session
  _drive_pr_after_failed_session
  _drive_pr_post_session_recovery
  return 0
}


# Say so when the launch arguments could not be normalized into the record's argv marker
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_note_unmarked_launch() {
  if (( marker_rc != 0 )) || [[ -z "$claude_launch_marker" ]]; then
    log_err "child-claude: PR #${pr} could not normalize the claude launch arguments (rc=${marker_rc}); the record is being written WITHOUT an argv marker, so a later sweep will judge it LEGACY and decline to signal it -- inspect this session by hand: ps -o pid=,pgid=,lstart=,command= -p ${claude_pid}"
  fi
  return 0
}


# Record the session (PID, start token, argv marker) so a later stop can identify it, ending it when that
# fails
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_record_session() {
  if ! claude_start_token="$(_own_pr_pid_start_token "$claude_pid")" \
     || [[ -z "$claude_start_token" ]]; then
    log_err "drive_pr: could not read a start token for claude PID ${claude_pid}; a tokenless record cannot be identified by a later stop, so ending this session now rather than leaving it unaccountable"
    # Signals the WRAPPER, this shell's own un-reaped child, which ends the
    # process group of ITS own child. No pid is named that is not ours
    # (round-7 review HIGH kept: both outcomes are reported).
    _own_pr_cleanup_before_record "$claude_pid" \
      "drive_pr: claude session wrapper ${claude_pid} did not exit; NOT waiting on it, because the record written below carries no token and no later stop can identify it"
  fi
  # The verdict cleanup could not write, written now that there IS a record.
  # Held in a variable across those two steps because that is the only place
  # it exists: the wrapper is reaped, so nothing can be asked again.
  if (( _claude_unaccounted == 1 )) && [[ -n "$claude_pid_file" ]]; then
    _own_pr_persist_unaccounted_verdict "$pr" "$claude_pid" "$claude_pid_file" \
      "$OWN_PR_CHILD_UNACCOUNTED"
  fi
  # CREATED, never overwritten: see _own_pr_create_child_record. A path that
  # already holds a record is another drive's child; stomping it is exactly
  # the orphan-hiding this record exists to prevent, so the session is ended
  # instead -- an unrecorded claude is one no later stop can reach.
  if ! _own_pr_create_child_record "$claude_pid_file" "$claude_pid" "$claude_start_token" "$claude_launch_marker"; then
    log_err "drive_pr: PR #${pr} claude PID ${claude_pid} could not be recorded; ending the session rather than leaving it unaccountable to a later stop"
    _own_pr_cleanup_before_record "$claude_pid" \
      "drive_pr: claude session wrapper ${claude_pid} did not exit after its record could not be created"
  fi
  return 0
}


# Claim this drive's own worktree through a result file
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_enter_child_worktree() {
  local _child_claim_result_file="${TMPDIR:-/tmp}/hstack-claude-child-claim-${BASHPID}"
  rm -f "$_child_claim_result_file" "${_child_claim_result_file}.raw"
  _drive_pr_claim_child_cwd
  return 0
}


# The 1-based byte offset where this session's output starts in PR_LOG: one past its current size (1 when the
# log does not exist yet). The session-scoped log checks read from there (#1489).
_session_log_resume_offset() {
  local bytes=0
  if [[ -f "$1" ]]; then
    bytes="$(wc -c < "$1" | tr -d '[:space:]')"
  fi
  [[ "$bytes" =~ ^[0-9]+$ ]] || bytes=0
  printf '%s\n' "$((bytes + 1))"
}

# Run pr-finish-deferred-merge.sh after the session, honouring a do-not-merge hold
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_post_session_recovery() {
  # Post-session recovery: if the just-finished session posted a
  # canonical deferral comment for the current head SHA but failed
  # to call ``gh pr merge`` (rate-limit, salvage, OOM, etc.), the
  # parent stays OPEN with a "deferred to #N" verdict and nobody
  # completes the merge. The recovery script
  # ``pr-finish-deferred-merge.sh`` is idempotent: it merges only
  # when (a) the parent is OPEN, (b) a current-SHA defer comment
  # exists, (c) the cross-linked follow-up exists, (d) the
  # preflight (tests + verdict + lease) is rc=0. No-ops otherwise.
  # This makes the daemon self-healing for the QTP #2292 / #2300
  # / KLLM #352 shape where the LLM session aborts mid-flow.
  local _recovery_script="$DRIVE_REPO_PATH/scripts/pr-finish-deferred-merge.sh"
  if [[ -x "$_recovery_script" ]]; then
    log "drive_pr: PR #$pr running post-session recovery (pr-finish-deferred-merge.sh)"
    local _recovery_output="" _recovery_rc=0
    set +e
    _recovery_output="$(bash "$_recovery_script" "$pr" --repo "$REPO" --lease-repo-root "$DRIVE_REPO_PATH" 2>&1)"
    _recovery_rc=$?
    set -e
    if [[ -n "$_recovery_output" ]]; then
      printf '%s\n' "$_recovery_output" | sed "s/^/drive_pr: PR #$pr recovery: /" >>"$LOGFILE"
    fi
    if _finish_output_is_do_not_merge_held "$_recovery_rc" "$_recovery_output"; then
      log "PR #$pr held by do-not-merge (operator hold); skipping merge, will resume if removed."
    fi
  fi
  return 0
}


# After a failed session, keep rate limits and usage caps from consuming the CI_FAILED retry budget
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_after_failed_session() {
  if (( rc != 0 )); then
    printf '%s drive_pr: PR #%s claude session exited rc=%d (see %s)\n' \
      "$(date -u +%FT%TZ)" "$pr" "$rc" "$pr_log" >>"$LOGFILE"
    # Anthropic-side rate-limit (NOT a per-account usage cap) is an
    # infrastructure failure, not an agent-logic failure. The child
    # never got a chance to apply its fix, so this attempt must not
    # consume the per-PR CI_FAILED retry cap — otherwise three
    # back-to-back rate-limits silently escalate to USER DECISION
    # REQUIRED while the user is paying Anthropic for credits the
    # daemon can't actually use. Rollback the counter so the next
    # poll cycle sees the same retry budget the previous cycle had.
    # (hstack#609 — QTP PR #1973 2026-05-10 incident.)
    # Track whether this session has already rolled back the CI retry
    # counter so the rate-limit branch and the usage-cap branch never
    # double-decrement when a single failed session matches both
    # signatures (Anthropic sometimes prints the cap message and a
    # throttle message back-to-back during a slow cap rollover). A
    # double-decrement would burn the CI_FAILED retry budget two steps
    # per capped session instead of one and silently halve the daemon's
    # recovery window.
    local _retry_rolled_back=0
    if [[ "$action" == "CI_FAILED" ]] && _session_was_rate_limited "$pr_log" "$_session_log_start_offset"; then
      printf '%s drive_pr: PR #%s detected anthropic rate-limit signature in session log; rolling back retry counter so the cap is not consumed by infra-side throttle (hstack#609)\n' \
        "$(date -u +%FT%TZ)" "$pr" >>"$LOGFILE"
      rollback_ci_retry_count "$pr" "drive_pr" || true
      _retry_rolled_back=1
    fi
    # Daily-usage-cap exhaustion on the OAuth token's subscription:
    # auto-swap to the fallback slot so the next cycle uses the
    # other account's budget. Also rollback the CI retry counter
    # (same reason as the rate-limit branch above — the agent
    # never got to apply its fix, so the cap should not be consumed
    # by infra-side throttle) — but only if the rate-limit branch
    # didn't already roll back for this same session.
    local _hit_usage_cap=0
    if _session_hit_usage_cap "$pr_log" "$_session_log_start_offset" && [[ -s "$TOKENS_FILE" ]]; then
      _swap_to_fallback_slot "$pr" || true
      _hit_usage_cap=1
      if [[ "$action" == "CI_FAILED" && "$_retry_rolled_back" -eq 0 ]]; then
        rollback_ci_retry_count "$pr" "drive_pr" || true
      fi
    fi
    _drive_pr_handle_extra_usage_cap
  fi
  return 0
}


# On the extra-usage cap, swap to the fallback token slot, else pause until the cap resets
# Split out of _drive_pr_child for the size cap (#1489) and called in place, so it runs in _drive_pr_child's
# scope.
_drive_pr_handle_extra_usage_cap() {
  # "Out of extra usage · resets <T>" — distinct cap signature.
  # hstack#692 follow-up MEDIUM-3: this branch previously skipped
  # BOTH swap and pause when ``_session_hit_extra_usage_cap`` fired
  # on the primary slot and a tokens.env was configured (the guard
  # ``! -s TOKENS_FILE || fallback`` was false in that case). Because
  # the cap message ``out of extra usage`` and ``you've hit your
  # limit`` fire independently (per ``_session_hit_extra_usage_cap``
  # docstring) a session that only emits the extra-usage signature
  # would silently keep spinning on the exhausted primary slot — the
  # exact burn-quota-for-zero-progress scenario the PR was designed
  # to prevent. The fix: when extra-usage fires on the primary slot
  # AND a fallback slot is available, swap (mirroring the
  # ``_session_hit_usage_cap`` branch); otherwise pause until the
  # cap window resets.
  if _session_hit_extra_usage_cap "$pr_log" "$_session_log_start_offset"; then
    local _current_slot
    _current_slot="$(_current_active_slot 2>/dev/null || echo primary)"
    if [[ -s "$TOKENS_FILE" && "$_current_slot" == "primary" && "$_hit_usage_cap" -eq 0 ]]; then
      # Extra-usage cap on the primary slot with a fallback token
      # configured — swap so the next cycle uses the other account's
      # budget. ``_hit_usage_cap=1`` already swapped via the
      # ``_session_hit_usage_cap`` branch above, so skip the
      # duplicate swap+rollback in that case.
      _swap_to_fallback_slot "$pr" || true
      if [[ "$action" == "CI_FAILED" && "$_retry_rolled_back" -eq 0 ]]; then
        rollback_ci_retry_count "$pr" "drive_pr" || true
        _retry_rolled_back=1
      fi
    else
      _drive_pr_pause_until_cap_resets
    fi
  fi
  return 0
}
