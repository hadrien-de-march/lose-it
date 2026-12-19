# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 23 of 25 (followup-quarantine-and-loop). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

_followup_quarantine_allows_drive() {
  local followup_pr="$1"
  local quarantine_file followup_branch=""
  quarantine_file="$(_followup_parent_quarantine_file "$followup_pr")"
  local __r__followup_find_quarantine_file='' __r__followup_parent_state=''
  _followup_find_quarantine_file
  [[ -z "$__r__followup_find_quarantine_file" ]] || return "$__r__followup_find_quarantine_file"

  local parent_pr
  if ! parent_pr="$(head -1 "$quarantine_file" 2>/dev/null | tr -d '[:space:]')"; then
    log_err "_followup_quarantine_allows_drive: could not read ${quarantine_file}; keeping follow-up #${followup_pr} quarantined."
    return 1
  fi
  if [[ -z "$parent_pr" || ! "$parent_pr" =~ ^[0-9]+$ ]]; then
    log_err "_followup_quarantine_allows_drive: ${quarantine_file} contains invalid parent PR '${parent_pr}' for follow-up #${followup_pr}; keeping it quarantined."
    return 1
  fi

  local parent_state="" parent_state_rc=0 parent_state_stderr="" parent_state_stderr_file
  _followup_parent_state
  [[ -z "$__r__followup_parent_state" ]] || return "$__r__followup_parent_state"

  _followup_quarantine_verdict
}

# A merged parent lifts the quarantine (clearing its files); an open, closed or unknown one keeps it
# Split out of _followup_quarantine_allows_drive for the size cap (#1489) and called in place, so it runs in
# _followup_quarantine_allows_drive's scope.
_followup_quarantine_verdict() {
  case "$parent_state" in
    MERGED)
      if ! _clear_followup_parent_quarantine "$followup_pr"; then
        log_err "_followup_quarantine_allows_drive: parent PR #${parent_pr} is merged but follow-up #${followup_pr}'s quarantine file could not be cleared; allowing drive anyway."
      fi
      if ! _clear_followup_branch_quarantines_for_parent "$parent_pr"; then
        log_err "_followup_quarantine_allows_drive: parent PR #${parent_pr} is merged but one or more branch-keyed quarantine files could not be cleared; allowing drive anyway."
      fi
      return 0
      ;;
    OPEN)
      return 1
      ;;
    CLOSED)
      log_err "_followup_quarantine_allows_drive: parent PR #${parent_pr} is CLOSED without merge; keeping follow-up #${followup_pr} quarantined until an operator resolves the mismatch."
      return 1
      ;;
    *)
      log_err "_followup_quarantine_allows_drive: parent PR #${parent_pr} returned unexpected state '${parent_state}' for follow-up #${followup_pr}; keeping it quarantined."
      return 1
      ;;
  esac
}


# Read the parent PR's state (MERGED, OPEN or CLOSED), keeping the follow-up quarantined on a lookup error
# Split out of _followup_quarantine_allows_drive for the size cap (#1489) and called in place, so it runs in
# _followup_quarantine_allows_drive's scope.
_followup_parent_state() {
  parent_state_stderr_file="${TMPDIR:-/tmp}/hstack-followup-parent-state-${followup_pr}-${BASHPID}"
  parent_state="$(gh pr view "$parent_pr" --repo "$REPO" --json state,mergedAt --jq 'if .mergedAt != null then "MERGED" else .state end' 2>"$parent_state_stderr_file")" || parent_state_rc=$?
  parent_state_stderr="$(cat "$parent_state_stderr_file" 2>/dev/null || true)"
  rm -f "$parent_state_stderr_file"
  if (( parent_state_rc != 0 )) || [[ -z "$parent_state" ]]; then
    log_err "_followup_quarantine_allows_drive: failed to resolve parent PR #${parent_pr} state for follow-up #${followup_pr} (repo=${REPO} rc=${parent_state_rc} stderr=$(_clip_for_log "$parent_state_stderr")). Keeping the follow-up quarantined."
    __r__followup_parent_state=1
    return 0
  fi
  return 0
}


