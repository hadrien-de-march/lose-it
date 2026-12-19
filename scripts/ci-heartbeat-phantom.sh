# shellcheck shell=bash
# ci-heartbeat.sh, part 9 of 10: section 11: the phantom-busy reconciler around its in-place part.
# Sourced by ci-heartbeat.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

PHANTOM_THRESHOLD=3
# Time-anchor for each per-runner phantom streak (round-8 finding 2). Like the
# §10 thrash count, a persisted per-runner count only proves a CONSECUTIVE
# streak when its last observation is recent: a count of 2 that survives a
# reboot/daemon-outage would let the first later candidate tick reach
# PHANTOM_THRESHOLD and kickstart on a non-consecutive streak. Each counter
# carries a sidecar observation timestamp under PHANTOM_TS_DIR (a dotfile subdir
# so `_phantom_reset_all`'s `$PHANTOM_DIR/*` glob — which skips dotfiles — never
# tries to rm it, AND so a sidecar can never collide with a runner counter file:
# a runner literally named `<x>.ts` would collide with a flat `<counter>.ts`
# sidecar). The stale window mirrors THRASH_STALE_SECS: 180s = 3x the 60s tick.
PHANTOM_TS_DIR="$PHANTOM_DIR/.ts"
PHANTOM_STALE_SECS=180
# An INDETERMINATE tick — the runners API could not be listed, or its JSON could
# not be parsed — produced NO verified per-runner observation for the WHOLE
# roster, so it breaks the >=PHANTOM_THRESHOLD CONSECUTIVE-observation invariant
# for every runner. Clearing every accrued streak is what keeps a
# candidate,unverifiable,candidate,candidate sequence from reaching the kick
# threshold. A clear that FAILS is loud (a surviving counter seeds a premature
# kick next episode).
_phantom_reset_all() { # _phantom_reset_all <reason>
  local _f _rst_err
  # A bare `[[ -d "$PHANTOM_DIR" ]] || return 0` followed by `for _f in
  # "$PHANTOM_DIR"/*` FAILS OPEN: an UNREADABLE (but existing) dir passes `[[ -d ]]`
  # yet its glob cannot list entries, so the loop iterates ZERO files and the reset
  # returns success WITHOUT deleting or reporting the surviving streaks — a count of
  # 2 could then survive a no-token/API-error tick and cross PHANTOM_THRESHOLD.
  # Classify the dir first: only "absent" (nothing to reset) is safe silence; a
  # "blocked" (unreadable/unsearchable/not-a-dir) dir fails CLOSED with a loud
  # problem so a surviving streak can never silently reach the kick gate.
  case "$(_dir_state "$PHANTOM_DIR")" in
    absent) return 0 ;;
    enumerable) ;;
    *)
      problems+=("phantom-busy reconciler: streak-counter dir ${PHANTOM_DIR} is NOT enumerable (unreadable/unsearchable or not a directory) after an indeterminate tick (${1}) — cannot list or reset accrued streaks, so a surviving counter could chain into the >=${PHANTOM_THRESHOLD}-tick kickstart gate; fix ${PHANTOM_DIR} permissions")
      return 1
      ;;
  esac
  for _f in "$PHANTOM_DIR"/*; do
    [[ -e "$_f" ]] || continue
    if ! _rst_err="$(rm -f "$_f" 2>&1)"; then
      problems+=("phantom-busy reconciler: cannot reset streak counter ${_f} after an indeterminate tick (${1}): $(printf '%s' "${_rst_err:-<no stderr>}" | tr '\n' ' ') — a surviving streak could trigger a PREMATURE kickstart next episode")
    fi
  done
}
if [[ "${hb_dir_writable:-1}" -ne 1 ]]; then
  # round-14 HIGH 2/3: §0 found $HB_DIR unwritable — PHANTOM_DIR lives under it, so
  # per-runner streaks can be neither advanced nor cleared this tick, and a failed
  # neutralizing rm would leave a reusable count that reaches the kick threshold
  # once permissions recover WITHIN the window (on a non-consecutive streak). Fail
  # CLOSED: kick nothing, mutate no counter. Do NOT call _phantom_reset_all — its rm
  # would itself fail on the unwritable dir. §0 already surfaced the fault loudly.
  problems+=("phantom-busy reconciler: heartbeat state dir ${HB_DIR} is UNWRITABLE this tick — per-runner phantom streaks can be neither advanced nor cleared (a failed neutralizing rm would leave a reusable count), so the reconciler fails CLOSED: NO phantom-busy runner is kicked and NO streak is mutated; the streaks are unverifiable and a recovered tick treats them as broken (non-consecutive)")
elif [[ -n "$gh_token" ]]; then
  runners_json="$HB_DIR/.runners-probe.json"
  if fetch_gh_runners "$gh_token" "$runners_json"; then
    # Counter-state persistence must fail LOUD (#4972, deferred MEDIUM from
    # #4971): an unwritable state dir or a counter I/O error silently kept
    # every streak at tick 1, so a phantom-busy runner was never kicked AND no
    # problem surfaced — a hidden self-heal failure. A dir that cannot be
    # created skips the whole pass (streaks cannot be tracked, and kicking
    # without the >=3-tick gate is forbidden), loudly.
    phantom_dir_ok=1
    if ! _pmk_err="$(mkdir -p "$PHANTOM_DIR" 2>&1)"; then
      phantom_dir_ok=0
      problems+=("phantom-busy reconciler: cannot create state dir ${PHANTOM_DIR}: $(printf '%s' "${_pmk_err:-<no stderr>}" | tr '\n' ' ') — streak tracking is impossible, so NO phantom-busy runner can be kicked this tick (silent stuck-at-tick-1 would hide this; surfacing loud instead)")
    fi
    # Ensure the timestamp sidecar dir exists so the per-runner time-anchor can
    # persist observation epochs. This is NON-gating (unlike the counter dir): a
    # missing .ts subdir only disables time-anchoring, which makes every streak
    # read as stale and RESET (the fail-safe toward NOT kicking) — never a
    # premature kick — so it must not skip the whole pass. Surface loud so the
    # degraded (unanchored) mode is never silent.
    if [[ "$phantom_dir_ok" -eq 1 ]] && ! _pts_mk_err="$(mkdir -p "$PHANTOM_TS_DIR" 2>&1)"; then
      problems+=("phantom-busy reconciler: cannot create timestamp sidecar dir ${PHANTOM_TS_DIR}: $(printf '%s' "${_pts_mk_err:-<no stderr>}" | tr '\n' ' ') — streaks cannot be time-anchored this tick, so every count reads as stale and resets (fail-safe toward NOT kicking); surfacing loud instead of a silent unanchored streak")
    fi
    # Busy GitHub runner names, one per line (python3 parse — bash 3.2 has no
    # JSON). A parse failure fails loud below (rc check) rather than yielding an
    # empty "nobody busy" that would silently disable the reconciler.
    runners_parse_err="$(mktemp 2>/dev/null)"
    if [[ -z "$runners_parse_err" ]]; then
      # mktemp for the parse-error sink failed — a fixed 2>"$HB_DIR/..." (or a bare
      # 2>"" fallback) would drop python3's stderr, so fail loud and reset the
      # streaks rather than reconcile off an uncaptured parse error.
      phantom_busy_names=""
      _phantom_parse_rc=1
      problems+=("phantom-busy reconciler: mktemp could not allocate a parse-error sink (host disk/TMPDIR exhausted?) for ${runners_json} — cannot reconcile runner .busy state this tick")
      _phantom_reset_all "runners parse-sink mktemp failure"
    else
      phantom_busy_names="$(python3 -c '
import json, sys
data = json.load(open(sys.argv[1]))
for r in data.get("runners", []):
    if r.get("busy"):
        print(r.get("name", ""))
' "$runners_json" 2>"$runners_parse_err")"
      _phantom_parse_rc=$?
    fi
    if [[ -n "$runners_parse_err" && "$_phantom_parse_rc" -ne 0 ]]; then
      problems+=("phantom-busy reconciler: FAILED parsing ${runners_json} (rc=${_phantom_parse_rc}): $(err_cause "$runners_parse_err" "$_phantom_parse_rc") — cannot reconcile runner .busy state this tick")
      _phantom_reset_all "runners JSON parse failure"
    elif [[ "$_phantom_parse_rc" -eq 0 && "$phantom_dir_ok" -eq 1 ]]; then
      # The reconciler proper lives in ci-heartbeat-phantom-reconcile.sh (size cap, #1489), sourced here so it
      # runs at this exact point as top-level code; the loader checked it exists before anything ran.
      # shellcheck source=ci-heartbeat-phantom-reconcile.sh
      source "${HB_PARTS_DIR}/ci-heartbeat-phantom-reconcile.sh"
    fi
    [[ -n "$runners_parse_err" ]] && rm -f "$runners_parse_err"
  elif [[ "$PROBE_RC" -eq 127 && -z "$PROBE_ERR" ]]; then
    problems+=("phantom-busy reconciler: runners probe FAILED: mktemp could not allocate a stderr sink (host disk/TMPDIR exhausted?) — a dead-runner-held dispatch slot could be invisible this tick")
    _phantom_reset_all "runners API stderr-sink mktemp failure"
  else
    problems+=("phantom-busy reconciler: could not list GitHub runners (rc=${PROBE_RC}: $(err_cause "$PROBE_ERR" "$PROBE_RC" first)) — a dead-runner-held dispatch slot could be invisible this tick")
    _phantom_reset_all "runners API list failure"
  fi
  [[ -n "$PROBE_ERR" ]] && rm -f "$PROBE_ERR"
else
  # gh token acquisition failed this tick (§7 already surfaced the cause, so no
  # double-report here). With no token, NO per-runner .busy observation is
  # possible, which breaks the >=PHANTOM_THRESHOLD CONSECUTIVE-observation
  # invariant for the WHOLE roster — clear every accrued streak so this
  # unverifiable tick cannot leave a streak at 1..N that seeds a PREMATURE
  # kickstart next episode.
  _phantom_reset_all "gh token unavailable"
fi

# ── Report ──────────────────────────────────────────────────────────
ts="$(date +%Y-%m-%dT%H:%M:%S%z)"

# Previous state for the transition-based notification. Read it BEFORE this
# tick's state is computed so an existing-but-UNREADABLE last-state file becomes
# a loud problem counted in THIS tick's status — never a silent UNKNOWN that
# masquerades as a first run. A genuinely ABSENT file IS the benign first-run
# case and stays a silent UNKNOWN.
if [[ ! -e "$STATE_FILE" ]]; then
  prev_state="UNKNOWN"
elif prev_state="$(cat "$STATE_FILE" 2>&1)"; then
  :
else
  problems+=("last-state file ${STATE_FILE} exists but is UNREADABLE ($(printf '%s' "${prev_state:-<no stderr>}" | tr '\n' ' ')) — cannot detect a HEALTHY/DEGRADED transition this tick; treating as UNKNOWN")
  prev_state="UNKNOWN"
fi

if [[ "${#problems[@]}" -eq 0 ]]; then state="HEALTHY"; else state="DEGRADED"; fi

# round-12 finding 3 + round-13 finding 5: the heartbeat-log HEALTHY record is the
# DURABLE on-disk healthy signal, so its writability must be verified HERE — before
# status.json and last_state commit HEALTHY below — WITHOUT yet committing the
# actual "$ts HEALTHY" line. round-12 originally WROTE the line here; but then a
# LATER STATE_FILE/serializer failure reclassified the tick to DEGRADED and the
# tail appended a contradictory "$ts DEGRADED" line at the SAME $ts (round-13
# finding 5 — two contradictory records for one tick). So this PROBES appendability
# only (a zero-byte append that writes no record): a failure still reclassifies the
# tick DEGRADED (round-12: an unwritable/directory $LOG can never persist a HEALTHY
# status), while the single durable log line is committed once, at the log-write
# tail below, only after the FINAL state is known — HEALTHY or DEGRADED, never both.
log_append_failed=0
if [[ "$state" == "HEALTHY" ]]; then
  if ! _log_append_err="$( { : >> "$LOG"; } 2>&1 )"; then
    problems+=("heartbeat log append FAILED for HEALTHY tick at ${LOG}: ${_log_append_err:-<no stderr>} — reclassifying this tick DEGRADED so status.json/last_state never persist a healthy state the log cannot record")
    log_append_failed=1
    state="DEGRADED"
  fi
fi

# State-file writability PROBE (round-14 HIGH 1). The authoritative last_state
# record — the file the NEXT tick reads for prev_state and the recovery notify
# below fires off — is the SINGLE SOURCE OF TRUTH for "was this tick healthy", so
# it is committed LAST and ONCE, via an atomic temp+rename (a POSIX rename is
# atomic: a torn/partial write is impossible). But a STATE_FILE that cannot be
# written must reclassify the tick DEGRADED HERE — before status.json commits — so
# the failure reaches the status payload (round-6: a persistence failure invisible
# to status.json exited "healthy") and the durable log line below records DEGRADED,
# never a HEALTHY it cannot back (round-13 finding 5). This PROBES writability with
# a temp file it immediately removes; the durable atomic commit happens at the tail,
# only after the FINAL state is known — HEALTHY only when every advisory write landed.
if [[ -e "$STATE_FILE" && ! -f "$STATE_FILE" ]]; then
  echo "$ts STATE-WRITE-FAILED $STATE_FILE exists but is not a regular file — the authoritative last-state record cannot be installed" >> "$LOG" || true
  problems+=("last-state path ${STATE_FILE} exists but is NOT a regular file — the authoritative last-state WRITE failed its pre-commit check; the next tick cannot detect a HEALTHY/DEGRADED transition")
  state="DEGRADED"
elif ! _state_probe_err="$( { : > "$STATE_FILE.tmp" && rm -f "$STATE_FILE.tmp"; } 2>&1 )"; then
  echo "$ts STATE-WRITE-FAILED could not write $STATE_FILE (pre-commit probe): ${_state_probe_err:-<no stderr>} — the authoritative last-state record cannot be persisted" >> "$LOG" || true
  problems+=("last-state file ${STATE_FILE} WRITE failed its pre-commit probe ($(printf '%s' "${_state_probe_err:-<no stderr>}" | tr '\n' ' ')) — the next tick cannot detect a HEALTHY/DEGRADED transition")
  state="DEGRADED"
fi

# status.json (atomic) — the ADVISORY health snapshot. Option A (hstack#1433,
# operator-approved 2026-07-21, resolving the r12–r15 report-tail oscillation):
# the authoritative last_state record (committed LAST via atomic rename, below) is
# the SOLE value-carrying health signal; status.json and the log HEALTHY line are
# demoted to advisory. status.json carries "authoritative": false so a machine
# reader keys health off last_state + the tick exit code, never this snapshot's
# "healthy" in isolation. Because it is a best-effort snapshot — NOT required to be
# mutually consistent with the authoritative record at every single-failure instant
# — a post-serialization commit failure (log line or last_state rename below) that
# strands it healthy:true is a bounded, documented residual, always paired with
# exit≠0. The reader contract is the QTP donor's "trust last_state + the tick exit
# code": last_state is authoritative WHEN its atomic commit succeeds, and if the
# last_state commit ITSELF fails it retains the PRIOR tick's value (after a previous
# HEALTHY tick that is stale-HEALTHY, NOT necessarily DEGRADED) — the non-zero exit
# is then the definitive per-tick signal. This is why the commit order is UNCHANGED
# (the probe still precedes the serializer; last_state still commits LAST): Option A
# closes the oscillation by DEMOTING status.json, not by reordering the commits —
# so no prior round's ordering (r13 log-defer, r14 last_state-LAST) is reversed.
serialize_ok=1
if ! list_write_err="$( { printf '%s\n' "${problems[@]+"${problems[@]}"}" > "$HB_DIR/.problems.txt"; } 2>&1 )"; then
  echo "$ts STATUS-WRITE-FAILED could not replace $HB_DIR/.problems.txt: ${list_write_err:-<no stderr>} — refusing to serialize stale problem data" >> "$LOG" || true
  serialize_ok=0
fi
if ! remediation_write_err="$( { printf '%s\n' "${remediations[@]+"${remediations[@]}"}" > "$HB_DIR/.remediations.txt"; } 2>&1 )"; then
  echo "$ts STATUS-WRITE-FAILED could not replace $HB_DIR/.remediations.txt: ${remediation_write_err:-<no stderr>} — refusing to serialize stale remediation data" >> "$LOG" || true
  serialize_ok=0
fi
# status_written may ONLY flip after the serializer AND the atomic rename both
# succeed AND a regular status file is actually in place: setting it
# unconditionally would suppress finish_guard on a serializer/disk/permission
# failure and leave a stale-or-empty status file behind a successful-looking exit.
if [[ "$serialize_ok" -eq 1 ]]; then
  python3 - "$ts" "$state" "$HB_DIR/.problems.txt" "$HB_DIR/.remediations.txt" > "$STATUS.tmp" <<'PY' || serialize_ok=0
import json, sys
ts, state = sys.argv[1], sys.argv[2]
problems = [l.rstrip("\n") for l in open(sys.argv[3]) if l.strip()]
remediations = [l.rstrip("\n") for l in open(sys.argv[4]) if l.strip()]
print(json.dumps({"ts": ts, "healthy": state == "HEALTHY",
                  "authoritative": False, "authoritative_record": "last_state",
                  "problems": problems, "remediations": remediations}, indent=2))
PY
fi
if [[ "$serialize_ok" -ne 1 ]]; then
  rm -f "$STATUS.tmp"
  echo "$ts STATUS-WRITE-FAILED could not serialize $STATUS — finish_guard marks this tick DEGRADED" >> "$LOG" || true
  problems+=("status file ${STATUS} could not be serialized this tick — the heartbeat status is not being updated")
elif [[ -e "$STATUS" && ! -f "$STATUS" ]]; then
  # $STATUS exists but is NOT a regular file (e.g. a directory left by a prior
  # botched run). `mv "$STATUS.tmp" "$STATUS"` would deposit the temp file INSIDE
  # it and STILL return success, flipping status_written=1 over a status file
  # that was never installed. Refuse loudly and keep status_written=0.
  rm -f "$STATUS.tmp"
  echo "$ts STATUS-WRITE-FAILED target $STATUS exists but is not a regular file — refusing to mv (would nest the temp inside it); finish_guard marks this tick DEGRADED" >> "$LOG" || true
  problems+=("status path ${STATUS} exists but is NOT a regular file — the heartbeat status cannot be installed and is not being updated")
elif mv "$STATUS.tmp" "$STATUS" && [[ -f "$STATUS" ]]; then
  status_written=1
else
  rm -f "$STATUS.tmp"
  echo "$ts STATUS-WRITE-FAILED could not install $STATUS (rename failed or target not a regular file afterward) — finish_guard marks this tick DEGRADED" >> "$LOG" || true
  problems+=("status file ${STATUS} could not be installed this tick (rename failed) — the heartbeat status is not being updated")
fi
# A serializer or rename failure means nothing durable landed on disk this tick.
# Re-derive $state to DEGRADED BEFORE the log/notify logic below so a
# healthy-probe tick with a FAILED status write can neither log HEALTHY nor fire
# a FALSE recovery notification (prev_state=DEGRADED -> "recovered" while the
# on-disk status is stale or absent). Each failure branch above also appends a
# problem, so DEGRADED always carries a reason and the DEGRADED log line below
# never expands an empty problems[] (a bash-3.2 set -u fault).
if [[ "$status_written" -ne 1 ]]; then
  state="DEGRADED"
fi
