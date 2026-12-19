# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 25 of 25 (loop-startup-and-cli). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Register this daemon with the fleet registry (the dashboard's view of it)
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope.
_loop_register_daemon() {
  # Register with the SQLite daemon registry so the dashboard (and any
  # other reader) can see this daemon's PR phases / heartbeat / block
  # reasons without parsing daemon.log. Failures are logged, not
  # fatal — the daemon keeps running with degraded visibility.
  #
  # hstack#1024: run this registry call as a BACKGROUND job and ``wait``
  # on it rather than as a foreground ``$(...)`` command substitution.
  # The EXIT/INT/TERM traps are already armed (above), but Bash DEFERS a
  # trapped signal's handler until the current foreground command
  # returns. This python3 registry call is host-load-sensitive and can
  # block for seconds, so a SIGTERM landing here would not run
  # ``loop_cleanup`` until it finished — and ``cmd_stop`` only grants a
  # 1s grace before ``kill -9``, so the deferred trap would never run and
  # the autoclaimed worktree slot would orphan. ``wait`` IS interruptible
  # by a trapped signal, so background + ``wait`` lets the SIGTERM fire
  # ``loop_cleanup`` → ``_release_startup_claim`` immediately (the slot id
  # is read from the env, so the release works even though this call
  # never got to set REGISTRY_DAEMON_ID).
  local _registry_register_out="" _registry_register_rc=0
  # hstack#1026: the capture file MUST be unique per daemon process.
  # ``STATE_DIR`` is shared by every claude daemon for this repo, so a fixed
  # ``.startup-register.out`` lets a concurrently starting/restarting peer's
  # ``>`` redirect truncate (or its ``rm -f`` remove) this daemon's output
  # before it is read — leaving ``REGISTRY_DAEMON_ID`` empty or, worse, set
  # to the PEER's id and mis-directing the Phase-2c peer enforcement below.
  # ``$$`` is distinct among concurrently-live peers (matching the per-PID
  # ``/tmp/..._$$`` capture convention used throughout this script), so each
  # daemon reads back its own DAEMON_ID.
  local _registry_register_out_file="${STATE_DIR}/.startup-register.$$.out"
  _registry_safe_call register-daemon \
    --executor=claude \
    --repo-prefix="${ENV_VAR_PREFIX_LOWER}" \
    --repo-root="${DRIVE_REPO_PATH}" \
    --pid="$$" \
    --watch-mode=all_open \
    --interval-s="${INTERVAL}" >"$_registry_register_out_file" &
  wait "$!" || _registry_register_rc=$?
  # hstack#1026: do NOT silently treat a missing capture file as empty
  # output. The shell creates the file via ``>`` before the command runs, so
  # after a successful ``wait`` the only way it is unreadable is a genuine
  # anomaly (disk/cleanup race). Registering with an empty DAEMON_ID would
  # silently disable peer enforcement + daemon-stopped reporting, so surface
  # it as a registration failure instead.
  if (( _registry_register_rc == 0 )) && [[ ! -r "$_registry_register_out_file" ]]; then
    _registry_register_rc=1
    log_err "registry: register-daemon capture ${_registry_register_out_file} missing after rc=0 — treating as registration failure"
  fi
  _registry_register_out="$(cat "$_registry_register_out_file" 2>/dev/null || true)"
  rm -f "$_registry_register_out_file"
  if (( _registry_register_rc == 0 )); then
    REGISTRY_DAEMON_ID="${_registry_register_out#DAEMON_ID=}"
    log "registry: registered daemon_id=${REGISTRY_DAEMON_ID}"
  else
    REGISTRY_DAEMON_ID=""
    log "registry: register-daemon failed — dashboard will not see this daemon's PR state until restart"
  fi
  return 0
}


# Sweep writer leases whose holder PID is gone
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope.
_loop_sweep_broken_leases() {
  # Clear leases written by the legacy ``acquire_lease`` shape that
  # recorded the short-lived python3 subprocess PID instead of the
  # long-lived daemon's. Without this sweep, every restart inherits
  # broken-PID leases that look dead-owner on the first poll and
  # silently authorise takeovers that race the original caller.
  if [[ -f "$LEASE_SCRIPT" ]] && command -v python3 >/dev/null 2>&1; then
    local _lease_sweep_output=""
    if _lease_sweep_output="$(python3 "$LEASE_SCRIPT" sweep-broken-pid-leases 2>&1)"; then
      log "lease-sweep: $_lease_sweep_output"
    else
      log_err "lease-sweep failed: $(_clip_last_line_for_log "$_lease_sweep_output" 240)"
    fi
  fi
  return 0
}


