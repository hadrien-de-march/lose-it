# shellcheck shell=bash
# ci-heartbeat.sh, part 1 of 10: state-file helpers, pool-capacity and queue-zombie probes, and section 0 (state-dir writability).
# Sourced by ci-heartbeat.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

# Read the CURRENT epoch and PROVE it is numeric BEFORE any cooldown arithmetic.
# A bare now_epoch="$(date +%s)" feeds an UNCHECKED value straight into
# (( now_epoch - last_epoch > 600 )): an EMPTY result (a `date` exec failure)
# evaluates to 0, so `0 - <positive last_epoch>` is negative, the cooldown reads
# as NOT expired, and the recovery branch (colima autostart / wedged-cleanup start
# / loopback-reclaim assassin) SILENTLY never fires — exactly during the outage it
# exists to heal; a non-numeric result aborts the (( )) arithmetic. Validate ONCE
# here: rc 0 = the numeric epoch on stdout; rc 1 = a human reason on stdout so the
# caller surfaces a CONTEXTUAL loud problem and skips the cooldown-gated action
# instead of mis-behaving. Bash-3.2 safe.
_now_epoch_checked() { # -> rc0: epoch on stdout ; rc1: reason on stdout
  local _now _rc
  _now="$(date +%s)"
  _rc=$?
  if [[ "$_rc" -ne 0 ]]; then
    printf "'date +%%s' FAILED (rc=%s) — cannot read the current epoch" "$_rc"
    return 1
  fi
  if [[ ! "$_now" =~ ^[0-9]+$ ]]; then
    printf "'date +%%s' returned non-numeric now-epoch '%s'" "$_now"
    return 1
  fi
  printf '%s' "$_now"
  return 0
}

# Classify a directory for SAFE ENUMERATION (globbing + stat-ing its entries).
# The recurring fail-open shape is `[[ -d "$d" ]]` (or a bare `for f in "$d"/*`)
# followed by an action on the enumerated set: an UNREADABLE directory still
# passes `[[ -d ]]`, but its glob cannot list entries, so it expands to the
# literal pattern and the loop iterates ZERO files — INDISTINGUISHABLE from a
# genuinely empty directory. A caller that deletes/resets on that empty set then
# silently does nothing (leaving stale state that can reach a destructive gate)
# while returning success. This helper separates the three states so callers can
# proceed only on a proven-empty-or-enumerable directory and FAIL CLOSED on an
# unenumerable one. Prints exactly one of: absent | enumerable | blocked
# ("blocked" = present but not an enumerable directory: unreadable/unsearchable,
# or a non-directory sitting at the path). The heartbeat runs single-user
# non-root, so read+execute permission is exactly what globbing then stat-ing the
# entries requires. Bash-3.2 safe (pure builtins, no subprocess).
_dir_state() { # _dir_state <dir> -> prints absent|enumerable|blocked
  local _d="$1"
  if [[ -d "$_d" ]]; then
    if [[ -r "$_d" && -x "$_d" ]]; then
      printf 'enumerable'
    else
      printf 'blocked'
    fi
  elif [[ -e "$_d" ]]; then
    printf 'blocked'
  else
    printf 'absent'
  fi
}

# Detect a TRUNCATED single-page `gh api ...?per_page=100` list response. The
# GitHub Actions list endpoints return {"total_count": N, "<key>": [...]} where
# <key> is capped at per_page (100); when total_count exceeds the page actually
# fetched, page-2+ entries (queued zombies, offline ghost runners, busy runners)
# are invisible to a single-page fetch and would be SILENTLY dropped. Print a
# loud "incomplete telemetry" message on stdout (empty when the page is
# complete); the caller appends it to problems via append_truncation_problem.
# The three list fetches (§7 queue, §10b ghost reap, §11 phantom reconciler) all
# route through this ONE helper so the fail-loud contract stays consistent.
gh_list_truncation() { # gh_list_truncation <json-file> <array-key> <label>
  python3 -c '
import json, sys
path, key, label = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path) as fh:
    data = json.load(fh)
