# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 2 of 25 (gc-and-slots). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Phase 4 fleet-step shim — invoked from cmd_loop every
# FLEET_EVERY_N_CYCLES cycles. Calls into the hstack.fleet python
# module; any failure is logged and does NOT propagate to the loop
# (best-effort substrate, like the registry shim above).
_maybe_run_fleet_step() {
  local out rc
  set +e
  out="$(_hstack_module_call hstack.fleet step --repo "$REPO" 2>&1)"
  rc=$?
  set -e
  if (( rc == 125 )); then
    # No importable hstack.fleet — silently skip. The codex daemon's
    # python-side fleet step is the canonical execution path; the
    # bash daemon's invocation is a fail-safe.
    return 0
  fi
  if (( rc != 0 )); then
    log "fleet step: rc=${rc} (continuing). cause: $(_clip_for_log "$out")"
    return 0
  fi
  # Compact one-line summary — full JSON is in $out if anyone tails
  # the log. Use jq if available; fall back to a bare line otherwise.
  if command -v jq >/dev/null 2>&1; then
    local dup_groups cross_org_closed errors
    dup_groups="$(printf '%s' "$out" | jq -r '.duplicates | length' 2>/dev/null || echo 0)"
    cross_org_closed="$(printf '%s' "$out" | jq -r '[.cross_org_closures[] | select(.action == "closed")] | length' 2>/dev/null || echo 0)"
    errors="$(printf '%s' "$out" | jq -r '.errors | length' 2>/dev/null || echo 0)"
    log "fleet step: duplicate_groups=${dup_groups} cross_org_closures=${cross_org_closed} errors=${errors}"
  else
    log "fleet step: ok (install jq for structured summary)"
  fi
}

# ---------------------------------------------------------------------------
# Infrastructure GC (Phase 3a/3b/3c) — disk/port health probes + incidents/lock GC.
# Fires every $GC_EVERY_N_CYCLES polls. Best-effort: any helper failure logs
# via ``log_err`` and lets the next cycle retry; the daemon stays up.
# ``$STATE_DIR/disk_refused`` and ``$STATE_DIR/ports_refused`` are cross-poll
# spawn gates — set when the matching probe returns rc=2, cleared when a later
# check returns rc=0/1, read at the top of every per-PR drive_pr dispatch (not
# every cycle, so the in-flight PRs of the cycle that flipped a flag still get
# to finish).
# ---------------------------------------------------------------------------

# Allowlist-based discovery: only ``~/ClaudeWorktrees/<repo>/.incidents``
# and ``~/CodexWorktrees/<repo>/.incidents``. The structure under those
# two roots is owned by ``worktree-claim.sh``; we never glob arbitrary
# user dirs. Outputs one path per line.
_gc_discover_pools() {
  local root
  for root in "$HOME/ClaudeWorktrees" "$HOME/CodexWorktrees"; do
    [[ -d "$root" ]] || continue
    find "$root" -mindepth 2 -maxdepth 2 -type d -name '.incidents' 2>/dev/null || true
  done
}