# The quarantine file for the follow-up: by PR, else by its head branch; none means the drive may go ahead
# Split out of _followup_quarantine_allows_drive for the size cap (#1489) and called in place, so it runs in
# _followup_quarantine_allows_drive's scope.
_followup_find_quarantine_file() {
  if [[ ! -s "$quarantine_file" ]]; then
    if compgen -G "${FOLLOWUP_PARENT_QUARANTINE_DIR}/branch-*" >/dev/null; then
      local branch_lookup_rc=0 branch_lookup_stderr="" branch_lookup_stderr_file
      branch_lookup_stderr_file="${TMPDIR:-/tmp}/hstack-followup-head-branch-${followup_pr}-${BASHPID}"
      followup_branch="$(gh pr view "$followup_pr" --repo "$REPO" --json headRefName --jq '.headRefName' 2>"$branch_lookup_stderr_file")" || branch_lookup_rc=$?
      branch_lookup_stderr="$(cat "$branch_lookup_stderr_file" 2>/dev/null || true)"
      rm -f "$branch_lookup_stderr_file"
      if (( branch_lookup_rc != 0 )) || [[ -z "$followup_branch" ]]; then
        log_err "_followup_quarantine_allows_drive: failed to resolve follow-up #${followup_pr}'s head branch (repo=${REPO} rc=${branch_lookup_rc} stderr=$(_clip_for_log "$branch_lookup_stderr")). Keeping the follow-up quarantined because a branch-keyed defer guard may exist."
        __r__followup_find_quarantine_file=1
        return 0
      fi
      quarantine_file="$(_followup_branch_quarantine_file "$followup_branch")"
      [[ -s "$quarantine_file" ]] || { __r__followup_find_quarantine_file=0; return 0; }
    else
      __r__followup_find_quarantine_file=0
      return 0
    fi
  fi
  return 0
}


# Add a PR number to the explicit watch set if (and only if) the
# daemon is in explicit-watch mode (WATCHFILE non-empty). Without
# this, follow-up PRs opened by ``_daemon_orchestrate_defer`` would
# never be driven by the next poll cycle in explicit-watch mode —
# ``_should_drive`` would gate them out, and the deferred fix would
# sit unowned until an operator manually ran ``watch add <pr>``.
# Idempotent: a no-op when WATCHFILE is empty (drives every open PR
# already) or when the PR is already listed. (hstack#772 cycle-3 MEDIUM-1.)
_watchfile_add_if_explicit() {
  local pr="$1"
  if [[ -z "$pr" ]]; then
    log_err "_watchfile_add_if_explicit: refusing to register empty PR number — caller bug. WATCHFILE state unchanged."
    return 1
  fi
  if [[ ! -s "$WATCHFILE" ]]; then
    return 0
  fi
  if grep -qx "$pr" "$WATCHFILE" 2>/dev/null; then
    return 0
  fi
  if ! printf '%s\n' "$pr" >>"$WATCHFILE"; then
    log_err "_watchfile_add_if_explicit: failed to append PR #${pr} to ${WATCHFILE}; follow-up will not be driven until operator runs 'watch add ${pr}'."
    return 1
  fi
  sort -u -o "$WATCHFILE" "$WATCHFILE" 2>/dev/null || true
  log "_watchfile_add_if_explicit: registered PR #${pr} in explicit watch set (${WATCHFILE})"
  return 0
}

# Best-effort inverse of ``_watchfile_add_if_explicit`` for operator
# cleanup and future rollback paths. The current defer flow relies on
# the follow-up quarantine gate above for safety, so a stale watchfile
# entry is no longer sufficient to start a follow-up before the parent
# merge lands.
_watchfile_remove_if_explicit() {
  local pr="$1"
  if [[ -z "$pr" ]]; then
    log_err "_watchfile_remove_if_explicit: refusing to act on empty PR number — caller bug. WATCHFILE state unchanged."
    return 1
  fi
  if [[ ! -s "$WATCHFILE" ]]; then
    return 0
  fi
  if ! grep -qx "$pr" "$WATCHFILE" 2>/dev/null; then
    return 0
  fi
  local tmp
  tmp="$(mktemp "${WATCHFILE}.XXXXXX" 2>/dev/null || true)"
  if [[ -z "$tmp" ]]; then
    log_err "_watchfile_remove_if_explicit: mktemp failed next to ${WATCHFILE}; PR #${pr} left registered."
    return 1
  fi
  local __r__watchfile_rewrite_without=''
  _watchfile_rewrite_without
  [[ -z "$__r__watchfile_rewrite_without" ]] || return "$__r__watchfile_rewrite_without"
  log "_watchfile_remove_if_explicit: deregistered PR #${pr} from explicit watch set (${WATCHFILE})"
  return 0
}