items = data.get(key, [])
total = data.get("total_count")
if isinstance(total, int) and not isinstance(total, bool) and total > len(items):
    print(
        f"{label} telemetry INCOMPLETE: GitHub reports total_count={total} but "
        f"only {len(items)} entries returned on page 1 (per_page=100); page-2+ "
        f"entries are invisible this tick and would be silently dropped — reduce "
        f"the backlog or paginate the fetch"
    )
' "$1" "$2" "$3"
}

# Append a truncation problem for one list fetch, failing LOUD if the truncation
# probe itself errors (the caller only invokes this AFTER the same file parsed
# cleanly, so a json.load error here means the file vanished/changed under us —
# never a silent skip). Mutates the global `problems` array (run in the current
# shell, never a subshell), matching the script-wide problems idiom.
append_truncation_problem() { # append_truncation_problem <json-file> <array-key> <label>
  local _tp
  if _tp="$(gh_list_truncation "$1" "$2" "$3" 2>&1)"; then
    [[ -n "$_tp" ]] && problems+=("$_tp")
  else
    problems+=("${3} truncation probe FAILED for ${1}: $(printf '%s' "${_tp:-<no stderr>}" | tr '\n' ' ') — cannot confirm the list is complete this tick")
  fi
}

# Fetch this repo's self-hosted runner registrations into <out-json>. THREE
# sections read the same list — §7's zombie-cancel capacity gate, §10b's ghost
# reap and §11's phantom-busy reconciler — so the endpoint, the timeout bound and
# the token live here once: a second copy is how one of them later loses its
# bound. Same contract as probe_to_file (PROBE_RC / PROBE_ERR; the CALLER rm -f's
# PROBE_ERR, and PROBE_RC=127 with an empty PROBE_ERR means mktemp failed).
fetch_gh_runners() { # fetch_gh_runners <token> <out-json>
  GH_TOKEN="$1" probe_to_file "$2" with_timeout 25 gh api "repos/${REPO}/actions/runners?per_page=100"
}

# Does the pool have a slot a queued run could actually START on? Sets
# POOL_CAPACITY_STATE to has_capacity | saturated | unknown and
# POOL_CAPACITY_DETAIL to the counts (or the named failure). `unknown` is NOT
# capacity: §7 uses this to decide whether to CANCEL someone's queued run, and
# reading a failed probe as capacity would invent usable data from an unusable
# payload. The state is reset first so a previous call's answer is never reused.
# Page 1 only: a truncated roster can only HIDE idle runners, which errs toward
# `saturated` (defer), never toward a wrong cancel.
POOL_CAPACITY_STATE="unknown"
POOL_CAPACITY_DETAIL="not probed"
# The runner list the probe wrote; zombie_run_is_startable matches jobs against it.
POOL_RUNNERS_JSON=""
# Set POOL_CAPACITY_STATE/DETAIL from the runner list $1 (already fetched).
# Split out of probe_pool_capacity.
_classify_pool_capacity() {
  local _json="$1" _state
  if ! capture_cmd python3 "$SCRIPT_DIR/ci_heartbeat_queue_zombies.py" capacity "$_json"; then
    POOL_CAPACITY_DETAIL="runner-list parse FAILED for ${_json} (rc=${CAP_RC}): $(printf '%s' "${CAP_ERR:-<no stderr>}" | tr '\n' ' ')"
    return 0
  fi
  _state="${CAP_OUT%%$'\n'*}"
  case "$_state" in
    has_capacity|saturated)
      POOL_CAPACITY_STATE="$_state"
      POOL_CAPACITY_DETAIL="${CAP_OUT#*$'\n'}"
      ;;
    *)
      POOL_CAPACITY_DETAIL="runner-list classifier printed an unrecognised state '${_state}' for ${_json} (expected has_capacity|saturated)"
      ;;
  esac
  return 0
}