# Refuse to start on an unreadable kill-switch; when it is engaged, end recorded children and exit through it
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope.
_loop_entry_killswitch() {
  # ---- Operator kill-switch (hstack#1620) ----
  # ``cmd_start`` is NOT the only way in: ``hstack daemon _service-run``
  # exec's ``bash $0 _loop`` directly under launchd, deliberately bypassing
  # cmd_start's fork. A check only in cmd_start would leave the launchd path
  # ungated, which is the shape of the original defect (a switch that covers
  # some entry points reads as covering all of them). Nothing has been claimed
  # at this point, so the refusal costs no cleanup.
  # ASK, do not be exited. The sourced form refuses on the spot, which is right
  # for cmd_start (nothing has been claimed yet) but WRONG here: under launchd
  # KeepAlive, _loop is re-entered after a previous loop exited, and that loop's
  # recorded claude children can still be running. "Nothing claimed by THIS
  # loop" is not "nothing running", so every restart reported a clean disabled
  # state over live spend (review of hstack#1633).
  #
  # A previous loop's children are ORPHANS by definition — their supervisor is
  # gone — so the orphan sweep is the one that can reach them.
  # ONLY rc=3 means engaged. A helper that is missing (127), not executable
  # (126) or misconfigured (2) must NOT be read as an operator stop: doing so
  # would terminate this daemon's children, label it an operator action and
  # exit 0, hiding a broken install behind a message saying everything went as
  # intended. The poll loop draws this distinction; this gate has to draw it
  # too (round-2 reasoning, applied to the gate round 5 added).
  _loop_ks_rc=0
  bash "${SCRIPT_DIR}/_own_pr_killswitch.sh" --check claude || _loop_ks_rc=$?
  if (( _loop_ks_rc != 0 && _loop_ks_rc != 3 )); then
    log_err "kill-switch: ${SCRIPT_DIR}/_own_pr_killswitch.sh --check claude exited ${_loop_ks_rc}, which is neither 0 (open) nor 3 (engaged); refusing to start the loop"
    exit 1
  fi
  if (( _loop_ks_rc == 3 )); then
    # The FULL sweep for the same reason the poll path uses it: a previous
    # loop's children are usually orphans, but "usually" is not a guarantee,
    # and the orphan sweep skips any record whose supervisor marker survives.
    _terminate_active_children
    if (( TERMINATED_STRANDED_CHILDREN > 0 )); then
      # Exit NON-ZERO, and leave the record. Sourcing the switch here exits 0,
      # so an unaccounted child produced a warning and a CLEAN stop report to
      # launchd -- which, with KeepAlive, then starts a fresh loop beside the
      # very child this gate could not kill (review round 6 of hstack#1633).
      log_err "kill-switch: ${TERMINATED_STRANDED_CHILDREN} child PID(s) could not be confirmed dead — the requested stop is INCOMPLETE; investigate ps -ef | grep claude"
      _record_stranded_stop "the kill-switch entry gate could not confirm ${TERMINATED_STRANDED_CHILDREN} child process(es) dead"
      exit 1
    fi
    # shellcheck source=_own_pr_killswitch.sh
    source "${SCRIPT_DIR}/_own_pr_killswitch.sh" claude
  fi
  return 0
}


# Defined inside cmd_loop before the size-cap split (#1489); hoisted to top level, unchanged.
loop_cleanup() {
  local loop_rc=$?
  # hstack#1330: drop the pid file this loop adopted so a clean exit does
  # not leave ``status`` reporting a dead PID as "running" until the next
  # self-heal. Only remove it while it still names THIS process, so a
  # newer instance's pid file survives.
  if [[ -f "$PIDFILE" && "$(cat "$PIDFILE" 2>/dev/null || echo "")" == "$$" ]]; then
    rm -f "$PIDFILE"
  fi
  local release_rc=0
  _release_startup_claim || release_rc=$?
  _clear_startup_claim_state
  # Reclaim DEAD_CLAIM worktree slots leaked by abnormal child exits
  # (hstack#978). Runs AFTER the daemon's own startup-claim is
  # released so the just-released slot is no longer HEALTHY and
  # peers' DEAD_CLAIM slots can also be reclaimed in the same pass.
  # Best-effort; never blocks daemon exit on its own failure.
  _gc_worktree_slots_on_exit || true
  if [[ -n "$REGISTRY_DAEMON_ID" ]]; then
    local stop_reason="exit_clean"
    if (( loop_rc != 0 )); then
      stop_reason="exit_error_rc${loop_rc}"
    fi
    _registry_safe_call daemon-stopped \
      --daemon-id="$REGISTRY_DAEMON_ID" \
      --reason="$stop_reason" >/dev/null || true
  fi
  if (( release_rc != 0 )); then
    log "daemon stopped: startup-claim release failed rc=$release_rc"
    return "$release_rc"
  fi
  if (( loop_rc == 0 )); then
    log "daemon stopped cleanly"
  else
    log "daemon stopped: unexpected poll-loop exit rc=$loop_rc"
  fi
  return "$loop_rc"
}

case "${1:-status}" in
  start)   shift; cmd_start "$@" ;;
  stop)    cmd_stop ;;
  restart) cmd_restart ;;
  status)  cmd_status ;;
  watch)   shift; cmd_watch "$@" ;;
  _loop)   cmd_loop ;;
  *)
    printf 'usage: %s {start [--ultramerge]|stop|restart|status|watch}\n' "$0" >&2
    printf '       executor: claude (NOT codex — see hstack#484)\n' >&2
    exit 1
    ;;
esac
