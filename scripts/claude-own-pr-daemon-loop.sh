# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 24 of 25 (loop). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Exit when another live daemon owns the pidfile
# Split out of _loop_poll_once for the size cap (#1489) and called in place, so it runs in _loop_poll_once's
# scope.
_loop_require_pidfile_ownership() {
  # ---- The pidfile is re-asserted every poll, for the SAME reason the
  # kill-switch below is re-read every poll. Written only at startup, it was
  # a record that could be lost while the loop kept running: ``cmd_stop``
  # then took its no-pidfile branch, found no stranded child, printed "not
  # running" and returned 0, and ``cmd_restart`` read that as a completed
  # stop and started a SECOND daemon beside this one (agent-review HIGH on
  # hstack#1633 round 38).
  #
  # Fixing the PRODUCER rather than teaching ``cmd_stop`` to guess: a lost
  # pidfile is restored within one poll instead of never.
  # ``_adopt_pidfile`` is idempotent and leaves a DIFFERENT live owner
  # untouched, so on the normal path this rewrites the pid it already wrote.
  _adopt_pidfile || {
    log_err "cmd_loop: PID $$ no longer owns ${PIDFILE}; another LIVE daemon does. Two loops on one repo double every API call and every worktree claim, so THIS loop exits and leaves the owner running. Its EXIT trap releases whatever it holds."
    exit 0
  }
  return 0
}


# Skip this poll while a usage-cap pause is in force, clearing it once the window passes
# Split out of _loop_poll_once for the size cap (#1489) and called in place, so it runs in _loop_poll_once's
# scope.
_loop_honour_cap_pause() {
  # Cap-pause gate: a prior session may have detected "out of
  # extra usage · resets <T>" AND both OAuth slots were already
  # exhausted, writing a unix-epoch timestamp here. Skip polls
  # until the cap window resets — sleep in $INTERVAL chunks so
  # the daemon stays responsive to SIGTERM (a multi-hour blocking
  # sleep would block restart). Operator can clear early with
  # ``rm -f $STATE_DIR/cap_paused_until``.
  if [[ -s "${STATE_DIR}/cap_paused_until" ]]; then
    local paused_until now_epoch
    paused_until="$(head -1 "${STATE_DIR}/cap_paused_until" 2>/dev/null | tr -d '[:space:]')"
    now_epoch="$(date +%s)"
    if [[ -n "$paused_until" && "$paused_until" =~ ^[0-9]+$ && "$paused_until" -gt "$now_epoch" ]]; then
      local secs=$((paused_until - now_epoch))
      log "loop: paused for ${secs}s due to Anthropic usage cap; next check at $(date -r "$paused_until" +%FT%TZ 2>/dev/null || echo "epoch=$paused_until")"
      sleep "$INTERVAL"
      __r__loop_honour_cap_pause=0
      return 0
    fi
    rm -f "${STATE_DIR}/cap_paused_until"
    log "loop: usage cap window cleared; resuming normal poll cadence"
  fi
  return 0
}


# Consider one open PR: classify it and drive it (counting it toward the concurrency cap) or report it blocked
# to the registry
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope (one
# iteration of its loop).
_loop_consider_pr() {
  local action __r__loop_classify_or_skip=''
  _loop_classify_or_skip
  [[ -z "$__r__loop_classify_or_skip" ]] || return "$__r__loop_classify_or_skip"
  case "$action" in
    PASS|FAIL|STALE|CI_FAILED|CI_FAILED_INFRA)
      _loop_report_driving
      if drive_pr "$pr" "$action"; then
        active_count=$((active_count + 1))
        if (( active_count >= MAX_CONCURRENT )); then { __b__loop_consider_pr=1; return 0; }; fi
      fi
      ;;
    USERBLOCKED)
      _loop_report_userblocked
      ;;
    STEP_BACK_REQUIRED)
      # Step-Back: do NOT spawn an LLM session, do NOT increment
      # any retry counter. Just post the rendered USER DECISION
      # REQUIRED body (which already contains the cycle table +
      # A/B/C options) and mark the PR blocked. The next poll
      # cycle will hit USERBLOCKED via the existing comment-prefix
      # match and stay there until the operator responds.
      _handle_step_back_required "$pr" || true
      ;;
    INPROGRESS|SKIP)
      ;;
  esac
  return 0
}