probe_pool_capacity() { # probe_pool_capacity <token>
  local _json="$HB_DIR/.runner-capacity.json"
  POOL_RUNNERS_JSON="$_json"
  POOL_CAPACITY_STATE="unknown"
  POOL_CAPACITY_DETAIL="not probed"
  if ! fetch_gh_runners "$1" "$_json"; then
    if [[ "$PROBE_RC" -eq 127 && -z "$PROBE_ERR" ]]; then
      POOL_CAPACITY_DETAIL="runner-list probe FAILED: mktemp could not allocate a stderr sink (host disk/TMPDIR exhausted?)"
    else
      POOL_CAPACITY_DETAIL="runner-list probe FAILED (rc=${PROBE_RC}): $(err_cause "$PROBE_ERR" "$PROBE_RC" first)"
    fi
    [[ -n "$PROBE_ERR" ]] && rm -f "$PROBE_ERR"
    return 0
  fi
  [[ -n "$PROBE_ERR" ]] && rm -f "$PROBE_ERR"
  _classify_pool_capacity "$_json"
  return 0
}

# Can EVERY queued job of ONE zombie run start right now? The pool-wide probe
# above is only an early out: an idle CPU-only runner says nothing about a GPU
# job whose GPU runner is busy, and cancelling that job destroys work that was
# waiting for its own runner type (agent-review HIGH). So the run's jobs are
# fetched (bounded + tokened like every gh call here) and matched against the
# runner list probe_pool_capacity just wrote, by the SAME per-job label match
# the janitor's wedge argument uses; a job in the FRESH payload that already
# started or finished refuses too (the run moved on after the queue snapshot,
# agent-review HIGH on a862310fa). ATTEMPT IDENTITY: the >6h age belongs to the
# attempt the queue snapshot saw, so the FRESH run object and EVERY fresh job
# must still report that run_attempt; a rerun in between (a seconds-old attempt
# whose queued jobs look exactly like a zombie's) or a missing/malformed attempt
# refuses, naming run id, snapshot attempt and observed attempt (agent-review
# HIGH on c733ef090). The run object is read LAST, nearest the cancel, and the
# queue snapshot only NOMINATES: that run object must itself prove id, attempt,
# `queued` status and its OWN run_started_at >6h old (ci_heartbeat_zombie_license).
# Returns 0 only on a proven `compatible`; every failure sets RUN_CAPACITY_DETAIL
# to a named cause and returns 1.
RUN_CAPACITY_DETAIL=""
# Bounded, tokened GET of one zombie payload into a file; a failure names $4.
fetch_zombie_json() { # fetch_zombie_json <token> <api path> <out file> <label>
  if ! GH_TOKEN="$1" capture_cmd with_timeout 25 gh api "$2"; then
    RUN_CAPACITY_DETAIL="$4 fetch FAILED (rc=${CAP_RC}): $(printf '%s' "${CAP_ERR:-<no stderr>}" | tr '\n' ' ' | cut -c1-200)"
    return 1
  fi
  if ! printf '%s\n' "$CAP_OUT" > "$3"; then
    RUN_CAPACITY_DETAIL="could not write the $4 payload to $3"
    return 1
  fi
  return 0
}
zombie_run_is_startable() { # zombie_run_is_startable <token> <run id> <snapshot run_attempt>
  local _jobs="$HB_DIR/.zombie-run-jobs.json" _run="$HB_DIR/.zombie-run.json"
  RUN_CAPACITY_DETAIL=""
  fetch_zombie_json "$1" "repos/${REPO}/actions/runs/$2/jobs?per_page=100" "$_jobs" jobs || return 1
  fetch_zombie_json "$1" "repos/${REPO}/actions/runs/$2" "$_run" "run object" || return 1
  if ! capture_cmd python3 "$SCRIPT_DIR/ci_heartbeat_queue_zombies.py" run-capacity "$POOL_RUNNERS_JSON" "$_jobs" \
      --run-json "$_run" --run-id "$2" --snapshot-attempt "$3"; then
    RUN_CAPACITY_DETAIL="jobs/runner match FAILED (rc=${CAP_RC}): $(printf '%s' "${CAP_ERR:-<no stderr>}" | tr '\n' ' ')"
    return 1
  fi
  RUN_CAPACITY_DETAIL="${CAP_OUT#*$'\n'}"
  case "${CAP_OUT%%$'\n'*}" in
    compatible) return 0 ;;
    incompatible) return 1 ;;
    *) RUN_CAPACITY_DETAIL="jobs/runner matcher printed an unrecognised state '${CAP_OUT%%$'\n'*}' (expected compatible|incompatible)"; return 1 ;;
  esac
}