# Atomic increment of $STATE_DIR/gc_cycle_count via tmp + mv. Echoes the
# new value to stdout. Treats a missing/corrupt counter file as 0 so a
# fresh daemon start (or operator-rm of the file) re-anchors at zero
# without crashing.
_gc_increment_cycle_count() {
  local counter_file="$STATE_DIR/gc_cycle_count"
  local current=0 next tmp
  if [[ -f "$counter_file" ]]; then
    current="$(head -1 "$counter_file" 2>/dev/null | tr -cd '[:digit:]')"
    [[ -z "$current" ]] && current=0
    current=$(( 10#$current ))
  fi
  next=$((current + 1))
  tmp="$(mktemp "${counter_file}.XXXXXX")"
  printf '%d\n' "$next" > "$tmp"
  mv "$tmp" "$counter_file"
  printf '%d' "$next"
}

# Resolve the rendered scripts dir. Prefer the daemon's
# ``DRIVE_REPO_PATH`` (the claimed worktree); fall back to
# ``REPO_ROOT`` (the .hstack.yaml resolver) so a daemon running out
# of the canonical hstack repo still finds the helpers.
_gc_scripts_dir() {
  if [[ -x "${DRIVE_REPO_PATH}/scripts/check-disk-health.sh" ]]; then
    printf '%s\n' "${DRIVE_REPO_PATH}/scripts"; return 0
  fi
  if [[ -n "${REPO_ROOT:-}" && -x "${REPO_ROOT}/scripts/check-disk-health.sh" ]]; then
    printf '%s\n' "${REPO_ROOT}/scripts"; return 0
  fi
  # Last-resort: the directory holding this script. Lets the daemon
  # work when invoked directly out of ``templates/scripts/``.
  printf '%s\n' "$SCRIPT_DIR"
}

_gc_step() {
  local scripts_dir
  scripts_dir="$(_gc_scripts_dir)"
  local disk_marker_file="$STATE_DIR/disk_refused"
  local ports_marker_file="$STATE_DIR/ports_refused"
  local tw_reclaim_marker_file="$STATE_DIR/tw_reclaim_last"

  _gc_check_disk

  # ----- 3a.2: IPv4 ephemeral-port headroom -----
  local ports_rc=0 ports_out
  _gc_check_ports

  _gc_reclaim_loopback_timewait

  _gc_colima_usernet_orphans

  _gc_stale_incidents

  # ----- 3c: worktree lock dirs -----
  local lock_rc=0 lock_out
  lock_out="$(bash "${scripts_dir}/gc-stale-worktree-locks.sh" /tmp \
                --min-age-hours "$GC_LOCK_MIN_AGE_HOURS" 2>&1)" || lock_rc=$?
  if (( lock_rc == 0 )); then
    log "gc: locks $(_clip_for_log "$lock_out")"
  else
    log_err "gc: locks rc=$lock_rc out=$(_clip_for_log "$lock_out")"
  fi
}

# Garbage-collect stale incidents in every discovered worktree pool
# Split out of _gc_step for the size cap (#1489) and called in place, so it runs in _gc_step's scope.
_gc_stale_incidents() {
  # ----- 3b: incidents pools -----
  local pool inc_rc inc_out pool_count=0
  while IFS= read -r pool; do
    [[ -n "$pool" ]] || continue
    pool_count=$((pool_count + 1))
    inc_rc=0
    inc_out="$(bash "${scripts_dir}/gc-stale-incidents.sh" "$pool" \
                  --ttl-days "$GC_INCIDENT_TTL_DAYS" \
                  --max-gb "$GC_INCIDENT_MAX_GB" 2>&1)" || inc_rc=$?
    if (( inc_rc == 0 )); then
      log "gc: incidents pool=$pool $(_clip_for_log "$inc_out")"
    else
      log_err "gc: incidents pool=$pool rc=$inc_rc out=$(_clip_for_log "$inc_out")"
    fi
  done < <(_gc_discover_pools)
  if (( pool_count == 0 )); then
    log "gc: no .incidents pools discovered under ~/ClaudeWorktrees or ~/CodexWorktrees"
  fi
  return 0
}


# Sweep orphaned colima user-mode networking processes
# Split out of _gc_step for the size cap (#1489) and called in place, so it runs in _gc_step's scope.
_gc_colima_usernet_orphans() {
  # ----- 3a.4: orphaned Colima usernet reaper -----
  # A ``limactl usernet``/``hostagent`` left running for a Colima instance that
  # no longer exists busy-loops localhost TCP, filling the IPv4 ephemeral range
  # with TIME_WAIT and starving every new outbound connect() (EADDRNOTAVAIL —
  # presents as a total "network is dead" outage while IPv6 stays up). The
  # helper reaps it ONLY under a triple gate (no live Colima + limactl procs +
  # localhost TIME_WAIT over threshold), so it no-ops on non-Colima hosts and
  # can never touch a healthy or mid-startup instance. Best-effort fixer, not a
  # spawn gate — so no refuse latch.
  if [[ -f "${scripts_dir}/gc-colima-usernet-orphan.sh" ]]; then
    local orphan_rc=0 orphan_out
    orphan_out="$(bash "${scripts_dir}/gc-colima-usernet-orphan.sh" \
                    --localhost-tw-threshold "$GC_ORPHAN_TW_THRESHOLD" 2>&1)" || orphan_rc=$?
    if (( orphan_rc == 0 )); then
      log "gc: colima-usernet-orphan $(_clip_for_log "$orphan_out")"
    else
      log_err "gc: colima-usernet-orphan rc=$orphan_rc out=$(_clip_for_log "$orphan_out")"
    fi
  fi
  return 0
}


# Under port pressure, run the loopback TIME_WAIT reclaim helper at most once per cooldown
# Split out of _gc_step for the size cap (#1489) and called in place, so it runs in _gc_step's scope.
_gc_reclaim_loopback_timewait() {
  # ----- 3a.3: loopback TIME_WAIT reclaim -----
  # check-ip-port-headroom gates on thin IPv4 headroom; this helper reclaims
  # only loopback-only TIME_WAIT corpses and no-ops below
  # GC_TW_RECLAIM_THRESHOLD, so external-endpoint exhaustion remains a reboot
  # case. A cooldown avoids repeatedly hammering the socket table while the
  # kernel is already draining.
  if (( ports_rc == 1 || ports_rc == 2 )); then
    if [[ -x "${scripts_dir}/reclaim-loopback-timewait.py" ]]; then
      local reclaim_now reclaim_last=0 reclaim_rc=0 reclaim_out
      reclaim_now="$(date +%s)"
      if [[ -f "$tw_reclaim_marker_file" ]]; then
        reclaim_last="$(head -1 "$tw_reclaim_marker_file" 2>/dev/null | tr -cd '[:digit:]')"
        [[ -z "$reclaim_last" ]] && reclaim_last=0
      fi
      if (( reclaim_now - reclaim_last >= GC_TW_RECLAIM_COOLDOWN_SECONDS )); then
        reclaim_out="$("${scripts_dir}/reclaim-loopback-timewait.py" \
                        "$GC_TW_RECLAIM_MAX_SECONDS" \
                        --floor "$GC_TW_RECLAIM_THRESHOLD" 2>&1)" || reclaim_rc=$?
        if (( reclaim_rc == 0 )); then
          printf '%s\n' "$reclaim_now" > "$tw_reclaim_marker_file"
          log "gc: loopback-timewait-reclaim $(_clip_for_log "$reclaim_out")"
        else
          log_err "gc: loopback-timewait-reclaim rc=$reclaim_rc out=$(_clip_for_log "$reclaim_out")"
        fi
      else
        log "gc: loopback-timewait-reclaim cooldown active"
      fi
    else
      log_err "gc: loopback-timewait-reclaim helper missing: ${scripts_dir}/reclaim-loopback-timewait.py"
    fi
  fi
  return 0
}


# Run check-ip-port-headroom.sh, log its verdict and set or clear the ports_refused marker
# Split out of _gc_step for the size cap (#1489) and called in place, so it runs in _gc_step's scope.
_gc_check_ports() {
  if [[ -f "${scripts_dir}/check-ip-port-headroom.sh" ]]; then
    ports_out="$(bash "${scripts_dir}/check-ip-port-headroom.sh" \
                  "$GC_PORT_REFUSE_PCT" "$GC_PORT_WARN_PCT" 2>&1)" || ports_rc=$?
  else
    ports_rc=3
    ports_out="helper missing: ${scripts_dir}/check-ip-port-headroom.sh"
  fi
  if (( ports_rc == 0 )); then
    log "gc: IPv4 ports healthy: $(_clip_for_log "$ports_out")"
  elif (( ports_rc == 1 )); then
    log "gc: IPv4 ports WARN: $(_clip_for_log "$ports_out")"
  elif (( ports_rc == 2 )); then
    log_err "gc: IPv4 ports REFUSE (>= ${GC_PORT_REFUSE_PCT}%) — pausing new drive_pr spawns: $(_clip_for_log "$ports_out")"
  else
    log_err "gc: check-ip-port-headroom rc=$ports_rc out=$(_clip_for_log "$ports_out")"
  fi
  if (( ports_rc == 2 )); then
    : > "$ports_marker_file"
  elif (( ports_rc == 0 || ports_rc == 1 )); then
    rm -f "$ports_marker_file" 2>/dev/null || true
  fi
  return 0
}


# Run check-disk-health.sh, log its verdict and set or clear the disk_refused marker
# Split out of _gc_step for the size cap (#1489) and called in place, so it runs in _gc_step's scope.
_gc_check_disk() {
  # ----- 3a: disk health -----
  local disk_rc=0 disk_out
  disk_out="$(bash "${scripts_dir}/check-disk-health.sh" \
                "$HOME" "$GC_DISK_REFUSE_PCT" "$GC_DISK_WARN_PCT" 2>&1)" || disk_rc=$?
  if (( disk_rc == 0 )); then
    log "gc: disk healthy: $(_clip_for_log "$disk_out")"
  elif (( disk_rc == 1 )); then
    log "gc: disk WARN: $(_clip_for_log "$disk_out")"
  elif (( disk_rc == 2 )); then
    log_err "gc: disk REFUSE (>= ${GC_DISK_REFUSE_PCT}%) — pausing new drive_pr spawns: $(_clip_for_log "$disk_out")"
  else
    log_err "gc: check-disk-health rc=$disk_rc out=$(_clip_for_log "$disk_out")"
  fi
  if (( disk_rc == 2 )); then
    : > "$disk_marker_file"
  elif (( disk_rc == 0 || disk_rc == 1 )); then
    # Recovery: a healthy or warn reading clears the latch. An error
    # reading (rc=3) leaves the latch as-is — we don't open the spawn
    # gate based on a broken probe.
    rm -f "$disk_marker_file" 2>/dev/null || true
  fi
  return 0
}


# Resolve an interpreter that can RUN the hstack CLI, not merely import the
# stdlib-only daemon helpers. ``python3 -m hstack`` pulls in
# ``hstack.commands.file_issue`` -> Jinja2, and PyYAML for config, so PYTHONPATH
# alone is not enough: a bare ``python3`` that is not the repo's venv dies at
# import with ModuleNotFoundError. That is how worktree GC stopped reclaiming
# slots on a host whose ``python3`` is a bare Homebrew build — every exit logged
# "gc: worktree slot reclamation rc=1" with a traceback and nothing was ever
# reclaimed (#1921).
#
# Argument is the ``src`` directory from ``_registry_resolve_hstack_src``; the
# venv is looked for beside it. Prints the interpreter on stdout, or returns 1
# when neither candidate has the dependencies.
_hstack_cli_python() {
  local hstack_src="${1:-}" venv
  venv="${hstack_src%/src}/.venv/bin/python3"
  if [[ -x "$venv" ]] && "$venv" -c 'import jinja2, yaml' >/dev/null 2>&1; then
    printf '%s\n' "$venv"
    return 0
  fi
  if command -v python3 >/dev/null 2>&1 \
    && python3 -c 'import jinja2, yaml' >/dev/null 2>&1; then
    printf '%s\n' "python3"
    return 0
  fi
  return 1
}

# Reclaim DEAD_CLAIM worktree slots on daemon exit. The periodic
# ``_gc_step`` above only sweeps ``/tmp`` lock files and ``.incidents``
# pools — it never touches the worktree slot directories themselves.
# Each abnormal child exit (CI failure → daemon retry, agent crash,
# SIGKILL, parent reboot) leaks the slot it was using; over weeks the
# pool fills up. Conservative: pass ``--commit`` WITHOUT
# ``--include-stale`` so only slots with a claim token + provably dead
# PID are reclaimed (DEAD_CLAIM). Slots with dirty trees or unpushed
# commits stay put because they have no claim token + recent mtime
# (HEALTHY_RECENT) or are STALE-without-include-stale — operator GC
# territory either way. (hstack#978.)
_gc_worktree_slots_on_exit() {
  local hstack_src
  if ! hstack_src="$(_registry_resolve_hstack_src 2>/dev/null)"; then
    log "gc: worktree slot reclamation skipped — could not locate hstack src"
    return 0
  fi
  local stale_hours="${HSTACK_DAEMON_GC_WORKTREE_STALE_HOURS:-48}"
  local gc_python
  if ! gc_python="$(_hstack_cli_python "$hstack_src")"; then
    log "gc: worktree slot reclamation skipped — no interpreter can import" \
        "hstack's runtime dependencies (Jinja2, PyYAML). Install them, or" \
        "create a venv at $(dirname "$hstack_src")/.venv."
    return 0
  fi
  local gc_out gc_rc=0
  gc_out="$(PYTHONPATH="${hstack_src}${PYTHONPATH:+:$PYTHONPATH}" \
              "$gc_python" -m hstack worktree gc --commit \
                --stale-after-hours "$stale_hours" 2>&1)" || gc_rc=$?
  if (( gc_rc != 0 )); then
    log "gc: worktree slot reclamation rc=${gc_rc} (continuing exit): $(_clip_for_log "$gc_out")"
  else
    log "gc: worktree slot reclamation: $(_clip_for_log "$gc_out")"
  fi
  return 0
}

# ---------------------------------------------------------------------------
# OAuth token rotation: when ``$TOKENS_FILE`` contains
# ``CLAUDE_CODE_OAUTH_TOKEN=`` and ``CLAUDE_CODE_OAUTH_TOKEN_FALLBACK=``
# lines, the daemon spawns ``claude`` children with the currently-active
# slot's token exported as ``CLAUDE_CODE_OAUTH_TOKEN``. The state file
# ``$ACTIVE_TOKEN_FILE`` persists the choice (``primary`` or
# ``fallback``) across daemon restarts and is auto-swapped to
# ``fallback`` when a child session log contains the
# ``You've hit your limit`` signature (daily-usage-cap message from the
# OAuth subscription tier). When the fallback hits the same limit, no
# further auto-swap happens — both slots are exhausted, the daemon
# stops rotating, and the next session will fail loud (the rate-limit
# retry-cap rollback still applies). Manually reset to ``primary`` by
# writing the literal string ``primary`` to ``$ACTIVE_TOKEN_FILE``.
# ---------------------------------------------------------------------------
_token_for_slot() {
  local slot="$1"
  local raw
  [[ -s "$TOKENS_FILE" ]] || return 1
  case "$slot" in
    primary)
      raw="$(sed -n 's/^CLAUDE_CODE_OAUTH_TOKEN=//p' "$TOKENS_FILE" | head -1)"
      ;;
    fallback)
      raw="$(sed -n 's/^CLAUDE_CODE_OAUTH_TOKEN_FALLBACK=//p' "$TOKENS_FILE" | head -1)"
      ;;
    *)
      return 1
      ;;
  esac
  # Strip ONE layer of surrounding matched double or single quotes. The
  # ``.env`` convention is bare ``KEY=value`` but common dotenv tooling
  # (``export $(cat .env)`` idioms, dotenv libraries) writes
  # ``KEY="value"`` or ``KEY='value'`` and an authenticated request with
  # a quoted token fails silently — the CLAUDE_CODE_OAUTH_TOKEN header
  # carries the literal quote characters. Accepting the common quoted
  # form avoids a debugging dead-end where the daemon claims it
  # "rotated to fallback" but every session still rc=1s on 401.
  if [[ "${#raw}" -ge 2 && "${raw:0:1}" == '"' && "${raw: -1}" == '"' ]]; then
    raw="${raw#\"}"
    raw="${raw%\"}"
  elif [[ "${#raw}" -ge 2 && "${raw:0:1}" == "'" && "${raw: -1}" == "'" ]]; then
    raw="${raw#\'}"
    raw="${raw%\'}"
  fi
  printf '%s\n' "$raw"
}

_current_active_slot() {
  if [[ -s "$ACTIVE_TOKEN_FILE" ]]; then
    head -1 "$ACTIVE_TOKEN_FILE" | tr -d '[:space:]'
  else
    echo "primary"
  fi
}