# Skip a PR already being driven, a paused host, an unwatched PR or one that cannot be classified; else
# classify it
# Split out of _loop_consider_pr for the size cap (#1489) and called in place, so it runs in
# _loop_consider_pr's scope.
_loop_classify_or_skip() {
  [[ -f "$ACTIVE_DIR/$pr" ]] && { __r__loop_classify_or_skip=0; return 0; }
  if (( infra_refused_active )); then
    # Skip every PR this cycle. Don't bother running is_actionable
    # (that's a gh round-trip per PR). The next cycle that runs
    # the GC step will clear the markers if the host recovered.
    __r__loop_classify_or_skip=0
    return 0
  fi
  _should_drive "$pr" || { __r__loop_classify_or_skip=0; return 0; }
  if ! action=$(is_actionable "$pr"); then
    log "loop: is_actionable failed for PR #$pr — skipping this poll; child failures must not stop the parent loop."
    __r__loop_classify_or_skip=0
    return 0
  fi
  return 0
}


# Tell the registry the PR awaits a user decision
# Split out of _loop_consider_pr for the size cap (#1489) and called in place, so it runs in
# _loop_consider_pr's scope.
_loop_report_userblocked() {
  if [[ -n "$REGISTRY_DAEMON_ID" ]]; then
    _registry_safe_call pr-blocked \
      --daemon-id="$REGISTRY_DAEMON_ID" \
      --pr="$pr" \
      --reason="awaiting user decision (USERBLOCKED from is_actionable)" \
      --on-user-decision >/dev/null || true
  fi
  return 0
}


# Tell the registry the PR is unblocked and in which phase (driving, or waiting on CI)
# Split out of _loop_consider_pr for the size cap (#1489) and called in place, so it runs in
# _loop_consider_pr's scope.
_loop_report_driving() {
  if [[ -n "$REGISTRY_DAEMON_ID" ]]; then
    _registry_safe_call pr-unblocked \
      --daemon-id="$REGISTRY_DAEMON_ID" \
      --pr="$pr" >/dev/null || true
    # Phase 3d: CI_FAILED_INFRA does NOT spawn an LLM session
    # (just ``gh run rerun --failed``), so the PR isn't really
    # "driving" in the dashboard sense. Use ``waiting_ci`` so
    # the dashboard shows the auto-rerun in flight rather than
    # implying an LLM child is active. Everything else routes
    # to ``driving`` per today's semantics.
    local _phase=driving
    if [[ "$action" == "CI_FAILED_INFRA" ]]; then
      _phase=waiting_ci
    fi
    _registry_safe_call pr-phase \
      --daemon-id="$REGISTRY_DAEMON_ID" \
      --pr="$pr" \
      --phase="$_phase" >/dev/null || true
  fi
  return 0
}


# Pause new drives while the disk or port GC markers say so
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope.
_loop_infra_refusal() {
  if [[ -f "$STATE_DIR/disk_refused" ]]; then
    infra_refused_active=1
    log "loop: disk_refused marker present — pausing new drive_pr spawns until next GC step shows recovery"
  fi
  if [[ -f "$STATE_DIR/ports_refused" ]]; then
    infra_refused_active=1
    log "loop: ports_refused marker present — pausing new drive_pr spawns until next GC step shows recovery"
  fi
  return 0
}


# Run the daemon self-fix step (best effort)
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope.
_loop_meta_fix_step() {
  # Phase 6 meta-fix substep — runs even when the active-count cap is
  # hit. Cadence-guarded inside the CLI so spawning per poll is
  # cheap. The explicit rc-capture and if-fence ensure a non-zero exit
  # (hstack not installed, gh down, detector regression) cannot kill
  # the supervisor.
  #
  # The rc MUST be captured with ``|| _meta_fix_rc=$?`` rather than read
  # from ``$?`` on the next line: under ``set -e`` a bare assignment from
  # a command substitution carries the substitution's status, so a failing
  # step killed cmd_loop BEFORE reaching the fence below — logged only as
  # "unexpected poll-loop exit rc=1", seconds after every start (#1921).
  #
  # PYTHONPATH is resolved the same way the registry and fleet shims do
  # it. Without it ``python3`` has no ``hstack`` on sys.path at all, so
  # this step could only ever fail: the daemon supervises consumer repos
  # from a checkout that is not on the module path.
  if command -v python3 >/dev/null 2>&1; then
    local _meta_fix_err="" _meta_fix_rc=0
    _meta_fix_err=$(_hstack_module_call hstack.daemon_self_fix step --json 2>&1 >/dev/null) \
      || _meta_fix_rc=$?
    if (( _meta_fix_rc == 125 )); then
      log "loop: meta_fix step skipped — could not locate hstack src (set HSTACK_REPO)"
    elif (( _meta_fix_rc != 0 )); then
      log "loop: meta_fix step exited non-zero rc=$_meta_fix_rc (best-effort; ignoring) stderr=${_meta_fix_err:0:240}"
    fi
  fi
  return 0
}