# Report cancel attempts and guard refusals. Scheduled deferrals are recorded by zombie_attempts.
report_zombie_reap() { # report_zombie_reap <" id" cancelled> <" id(cause)" retry> <" id(cause)" blocked>
  local _cancelled="$1" _retry="$2" _blocked="$3"
  if [[ -n "$_blocked" ]]; then
    problems+=("zombie queued run(s) NOT cancelled this tick — the run's FRESH jobs do not prove it is still a stuck queued zombie (the fresh run and EVERY job must still be at the snapshot run_attempt, the fresh run object must still say queued with its own run_started_at >6h old, no job may have started, and EVERY queued job needs an online, explicitly idle runner carrying all its labels):${_blocked} — the run may have started or been re-run since the queue snapshot, or be waiting for its own runner type, so a >6h age does not prove it can never start. Re-evaluated every tick; allowlist a genuinely immortal id in ${ZOMBIE_ALLOWLIST} by hand with the reason")
  fi
  if [[ -n "$_retry" ]]; then
    problems+=("zombie queued run(s) could not be cancelled and will be RETRIED next tick while below 3 failures, then once an hour per run:${_retry} — deliberately never auto-allowlisted: a failed cancel cannot distinguish a run GitHub refuses from an expired token or an outage, and allowlisting is permanent. If one is genuinely immortal, add it to ${ZOMBIE_ALLOWLIST} by hand with the reason")
  fi
  if [[ -n "$_cancelled" ]]; then
    remediations+=("cancelled zombie queued run(s)${_cancelled} — queued >6h by current-attempt age while an idle online runner carried every queued job's labels (${POOL_CAPACITY_DETAIL})")
  fi
  return 0
}

# Cancel §7's zombie queued runs. A run queued >6h (by CURRENT-attempt age)
# holds a queue slot and skews every saturation signal this tick computes, and
# leaving it to an operator means it holds that slot for as long as nobody looks.
#  * CAPACITY GATE: age alone cannot tell an immortal run from one delayed by a
#    drained pool, an outage or the §10c throttle, so nothing is cancelled unless
#    the pool has an explicitly idle online runner. Deferral is a named problem.
#  * PER-RUN LABEL GUARD: that pool-wide reading is only the cheap early out.
#    Each run is cancelled only when zombie_run_is_startable proves EVERY one of
#    its queued jobs has an idle online runner carrying all of that job's labels;
#    an idle CPU runner never licenses cancelling a job waiting for a busy GPU one.
#  * BOUNDED + TOKENED like every gh call here: unbounded, a stalled GitHub hangs
#    the tick so no status is written; untokened, gh cancels as whichever account
#    is active and every zombie fails forever. capture_cmd sits OUTSIDE
#    with_timeout, because with_timeout execs through perl, which cannot run a
#    shell function.
#  * NEVER AUTO-ALLOWLISTED: allowlisting is permanent, and a failed cancel cannot
#    tell a run GitHub refuses from an expired token or an outage. A failed cancel
#    is retried next tick while below three failures, then hourly. The exact paired refusal (#4232) is
#    re-verified hourly by ci_heartbeat_zombie_backoff.py; never allowlisted.
# zombie_attempts <subcommand> [run id]: per-run cancel attempts (3 tries, then hourly, 24 h expiry).
# Exit 0 go, 1 wait (cancel-gate), 2 a state fault: reported, never wiped. Gated BEFORE the per-run GETs (QTP 2026-12-08: 15 % of the bucket).
zombie_attempts() {
  local _sub="$1" _id="${2:-}" _rc=0
  capture_cmd python3 "$SCRIPT_DIR/ci_heartbeat_zombie_backoff.py" "$_sub" "$HB_DIR/zombie-cancel-attempts" ${_id:+"$_id"} || _rc=$?
  [[ "$_sub" == cancel-gate && "$_rc" -eq 1 ]] && problems+=("zombie queued run $_id cancel deferred after repeated failed attempts (hourly retry)")
  [[ "$_rc" -ge 2 ]] && problems+=("zombie cancel-attempt state ${_sub} FAILED${_id:+ for run ${_id}} (rc=${CAP_RC}): ${CAP_ERR}$([[ "$_sub" == cancel-gate ]] && printf ' — cancel skipped for this run')")
  return "$_rc"
}

