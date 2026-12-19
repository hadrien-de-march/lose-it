# shellcheck shell=bash
# ci-heartbeat.sh, part 10 of 10: section 11 tail and the report.
# Sourced by ci-heartbeat.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

# log (rotate first: keep the file bounded). Write EXACTLY ONE record for this
# tick's FINAL state (round-13 finding 5): the durable HEALTHY line — DEFERRED from
# the pre-serialization appendability probe above so it can never coexist with a
# DEGRADED line at the same $ts — OR the DEGRADED line, never both. The final
# $state already folds in every STATE_FILE-probe/serializer failure (each reclassifies
# to DEGRADED and appends its reason), so a HEALTHY line here means the whole tick, log
# included, is durably healthy. A HEALTHY write that fails HERE (a TOCTOU vs the early
# probe) reclassifies the tick DEGRADED and flips log_append_failed, so the authoritative
# last_state commit below persists DEGRADED (never a false HEALTHY), the recovery notify
# is suppressed, and the exit gate reports the tick unhealthy; the DEGRADED path keeps
# its `|| true` (problems[] already carries the reason and the exit gate covers it).
if [[ -f "$LOG" ]]; then
  # Count lines with a CHECKED rc before deciding to rotate (round-19 MEDIUM). The
  # prior `[[ "$(wc -l < "$LOG")" -gt 5000 ]]` ignored wc's exit status: a write-only
  # (unreadable) $LOG fails the read redirect, wc yields an empty count, and
  # `[[ "" -gt 5000 ]]` evaluates as 0 > 5000 = false — so rotation is SILENTLY
  # skipped while appends keep the log growing UNBOUNDED with no diagnostic. On a wc
  # FAILURE (or a non-integer count) surface a durable LOG-COUNT-FAILED record — to
  # $LOG (append still works on a write-only file) AND to stderr (→ launchd.err.log,
  # the channel that survives when $LOG itself is unreadable) — and proceed WITHOUT
  # rotating (non-fatal, matching the rotation-hygiene contract). Rotate only on a
  # valid integer count > 5000.
  if _log_lines="$(wc -l < "$LOG" 2>&1)" && [[ "$_log_lines" =~ ^[[:space:]]*[0-9]+[[:space:]]*$ ]]; then
    _log_lines="${_log_lines//[[:space:]]/}"
    if [[ "$((10#$_log_lines))" -gt 5000 ]]; then
      # Rotation is bounded-log hygiene, not the durable health signal, so a failure is
      # surfaced LOUD but NON-fatal (a benign ENOSPC/permission fault must not fail an
      # otherwise-healthy tick — and a truly un-loggable $LOG is already caught fatally
      # by the HEALTHY-append gate below). A bare `tail > tmp && mv` swallowed the
      # failure entirely, letting the log grow unbounded with no record (round-18
      # MEDIUM). Check the chain, clean up any partial temp, and record the cause.
      if ! _rotate_err="$( { tail -n 2000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"; } 2>&1 )"; then
        rm -f "$LOG.tmp"
        echo "$ts LOG-ROTATE-FAILED could not rotate $LOG ($(printf '%s' "${_rotate_err:-<no stderr>}" | tr '\n' ' ')) — the heartbeat log is not being bounded this tick" >> "$LOG" || true
        problems+=("heartbeat log rotation FAILED at ${LOG} ($(printf '%s' "${_rotate_err:-<no stderr>}" | tr '\n' ' ')) — the log is growing unbounded; free space or fix its permissions (non-fatal: the tick stays ${state})")
      fi
    fi
  else
    _log_count_err="$ts LOG-COUNT-FAILED could not count lines in $LOG ($(printf '%s' "${_log_lines:-<no output>}" | tr '\n' ' ')) — cannot bound the log this tick; skipping rotation without truncating"
    echo "$_log_count_err" >> "$LOG" || true
    echo "$_log_count_err" >&2
  fi