# Clear the markers of finished sessions, keeping unreadable and stranded ones
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope.
_loop_reap_finished_markers() {
  for marker in "$ACTIVE_DIR"/*; do
    [[ -f "$marker" ]] || continue
    # ONE checked read for both the pid and the note (round-16 review HIGH).
    if ! _own_pr_read_marker "$marker"; then
      # UNREADABLE is not EMPTY: never delete what could not be read -- it
      # may protect a live child (round-15 review HIGH on hstack#1633).
      log "PR #$(basename "$marker"): marker $marker could not be read; KEEPING it and NOT launching a second writer"
      continue
    fi
    if [[ -n "$_MARKER_NOTE" ]]; then
      # The supervisor is gone but its child is not: the marker is the
      # guard against a second writer, so it is KEPT and surfaced.
      log "PR #$(basename "$marker"): STRANDED child ($_MARKER_NOTE); marker kept, NOT launching a second writer"
      continue
    fi
    local _marker_state=0
    _own_pr_marker_pid_state "$marker" "$_MARKER_PID" || _marker_state=$?
    if (( _marker_state == 1 )); then
      log "PR #$(basename "$marker") session PID $_MARKER_PID finished"
      rm -f "$marker"
    elif (( _marker_state == 2 )); then
      log "PR #$(basename "$marker"): marker $marker could not be turned into a supervisor state; KEEPING it"
    fi
  done
  return 0
}


# Run the GC step every GC_EVERY_N_CYCLES polls
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope.
_loop_maybe_gc() {
  # Infrastructure GC (Phase 3a/3b/3c). Bump the counter every poll;
  # fire the step every $GC_EVERY_N_CYCLES polls. A cadence of 0
  # disables GC entirely (operator-managed host). Errors stay in the
  # daemon log via log_err — the step itself MUST NOT crash the
  # loop, hence the trailing ``|| true`` on the failure-tolerant
  # branch. Origin: 2026-05-22 ENOSPC incident.
  if [[ "$GC_EVERY_N_CYCLES" =~ ^[0-9]+$ ]] && (( GC_EVERY_N_CYCLES > 0 )); then
    _gc_cycle_count_now="$(_gc_increment_cycle_count 2>/dev/null || echo 0)"
    if (( _gc_cycle_count_now > 0 && _gc_cycle_count_now % GC_EVERY_N_CYCLES == 0 )); then
      _gc_step || log_err "gc: step crashed unexpectedly — continuing poll"
    fi
  fi
  return 0
}


# Beat the startup claim (exit when that fails) and the registry
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope.
_loop_heartbeats() {
  if ! _heartbeat_startup_claim; then
    log_err "loop: startup-claim heartbeat failed — exiting so the claimed worktree cannot run without a valid slot heartbeat"
    exit 1
  fi
  if [[ -n "$REGISTRY_DAEMON_ID" ]]; then
    _registry_safe_call heartbeat \
      --daemon-id="$REGISTRY_DAEMON_ID" >/dev/null || true
  fi
  return 0
}


# Each poll: exit on an unreadable or engaged kill-switch, ending in-flight children first
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope.
_loop_check_killswitch() {
  # ---- Operator kill-switch, re-read every poll (hstack#1620) ----
  # A start-time-only check cuts the NEXT daemon, not the one already
  # running — and a daemon started before the operator flipped the switch is
  # exactly the one still claiming worktrees. The codex executor re-reads its
  # sentinel per cycle in ``codex_own_pr/daemon.py``; without this the two
  # executors would be asymmetric again at runtime, which is the defect this
  # issue is about.
  #
  # ``--check`` rather than ``source``: this loop has WORK TO DO before it
  # may exit. Already-spawned ``drive_pr`` children keep their own claude
  # sessions and worktrees alive, and ``loop_cleanup`` releases the daemon's
  # SLOT but signals no children — so exiting on the spot would leave
  # autonomous spend and worktree mutation running under an operator who was
  # told the switch had stopped them (hstack#1620 review round 1 HIGH). One
  # definition of "is the switch engaged" is still consulted; only the
  # sequencing is the caller's.
  # The helper's contract reserves rc=3 for ENGAGED and rc=0 for open.
  # Anything else is an integrity failure — a missing (127), non-executable
  # (126), or misconfigured (2) helper — and must NOT be reported as an
  # operator kill-switch: doing so would terminate the daemon's work, label
  # it an operator action, and exit 0, hiding a broken install behind a
  # message that says everything went as intended (round 2 MEDIUM).
  local _ks_rc=0
  bash "${SCRIPT_DIR}/_own_pr_killswitch.sh" --check claude || _ks_rc=$?
  if (( _ks_rc != 0 && _ks_rc != 3 )); then
    log_err "kill-switch: ${SCRIPT_DIR}/_own_pr_killswitch.sh --check claude exited ${_ks_rc}, which is neither 0 (open) nor 3 (engaged) — the switch cannot be read, so its state is UNKNOWN. Refusing to continue polling rather than run on an unreadable safety gate."
    _terminate_active_children
    if (( TERMINATED_STRANDED_CHILDREN > 0 )); then
      log_err "kill-switch: ${TERMINATED_STRANDED_CHILDREN} child PID(s) could not be confirmed dead — investigate ps -ef | grep claude"
      # The EXIT trap removes the pidfile on the way out, so without this the
      # next start finds no pidfile AND no stranded record and launches beside
      # the survivor -- a non-zero status nobody is reading is not a guard
      # (review round 6 of hstack#1633).
      _record_stranded_stop "an unreadable kill-switch left ${TERMINATED_STRANDED_CHILDREN} child process(es) unconfirmed"
    fi
    exit 1
  fi
  if (( _ks_rc == 3 )); then
    log "operator kill-switch ENGAGED — terminating in-flight children, then exiting"
    _terminate_active_children
    if (( TERMINATED_STRANDED_CHILDREN > 0 )); then
      # Exit NON-ZERO. ``exit 0`` here says "the stop you asked for happened"
      # while a child is demonstrably still running, spending and mutating a
      # worktree — the exact silent-failure shape this whole gate exists
      # against, and worse than no switch because the operator now believes
      # the spend is cut (hstack#1620 review round 3 HIGH). The status is the
      # only channel launchd and a wrapping script can read.
      log_err "kill-switch: ${TERMINATED_STRANDED_CHILDREN} child PID(s) could not be confirmed dead — the requested stop is INCOMPLETE; investigate ps -ef | grep claude"
      # Same reason as above: the status is read by launchd and a wrapping
      # script, the RECORD is what a later start reads, and the EXIT trap has
      # already taken the pidfile away.
      _record_stranded_stop "the operator kill-switch could not confirm ${TERMINATED_STRANDED_CHILDREN} child process(es) dead"
      exit 1
    fi
    # The EXIT trap is armed above, so this releases the claimed worktree
    # slot too. Exit 0 ONLY on a stop that fully happened: an
    # operator-requested stop is not a daemon failure.
    exit 0
  fi
  return 0
}


# Yield to a canonical peer daemon, failing open when the registry cannot answer
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope.
_loop_enforce_peers() {
  # Phase 2c: single-canonical enforcement. Query the registry for live
  # peers on (executor=claude, repo_prefix, instance=""); yield to a
  # canonical peer (rc=10) or reap zombies (rc=0 with non-empty
  # reaped_pids in the JSON). Fail-open on any other rc — the
  # heartbeat-freshness check (Phase 2b) is the next-line safety net,
  # so a registry glitch cannot keep an operator's restart from coming
  # up.
  if [[ -n "$REGISTRY_DAEMON_ID" ]]; then
    # hstack#1024: background + ``wait`` for the same trap-deferral reason
    # as register-daemon above — this check-peers python3 call also blocks
    # and would otherwise defer a SIGTERM's trap past cmd_stop's SIGKILL.
    # The yield (rc=10) ``exit 0`` stays in the MAIN shell below, so it
    # still triggers the armed EXIT trap → loop_cleanup → slot release.
    local _enforce_out="" _enforce_rc=0
    # hstack#1026: per-PID capture path for the same shared-STATE_DIR race as
    # register-daemon above (a concurrent peer's ``>``/``rm`` could clobber a
    # fixed path). The captured text here is log-only — the yield/proceed
    # decision is driven by ``_enforce_rc`` from ``wait``, not the file
    # contents — so a missing file stays a benign empty log (no fail-closed
    # guard, which would wrongly disable peer enforcement on a log glitch).
    local _enforce_out_file="${STATE_DIR}/.startup-check-peers.$$.out"
    _registry_call check-peers \
      --executor=claude \
      --repo-prefix="${ENV_VAR_PREFIX_LOWER}" \
      --instance="" \
      --enforce \
      --daemon-id="$REGISTRY_DAEMON_ID" \
      --interval-s="$INTERVAL" >"$_enforce_out_file" 2>&1 &
    wait "$!" || _enforce_rc=$?
    _enforce_out="$(cat "$_enforce_out_file" 2>/dev/null || true)"
    rm -f "$_enforce_out_file"
    case "$_enforce_rc" in
      0)
        log "peer-enforcement: ${_enforce_out:-no peers — proceeding}"
        ;;
      10)
        log "peer-enforcement: yielded to canonical peer — exiting cleanly. ${_enforce_out}"
        exit 0
        ;;
      *)
        log_err "peer-enforcement: rc=${_enforce_rc} out=${_enforce_out} — failing open, continuing startup"
        ;;
    esac
  fi
  return 0
}