cancel_queue_zombie() { # cancel_queue_zombie <token> <run id>; called ONLY after the fresh guards
  cancel_queue_zombie_once "$1" "$2"
  case "$ZOMBIE_CANCEL_OUTCOME" in
    cancelled) zombie_attempts cancel-clear "$2" || true ;;
    retry) zombie_attempts cancel-failed "$2" || true ;;
  esac
  return 0
}

cancel_queue_zombie_once() { # one plain cancel, then force-cancel or the exact-pair back-off
  local _cancel_error _force_error _helper="$SCRIPT_DIR/ci_heartbeat_zombie_backoff.py"
  ZOMBIE_CANCEL_OUTCOME="retry"
  if GH_TOKEN="$1" capture_cmd with_timeout 25 gh run cancel "$2" --repo "$REPO"; then
    ZOMBIE_CANCEL_OUTCOME="cancelled"; return 0
  fi
  _cancel_error="$CAP_ERR"
  ZOMBIE_CANCEL_DETAIL="rc=${CAP_RC}: ${_cancel_error}"
  if ! capture_cmd python3 "$_helper" completed "$_cancel_error"; then
    # Exit 1 is the classifier's "not that refusal"; anything else is the classifier itself failing.
    [[ "$CAP_RC" -eq 1 ]] || problems+=("zombie run $2 refusal classifier FAILED: ${_helper} exited ${CAP_RC}: ${CAP_ERR} — retrying next tick")
    return 0
  fi
  if GH_TOKEN="$1" capture_cmd with_timeout 25 gh api -X POST "repos/${REPO}/actions/runs/$2/force-cancel"; then
    ZOMBIE_CANCEL_OUTCOME="cancelled"; return 0
  fi
  _force_error="$CAP_ERR"
  ZOMBIE_CANCEL_DETAIL="${ZOMBIE_CANCEL_DETAIL}; force-cancel rc=${CAP_RC}: ${_force_error}"
  if capture_cmd python3 "$_helper" record "$HB_DIR/zombie-backoff" "$REPO" "$HB_DIR/.zombie-run.json" "$_cancel_error" "$_force_error"; then
    ZOMBIE_CANCEL_OUTCOME="backoff"
    problems+=("$CAP_OUT")
  elif [[ "$CAP_RC" -ne 1 ]]; then
    problems+=("zombie run $2 backoff FAILED (rc=${CAP_RC}): ${CAP_ERR} — retrying next tick")
  fi
  return 0
}