# Rewrite the watch file without the PR, keeping it on any failure
# Split out of _watchfile_remove_if_explicit for the size cap (#1489) and called in place, so it runs in
# _watchfile_remove_if_explicit's scope.
_watchfile_rewrite_without() {
  # ``grep -vx`` exits 1 when it filters out EVERY line (the watch
  # set held only this PR) — that is success here, not an error.
  # Capture the rc explicitly so set-e does not abort and rc>1
  # (real grep error) is distinguished from rc=1 (empty result).
  local grep_rc=0
  grep -vx "$pr" "$WATCHFILE" >"$tmp" || grep_rc=$?
  if (( grep_rc > 1 )); then
    rm -f "$tmp"
    log_err "_watchfile_remove_if_explicit: grep failed (rc=${grep_rc}); PR #${pr} left registered in ${WATCHFILE}."
    __r__watchfile_rewrite_without=1
    return 0
  fi
  if ! mv "$tmp" "$WATCHFILE"; then
    rm -f "$tmp"
    log_err "_watchfile_remove_if_explicit: mv into ${WATCHFILE} failed; PR #${pr} left registered."
    __r__watchfile_rewrite_without=1
    return 0
  fi
  return 0
}


# Convert any open draft in the daemon's repo to ready-for-review and
# stamp ``do-not-merge`` via the canonical heal-open-drafts.sh helper.
# Runs from cmd_loop once per poll. Origin: hstack#917 (doc-only
# no-drafts rule was bypassed). Best-effort: a missing helper means
# the consumer hasn't synced yet, and any non-zero rc is logged and
# ignored — the watchdog CI workflow is the cross-cutting tripwire
# that fires if both the hook AND auto-heal regress.
_run_heal_drafts_step_safe() {
  local _heal_scripts_dir _heal_script _heal_rc _heal_out
  _heal_scripts_dir="$(_gc_scripts_dir)"
  _heal_script="${_heal_scripts_dir}/heal-open-drafts.sh"
  [[ -x "$_heal_script" ]] || return 0
  # Capture rc via ``|| _heal_rc=$?``. Earlier patterns that LOOKED
  # right were both broken:
  #   * ``cmd || true`` then ``_heal_rc=$?`` reads the rc of ``true``
  #     (always 0).
  #   * ``if ! cmd; then _heal_rc=$?; fi`` enters the then-branch with
  #     ``$?`` equal to the rc of the ``!`` operator (0 — the negation
  #     succeeded BECAUSE cmd failed), so _heal_rc was 0 even on a real
  #     failure. This was the hstack#919 round-2 MEDIUM that #933's
  #     marker-only deferral never actually fixed.
  # ``cmd || rc=$?`` is the only shape where ``$?`` after ``||`` reads
  # the rc of the LEFT side. Default of 0 keeps the ``-ne 0`` branch
  # correct when the command succeeds.
  _heal_rc=0
  _heal_out=$(bash "$_heal_script" --repo "$REPO" 2>&1 >/dev/null) || _heal_rc=$?
  if (( _heal_rc != 0 )); then
    log "loop: heal-open-drafts exited rc=$_heal_rc (best-effort; ignoring) stderr=$(_clip_for_log "$_heal_out")"
  fi
}