fi
if [[ "$state" == "HEALTHY" ]]; then
  if ! _log_commit_err="$( { echo "$ts HEALTHY" >> "$LOG"; } 2>&1 )"; then
    problems+=("heartbeat log append FAILED for HEALTHY tick at ${LOG}: ${_log_commit_err:-<no stderr>} — the healthy record could not be committed after serialization; reclassifying DEGRADED so the authoritative last_state/notify below never report a false HEALTHY, and the tick exits non-zero")
    log_append_failed=1
    state="DEGRADED"
  fi
else
  echo "$ts DEGRADED(${#problems[@]}) $(printf '%s | ' "${problems[@]}")" >> "$LOG" || true
fi
for r in ${remediations[@]+"${remediations[@]}"}; do
  # The REMEDIATED line is the AUDIT record that a mutation was actually taken; a
  # bare `>> $LOG` dropped it silently on ENOSPC/permission (round-18 MEDIUM).
  # This runs in the report TAIL — AFTER status.json is already serialized (Option
  # A) and it does NOT reclassify $state, so a `problems+=` here reaches NO durable
  # sink: on a HEALTHY tick status.json is already written, last_state commits
  # HEALTHY, and the tick exits 0, so the dropped-audit problem vanishes (round-19
  # MEDIUM). The durable channel for a failed $LOG append discovered this late is
  # STDERR (→ launchd.err.log), NOT problems+= (too late) and NOT $LOG (the failing
  # target). Emit the drop there. Best-effort audit hygiene: do NOT reclassify the
  # tick DEGRADED for a dropped audit LINE (the mutation itself still happened and
  # its own remediation notify still fires below).
  if ! _rem_log_err="$( { echo "$ts REMEDIATED $r" >> "$LOG"; } 2>&1 )"; then
    echo "$ts REMEDIATION-AUDIT-DROPPED ${r} — could not append to $LOG ($(printf '%s' "${_rem_log_err:-<no stderr>}" | tr '\n' ' '))" >&2
  fi
done

# Authoritative last_state commit (round-14 HIGH 1) — the SINGLE SOURCE OF TRUTH
# for "was this tick healthy", written LAST and ONCE, via an atomic temp+rename.
# Reader contract (Option A, hstack#1433): THIS record + the tick exit code are the
# authoritative health signal; status.json above is an advisory best-effort snapshot.
# It carries the FINAL $state, which is DEGRADED whenever ANY advisory write above
# failed (status.json OR the durable log line — each already reclassified $state), so
# it can NEVER PERSIST a false HEALTHY, and the value it ATTEMPTS to write always
# equals the state the notify below fires on (round-6 finding 6: the next healthy tick
# must be able to detect the recovery transition, so the DESIGN writes the FINAL
# DEGRADED outcome here rather than skipping the write as the QTP donor's
# unconditional `echo "$state"` would). If the atomic commit ITSELF fails, last_state
# retains the PRIOR tick's value (the failure line below) — after a previous HEALTHY
# tick that is stale-HEALTHY, and the non-zero exit is then the definitive signal, per
# the reader contract "trust last_state + the tick exit code". The recovery
# notification is additionally gated on this rename having COMMITTED, so a mid-write
# failure here can never announce a recovery that did not durably land. A rename
# failure is loud and leaves authoritative_committed=0, which trips the exit gate.
# (The tail write is the ONLY writer of $STATE_FILE — the pre-serialization probe
# above only reclassifies $state; it never persists it.)
authoritative_committed=0
if [[ -e "$STATE_FILE" && ! -f "$STATE_FILE" ]]; then
  echo "$ts STATE-WRITE-FAILED $STATE_FILE is not a regular file — cannot install the authoritative last-state record" >> "$LOG" || true
  problems+=("last-state path ${STATE_FILE} exists but is NOT a regular file — the authoritative last-state record cannot be installed this tick")
elif _state_commit_err="$( { printf '%s\n' "$state" > "$STATE_FILE.tmp"; } 2>&1 )" \
     && _state_commit_err="$(mv "$STATE_FILE.tmp" "$STATE_FILE" 2>&1)" \
     && [[ -f "$STATE_FILE" ]]; then
  authoritative_committed=1