reap_queue_zombies() { # reap_queue_zombies <token> <space-separated <run id>@<snapshot run_attempt>>
  local _token="$1" _ids="$2" _entry _zid _zatt _cancelled="" _retry="" _blocked="" _zid_list
  # read -a splits on whitespace WITHOUT pathname expansion (an unquoted
  # `for x in $_ids` would glob a stray `*`). bash-3.2 safe.
  read -r -a _zid_list <<< "$_ids"
  probe_pool_capacity "$_token"
  if [[ "$POOL_CAPACITY_STATE" != "has_capacity" ]]; then
    problems+=("zombie queued run(s) ${_ids} NOT cancelled this tick — the runner pool has no online-idle slot (${POOL_CAPACITY_STATE}: ${POOL_CAPACITY_DETAIL}), so a >6h queue age does not prove the run can never start: a drained pool, an outage or the §10c base throttle look the same. Re-evaluated every tick; restore pool capacity, or allowlist a genuinely immortal id in ${ZOMBIE_ALLOWLIST} by hand with the reason")
    return 0
  fi
  for _entry in ${_zid_list[@]+"${_zid_list[@]}"}; do
    # An entry without "@" has NO snapshot attempt: passed empty, it defers.
    _zid="${_entry%%@*}" _zatt=""
    [[ "$_entry" == *@* ]] && _zatt="${_entry#*@}"
    if [[ ! "$_zid" =~ ^[0-9]+$ ]]; then
      problems+=("zombie reap: refusing non-numeric run id '${_zid}' from the queue classifier — nothing cancelled for it")
      continue
    fi
    zombie_attempts cancel-gate "$_zid" || continue
    if ! zombie_run_is_startable "$_token" "$_zid" "$_zatt"; then
      _blocked="${_blocked} ${_zid}(${RUN_CAPACITY_DETAIL})"
      continue
    fi
    cancel_queue_zombie "$_token" "$_zid"
    [[ "$ZOMBIE_CANCEL_OUTCOME" == cancelled ]] && _cancelled="${_cancelled} ${_zid}"
    [[ "$ZOMBIE_CANCEL_OUTCOME" == retry ]] && _retry="${_retry} ${_zid}($(printf '%s' "$ZOMBIE_CANCEL_DETAIL" | tr '\n' ' ' | cut -c1-400))"
  done
  report_zombie_reap "$_cancelled" "$_retry" "$_blocked"
  return 0
}