cmd_loop() {
  _loop_entry_killswitch

  # The SAME refusal as cmd_start, because this is a second front door:
  # launchd-managed runs invoke ``_loop`` directly to avoid the fork pattern
  # that orphaned loops on unload/load, and with KeepAlive a stranded stop
  # would otherwise be followed straight away by a new loop running beside
  # the child it could not account for -- the managed fleet keeping exactly
  # the race the guard exists to close (review of hstack#1592).
  _refuse_if_state_dir_unwritable || return $?
  _refuse_if_stranded || return $?
  # Ensure the state-dir scaffolding exists. ``cmd_start`` mkdir's
  # this before ``nohup ... _loop &``, but launchd-managed runs (via
  # ``hstack daemon _service-run``) now invoke ``_loop`` directly to
  # avoid the cmd_start fork pattern that orphaned _loop processes on
  # every ``launchctl unload``/``load`` cycle. Without this mkdir,
  # the first launchd start of the daemon would fail reading
  # ``$ACTIVE_DIR``.
  mkdir -p "$STATE_DIR" "$ACTIVE_DIR"
  # THE LIFELINE, before anything can be driven. Every claude session this loop
  # starts inherits the read end and ends itself when this loop's write end
  # closes -- which is the only mechanism that ends a session, so a loop that
  # could not open one would spawn sessions nothing could stop without
  # signalling a pid by name. Fatal, therefore, and loudly.
  if ! _own_pr_open_lifeline; then
    log_err "daemon: refusing to start the poll loop without a child lifeline; a claude session started now could only be ended by signalling a pid by name, which this daemon does not do"
    exit 1
  fi
  # Per-daemon gh-config isolation (hstack#870). cmd_start sets this
  # before forking, but launchd invokes ``_loop`` directly (bypassing
  # cmd_start) — re-pin here so every entry path gets an isolated,
  # correctly-accounted GH_CONFIG_DIR before the lease sweep / registry /
  # gh calls below. Idempotent.
  _setup_daemon_gh_config
  log "daemon started PID $$ executor=claude repo=$REPO interval=${INTERVAL}s max_concurrent=$MAX_CONCURRENT"
  _loop_sweep_broken_leases
  # hstack#1023: arm the cleanup traps BEFORE claiming the worktree slot.
  # ``_persist_startup_claim_state`` (below) claims the slot and logs the
  # first heartbeat. The registry-register + Phase-2c peer-enforcement
  # block that follows is slow under host load and can itself ``exit 0``
  # (yield to a canonical peer). If a SIGTERM (operator stop / launchd
  # unload / restart) or that yield lands in the window between the claim
  # and the trap install, the daemon dies UNTRAPPED and ``loop_cleanup``
  # never runs — orphaning the claimed worktree slot (never released).
  # Defining ``loop_cleanup`` + arming the EXIT/INT/TERM traps first makes
  # the release fire on every exit path the moment the slot is held;
  # ``_release_startup_claim`` is a no-op until a slot is actually claimed,
  # so arming early is safe. ``REGISTRY_DAEMON_ID`` is initialised here so
  # ``loop_cleanup`` is ``set -u``-safe if it fires before registration.
  REGISTRY_DAEMON_ID=""
  _validate_stranded_identity_unknown_limit
  trap loop_cleanup EXIT
  trap 'log "daemon caught signal — exiting"; exit 0' INT TERM
  # hstack#1330: record this loop's PID so ``status``/``stop`` find a
  # launchd-owned loop (``_service-run`` exec's ``bash $0 _loop`` directly,
  # bypassing cmd_start — the only other writer of ``$PIDFILE``). Adopted
  # AFTER the traps are armed so ``loop_cleanup`` removes it on every exit.
  _adopt_pidfile || {
    log_err "cmd_loop: refusing to start: ${PIDFILE} is owned by a live daemon and this loop (PID $$) is not it. The launchd path reaches here without cmd_start's guard, so this is where a second loop is stopped."
    exit 0
  }
  _persist_startup_claim_state
  _loop_register_daemon
  _loop_enforce_peers
  while true; do
    _loop_poll_once
  done
}