else
  rm -f "$STATE_FILE.tmp"
  echo "$ts STATE-WRITE-FAILED could not atomically install $STATE_FILE as $state: ${_state_commit_err:-<no stderr>} — the authoritative last-state record kept its previous value; next tick may read a stale state" >> "$LOG" || true
  problems+=("last-state file ${STATE_FILE} atomic commit FAILED (${_state_commit_err:-<no stderr>}) — the authoritative last-state record could not be updated this tick; next tick may mis-detect a HEALTHY/DEGRADED transition")
fi

# notify on state change + on remediation (not every tick — no alert fatigue).
# The recovery ("pool HEALTHY") notification is gated on authoritative_committed: it
# fires ONLY when the authoritative last_state rename durably landed, so a mid-write
# failure can never emit a FALSE recovery. The DEGRADED notification fires off the
# in-memory transition regardless — surfacing a degradation is always safe and never a
# false healthy. The transition compares $state against $prev_state (read at the top of
# the Report — the state the PREVIOUS tick durably committed to $STATE_FILE).
notify() { # notify <message> — best-effort desktop alert; a failure is logged, never fatal
  local _n_err _n_rc
  # round-15 HIGH 4: pass the message and title as osascript ARGV (data, not code).
  # Interpolating $1 / ${HOST_CI_SLUG} into the -e SOURCE let a hostile agentName
  # (e.g. `x" & (do shell script "...") & "y`) break out of the string literal and
  # execute. As ARGV items they are opaque data the AppleScript never parses as code.
  _n_err="$(osascript \
    -e 'on run argv' \
    -e 'display notification (item 1 of argv) with title (item 2 of argv) sound name "Basso"' \
    -e 'end run' \
    -- "$1" "${HOST_CI_SLUG} CI heartbeat" 2>&1 >/dev/null)"
  _n_rc=$?
  if [[ "$_n_rc" -ne 0 ]]; then
    # An AppleScript quoting error, a headless/no-GUI launchd session, or a
    # missing osascript must not abort the tick — but it must NOT vanish either
    # (the old `>/dev/null 2>&1 || true` swallowed every cause). Surface the rc +
    # stderr to the heartbeat log so a silently-dead notifier stays diagnosable.
    echo "$ts NOTIFY-FAILED osascript rc=${_n_rc} for message '${1:0:120}': $(printf '%s' "${_n_err:-<no stderr>}" | tr '\n' ' ')" >> "$LOG" || true
  fi
}
if [[ "$state" != "$prev_state" ]]; then
  if [[ "$state" == "DEGRADED" ]]; then
    first="${problems[0]}"
    notify "DEGRADED (${#problems[@]}): ${first:0:180}"
  elif [[ "$prev_state" == "DEGRADED" && "$authoritative_committed" -eq 1 ]]; then
    # "recovered" fires ONLY on a VALIDATED DEGRADED -> HEALTHY transition
    # (round-18 MEDIUM). prev_state is UNKNOWN on the first run and on an
    # unreadable/absent last_state, and could be any malformed byte-string from a
    # corrupt file; `state != prev_state` alone treats every one of those as a
    # recovery, so a clean INITIAL healthy tick (UNKNOWN -> HEALTHY) would emit a
    # false "recovered". Require prev_state to be EXACTLY the DEGRADED it recovers
    # from — the authoritative_committed gate still guards the durable commit.
    notify "recovered — pool HEALTHY"
  fi
fi
for r in ${remediations[@]+"${remediations[@]}"}; do
  notify "remediated: ${r:0:180}"
done

# A tick that could not install its status file must exit non-zero so launchd
# records the unhealthy tick (finish_guard has already left a DEGRADED status).
[[ "$status_written" -eq 1 ]] || exit 1
# A HEALTHY tick whose heartbeat-log append failed must NOT exit 0 (round-11
# finding 2): the append is the durable healthy signal, so a silent failure would
# report false success. finish_guard leaves the already-installed status alone.
[[ "${log_append_failed:-0}" -ne 1 ]] || exit 1
# The authoritative last_state is what the NEXT tick reads to detect a transition;
# if its atomic commit failed the record is stale, so exit non-zero (launchd-visible)
# rather than report success over a persistence failure (round-14 HIGH 1).
[[ "$authoritative_committed" -eq 1 ]] || exit 1
exit 0