# Shared time-anchor for persisted CONSECUTIVE-tick streak counters (§10 thrash
# governor + §11 phantom-busy reconciler). A bare tick COUNT cannot tell a
# genuine N-in-a-row streak from a STALE pre-reboot/pre-freeze count that a
# single later tick would chain straight into a destructive gate. Each streak
# persists the epoch of its last observation in a sidecar; this helper reports
# whether that sidecar still proves the streak is consecutive. The streak must
# be RESET (rc 1) when the CURRENT epoch is itself non-numeric/empty (round-9
# finding 1: a bad `date +%s` makes the streak's freshness UNVERIFIABLE, so it
# fails toward reset — it must NEVER let a caller advance a count on an unknowable
# "now"), or the sidecar is missing, unreadable, non-numeric, dated in the FUTURE
# (stored > now: a corrupt clock/value whose NEGATIVE age would otherwise sneak
# past a plain `> stale` comparison — round-8 finding 3), or older than the stale
# window (round-7 thrash + round-8 phantom findings). Only a numeric non-future
# "now" AND a present, numeric, non-future, within-window timestamp return rc 0
# (fresh — the streak may chain). On rc 1 the human-readable reason is echoed on
# stdout (no trailing newline) so the caller can fold it into its loud problem;
# rc 0 echoes nothing. Bash-3.2 safe. Every epoch is validated (`^[0-9]{1,15}$`)
# and base-10-normalized (`10#`) BEFORE arithmetic here, so the caller no longer
# pre-guards the "now": routing a bad now through this single mechanism is what
# keeps every "current epoch invalid" path on the reset side.
_streak_ts_fresh() { # _streak_ts_fresh <now-epoch> <ts-file> <stale-secs>
  local _now="$1" _tsf="$2" _stale="$3" _raw _age
  if [[ ! "$_now" =~ ^[0-9]{1,15}$ ]]; then
    printf 'current epoch %s is non-numeric/empty (unverifiable now; cannot time-anchor)' "${_now:-<empty>}"
    return 1
  fi
  if [[ ! -f "$_tsf" ]]; then
    printf 'no prior-observation timestamp (unknown age)'
    return 1
  fi
  if ! _raw="$(cat "$_tsf" 2>&1)" || [[ ! "$_raw" =~ ^[0-9]{1,15}$ ]]; then
    printf 'prior-observation timestamp is unreadable/non-numeric (unknown age)'
    return 1
  fi
  _age=$(( 10#$_now - 10#$_raw ))
  if (( _age < 0 )); then
    printf 'prior-observation timestamp %s is in the FUTURE (now %s, age %ss < 0 — corrupt clock/value)' "$_raw" "$_now" "$_age"
    return 1
  fi
  if (( _age > _stale )); then
    printf 'prior-observation timestamp %s is stale (now %s, age %ss > %ss window)' "$_raw" "$_now" "$_age" "$_stale"
    return 1
  fi
  return 0
}

# ── 0. State-dir writability precondition (round-14 HIGH 2/3) ────────
# The §10 thrash and §11 phantom governors accrue CONSECUTIVE-tick streaks in
# $HB_DIR and NEUTRALIZE them with `rm -f` when the condition clears. If $HB_DIR
# is read-only/unwritable this tick, NEITHER the streak increment NOR its
# neutralizing rm can land — and a `rm -f` that ITSELF fails leaves a reusable
# count that can reach the kill/kick threshold once permissions recover WITHIN
# the streak window, on a streak that was never actually consecutive (the
# unwritable tick was blind). Probe writability ONCE, up front: create then
# remove a temp file. On failure the tick CANNOT maintain or clear any streak,
# so it fails CLOSED — §10 does no burst drain / tree-kill and §11 kicks nothing,
# and neither advances a streak (a single top-of-tick guard that subsumes every
# per-`rm` neutralize-failure site). The failure is recorded LOUDLY so a recovered
# later tick treats the streaks as broken (non-consecutive) rather than chaining a
# count that spanned the blind tick, and the Report section marks the tick DEGRADED.
hb_dir_writable=1
_hbw_probe="${HB_DIR}/.writable-probe.$$"
if ! _hbw_err="$( { : > "$_hbw_probe"; } 2>&1 )"; then
  hb_dir_writable=0
  problems+=("heartbeat state dir ${HB_DIR} is NOT writable this tick ($(printf '%s' "${_hbw_err:-<no stderr>}" | tr '\n' ' ')) — the §10 thrash and §11 phantom governors cannot maintain OR neutralize their consecutive-tick streak counters, so this tick fails CLOSED: no burst drain, no phantom kickstart, no streak increment; the streaks are UNVERIFIABLE and a recovered tick treats them as broken (non-consecutive)")
else
  # round-15 HIGH 1: verify the DELETE half too. An ACL that permits create but
  # denies unlink leaves the probe file behind, yet the create-only check above
  # would keep hb_dir_writable=1 — even though the §10/§11 neutralizing rm's can
  # never land. Capture the rm stderr AND confirm the file is actually gone; a
  # non-zero rm OR a surviving probe fails CLOSED, same as the create-fails branch.
  if ! _hbw_rm_err="$( { rm -f "$_hbw_probe"; } 2>&1 )" || [[ -e "$_hbw_probe" ]]; then
    hb_dir_writable=0
    problems+=("heartbeat state dir ${HB_DIR} permits CREATE but not DELETE this tick ($(printf '%s' "${_hbw_rm_err:-<no stderr>}" | tr '\n' ' ')) — the §10/§11 neutralizing rm's cannot land, so this tick fails CLOSED: no burst drain, no phantom kickstart, no streak increment; the streaks are UNVERIFIABLE and a recovered tick treats them as broken (non-consecutive)")
  fi
fi