# One poll: re-check ownership and the kill-switch, beat, GC, honour a usage-cap pause, reap finished sessions
# and drive actionable PRs
# Split out of cmd_loop for the size cap (#1489) and called in place, so it runs in cmd_loop's scope (one
# iteration of its loop).
_loop_poll_once() {
  _loop_require_pidfile_ownership
  _loop_gates_and_upkeep
  local __r__loop_honour_cap_pause=''
  _loop_honour_cap_pause
  [[ -z "$__r__loop_honour_cap_pause" ]] || return "$__r__loop_honour_cap_pause"
  _loop_maybe_fleet_step
  _loop_reap_finished_markers
  _loop_meta_fix_step
  # Heal open drafts every poll (see _run_heal_drafts_step_safe for the
  # full rationale). Best-effort: failure is logged and absorbed so a
  # gh outage or auth glitch cannot crash the supervisor.
  _run_heal_drafts_step_safe
  local active_count
  active_count=$(ls "$ACTIVE_DIR" 2>/dev/null | wc -l | tr -d ' ')
  if (( active_count >= MAX_CONCURRENT )); then
    sleep "$INTERVAL"
    return 0
  fi
  # Enumerate every open non-draft PR — paginated via the Search API
  # so repos with >50 open PRs don't silently lose the tail. ``gh
  # search prs`` paginates via ``--limit`` (max 1000) AND returns ALL
  # matches up to that bound; the previous ``gh pr list --limit 50``
  # capped at 50 with no diagnostic. On gh failure we surface the
  # cause and skip the iteration so a transient network/auth glitch
  # cannot turn an empty list into a "nothing to drive" answer.
  # hstack#492 cycle-1 MEDIUM.
  local prs prs_err
  if ! prs=$("$GH" pr list --repo "$REPO" --state open --limit 1000 --json number --jq '.[].number' 2>&1); then
    log "loop: gh pr list failed for $REPO — skipping this poll. cause: $(_clip_last_line_for_log "$prs" 200)"
    sleep "$INTERVAL"
    return 0
  fi
  _loop_drive_open_prs
  sleep "$INTERVAL"
  return 0
}

# Consider every open PR in turn, stopping at the concurrency cap
# Split out of _loop_poll_once for the size cap (#1489) and called in place, so it runs in _loop_poll_once's
# scope.
_loop_drive_open_prs() {
  # Per-poll infra-refuse gate. The GC step writes these markers on
  # rc=2 and clears them on rc=0/1; read here so PRs queued in the
  # for-loop below skip spawning while either latch is set. Active
  # children (already in $ACTIVE_DIR) keep running — this is the
  # SPAWN gate only, not a kill switch.
  local infra_refused_active=0
  _loop_infra_refusal
  for pr in $prs; do
    local __b__loop_consider_pr=''
    _loop_consider_pr
    [[ -z "$__b__loop_consider_pr" ]] || break
  done
  return 0
}


# Run the fleet step every FLEET_EVERY_N_CYCLES polls
# Split out of _loop_poll_once for the size cap (#1489) and called in place, so it runs in _loop_poll_once's
# scope.
_loop_maybe_fleet_step() {
  # Phase 4 fleet-step (cross-PR orchestration) — runs every
  # FLEET_EVERY_N_CYCLES cycles BEFORE the per-PR loop. Best-effort:
  # rc!=0 logs the failure but the poll continues. The python module
  # honors HSTACK_DAEMON_FLEET_DUPLICATE_CLOSE_DISABLED and
  # HSTACK_DAEMON_FLEET_CROSS_ORG_CLOSE_DISABLED for per-op opt-out.
  FLEET_CYCLE_COUNT=$((FLEET_CYCLE_COUNT + 1))
  if (( FLEET_CYCLE_COUNT % FLEET_EVERY_N_CYCLES == 1 )); then
    _maybe_run_fleet_step
  fi
  return 0
}


# The kill-switch gate, the heartbeats and the periodic GC
# Split out of _loop_poll_once for the size cap (#1489) and called in place, so it runs in _loop_poll_once's
# scope.
_loop_gates_and_upkeep() {
  _loop_check_killswitch

  _loop_heartbeats
  _loop_maybe_gc
  return 0
}
