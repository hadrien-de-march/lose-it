# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 9 of 15: rerun gates: lane-failure evidence, determinism, drained pool; sweep 1 starts.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

# janitor_stage_lane_evidence <head_sha> <statuses_file> <check_runs_file> <out_file>
# — write `{"statuses": …, "check_runs": …}` for the oracle into <out_file>.
#   Returns 1 (diagnostic on stderr) only when the STATUSES cannot be read: the
#   verdict depends on them. A check-runs fetch failure is announced and staged
#   as `[]`, which keeps the oracle in channel mode — a missing entry then reads
#   Unresolved, never a silently-trusted capped description. Through FILES,
#   never argv: a large id list overflows a single argument (#10647 donor).
#   `filter=all`: every failing lane of every attempt publishes its list under
#   ONE check-run name, and GitHub's default (`latest`) keeps only the newest.
janitor_stage_lane_evidence() {
  local head_sha="$1" statuses="$2" check_runs="$3" out="$4"
  if ! gh api "repos/${REPO}/commits/${head_sha}/statuses?per_page=100" --paginate --slurp \
      > "${statuses}" 2>"${probe_err}"; then
    echo "ci-janitor: ${JANITOR_LANE_FAILURE_CONTEXT} status probe failed for ${head_sha:0:9}: $(tr '\n' ' ' < "${probe_err}")" >&2
    return 1
  fi
  if ! gh api "repos/${REPO}/commits/${head_sha}/check-runs?filter=all&per_page=100" --paginate --slurp \
      > "${check_runs}" 2>"${probe_err}"; then
    echo "ci-janitor: check-runs probe failed for ${head_sha:0:9} (the uncapped failing-id channel is unavailable this tick): $(tr '\n' ' ' < "${probe_err}")" >&2
    printf '[]' > "${check_runs}" || return 1
  fi
  if ! jq -n --slurpfile statuses "${statuses}" --slurpfile check_runs "${check_runs}" \
      '{"statuses": $statuses[0], "check_runs": $check_runs[0]}' > "${out}" 2>"${probe_err}"; then
    echo "ci-janitor: the ${JANITOR_LANE_FAILURE_CONTEXT} evidence for ${head_sha:0:9} did not assemble: $(tr '\n' ' ' < "${probe_err}")" >&2
    return 1
  fi
}

# janitor_lane_failure_evidence <head_sha>
# — echo the oracle's `deterministic|…`, `single|…`, `timeout|…`, `none|…` or
#   `indeterminate|<why>` for this EXACT head. Keyed on the head SHA alone: a
#   commit status belongs to a commit, so one head's evidence can never be
#   read against another head's work. Always returns 0.
janitor_lane_failure_evidence() {
  local head_sha="$1" statuses check_runs payload token=""
  if ! statuses="$(mktemp)" || ! check_runs="$(mktemp)" || ! payload="$(mktemp)"; then
    printf 'indeterminate|could not allocate temp files for the lane evidence of %s' "${head_sha:0:9}"
    return 0
  fi
  if ! janitor_stage_lane_evidence "${head_sha}" "${statuses}" "${check_runs}" "${payload}"; then
    token="indeterminate|the ${JANITOR_LANE_FAILURE_CONTEXT} evidence of ${head_sha:0:9} could not be read (see above)"
  elif ! token="$(python3 "${SWEEPS_DIR}/ci_janitor_lane_evidence.py" < "${payload}")"; then
    token="indeterminate|the lane-evidence oracle failed for ${head_sha:0:9} (see above)"
  fi
  rm -f "${statuses}" "${check_runs}" "${payload}"
  printf '%s' "${token}"
}

# janitor_determinism_gate <pr_num> <pr_sha> <run_id>
# — 1 (refused, announced and counted) ONLY on a `deterministic` verdict; 0 on
#   every other verdict, each said out loud so a fail-open is never silent.
janitor_determinism_gate() {
  local pr_num="$1" pr_sha="$2" run_id="$3" evidence
  evidence="$(janitor_lane_failure_evidence "${pr_sha}")"
  case "${evidence%%|*}" in
    deterministic)
      echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} — NOT rerunning cancelled run ${run_id}: a durable ${JANITOR_LANE_FAILURE_CONTEXT} status records the SAME failure on ${JANITOR_DETERMINISM_MIN_OBSERVATIONS}+ separate attempts of this EXACT head (${evidence#deterministic|}). A rerun re-runs the same test on the same code; this head needs a COMMIT." >&2
      janitor_announce_futile_rerun "${pr_num}" "${pr_sha}" "${run_id}" \
        "${JANITOR_LANE_FAILURE_CONTEXT}: ${evidence#deterministic|}" "${evidence#deterministic|}" deterministic_lane
      deterministic_refused=$((deterministic_refused + 1))
      return 1 ;;
    single) echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} — ${JANITOR_LANE_FAILURE_CONTEXT} names ONE failing attempt (${evidence#single|}); one failure is not a repeatable one, so the rerun is NOT refused" >&2 ;;
    timeout) echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} — a lane TIMEOUT (${evidence#timeout|}) is the capacity shape, not a code verdict; the rerun is NOT refused" >&2 ;;
    none) ;;
    indeterminate) echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} — ${JANITOR_LANE_FAILURE_CONTEXT} evidence INDETERMINATE: ${evidence#indeterminate|}; a probe fault never refuses a rerun" >&2 ;;
    *) echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} — UNKNOWN lane-evidence verdict ${evidence}; treated as no information" >&2 ;;
  esac
  return 0
}

# janitor_head_base_state <pr_num> <head_sha>
# — echo `current|<base_sha>|<status>`, `stale|<base_sha>|<status>` or
#   `indeterminate|<why>`: does this head CONTAIN its base branch's tip? Asked
#   against the base BRANCH TIP (a commit that is on the base by construction),
#   never against a fixing PR's head — a squash merge leaves that SHA nowhere
#   on the base. The compare endpoint answers server-side. Detection only.
janitor_head_base_state() {
  local pr_num="$1" head_sha="$2" base_ref compare status base_sha
  if ! base_ref="$(gh api "repos/${REPO}/pulls/${pr_num}" --jq '.base.ref' 2>"${probe_err}")" || [[ -z "${base_ref}" ]]; then
    printf 'indeterminate|base-ref probe failed for PR #%s: %s' "${pr_num}" "$(tr '\n' ' ' < "${probe_err}")"
    return 0
  fi
  if ! compare="$(gh api "repos/${REPO}/compare/$(urlencode_path_component "${base_ref}")...${head_sha}" \
      --jq '"\(.status // "")|\(.base_commit.sha // "")"' 2>"${probe_err}")"; then
    printf 'indeterminate|compare %s...%s failed: %s' "${base_ref}" "${head_sha:0:9}" "$(tr '\n' ' ' < "${probe_err}")"
    return 0
  fi
  status="${compare%%|*}"
  base_sha="${compare#*|}"
  case "${status}" in
    ahead|identical) printf 'current|%s|%s' "${base_sha}" "${status}" ;;
    behind|diverged) printf 'stale|%s|%s' "${base_sha}" "${status}" ;;
    *) printf 'indeterminate|unreadable compare status %q' "${status}" ;;
  esac
}

# janitor_head_leaves_untouched <pr_num> <evidence_text>
# — echo `untouched|<files>`, `touched|<file>` or `indeterminate|<why>`: could
#   THIS head have caused the named failures? Decided by
#   scripts/ci_janitor_head_ownership.py against the repository's
#   coverage-impact map; no map, or an unmapped test, is `indeterminate`.
janitor_head_leaves_untouched() {
  local pr_num="$1" evidence="$2" files token
  if ! files="$(gh api "repos/${REPO}/pulls/${pr_num}/files" --paginate --jq '.[].filename' 2>"${probe_err}")"; then
    printf 'indeterminate|changed-file probe failed for PR #%s: %s' "${pr_num}" "$(tr '\n' ' ' < "${probe_err}")"
    return 0
  fi
  if ! token="$(printf '%s\n' "${files}" | python3 "${SWEEPS_DIR}/ci_janitor_head_ownership.py" \
      --evidence "${evidence}" --repo-root "${SWEEPS_DIR}/..")"; then
    token="indeterminate|head-ownership oracle failed for PR #${pr_num} (see above)"
  fi
  printf '%s' "${token}"
}

# janitor_stale_base_escalation <pr_num> <pr_sha> <run_id> <cancel_count>
# — at the moment the K-cancel breaker gives up on a head, ask whether it is
#   UN-RERUNNABLE: a rerun replays the ORIGINAL merge ref, so a head red on a
#   defect since fixed on the base can never go green by rerunning. The claim
#   (and its notice) needs ALL THREE legs — the head lacks the base tip, a
#   DETERMINISTIC lane failure is recorded on it, and the failing tests lie
#   outside anything this head could have caused. Anything less is logged as
#   exactly what was observed, with no claim and no comment: a wrong "merge
#   the base in" voids the PR's review and CI verdicts. Never changes the
#   back-off itself.
janitor_stale_base_escalation() {
  local pr_num="$1" pr_sha="$2" run_id="$3" cancels="$4" base evidence ownership
  base="$(janitor_head_base_state "${pr_num}" "${pr_sha}")"
  [[ "${base%%|*}" == "stale" ]] || return 0
  if [[ "${throttle_state:-}" == paused\|* ]]; then
    echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} lacks its base tip (${base#stale|}), but the base pool is deliberately drained (${throttle_state#paused|}) — the cancels are consistent with capacity, so no un-rerunnable claim is made" >&2
    return 0
  fi
  evidence="$(janitor_lane_failure_evidence "${pr_sha}")"
  if [[ "${evidence%%|*}" != "deterministic" ]]; then
    echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} lacks its base tip (${base#stale|}) — an OBSERVATION only: no deterministic ${JANITOR_LANE_FAILURE_CONTEXT} evidence (${evidence}), so no un-rerunnable claim is made" >&2
    return 0
  fi
  ownership="$(janitor_head_leaves_untouched "${pr_num}" "${evidence#deterministic|}")"
  if [[ "${ownership%%|*}" != "untouched" ]]; then
    echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} lacks its base tip and fails deterministically, but it may have caused the failure itself (${ownership}) — no base merge is prescribed" >&2
    return 0
  fi
  echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} is UN-RERUNNABLE: it lacks its base tip (${base#stale|}), fails deterministically (${evidence#deterministic|}) in tests it cannot have caused (${ownership#untouched|}) — a rerun replays the ORIGINAL merge ref; merge the base in" >&2
  janitor_announce_futile_rerun "${pr_num}" "${pr_sha}" "${run_id}" \
    "${cancels} cancelled attempt(s); ${JANITOR_LANE_FAILURE_CONTEXT}: ${evidence#deterministic|}" \
    "the head lacks its base tip (\`${base#stale|}\`) and the failing tests (\`${ownership#untouched|}\`) lie outside this PR's changes" stale_base
  stale_base_escalated=$((stale_base_escalated + 1))
}

# ── Cause-aware rerun gates: a DELIBERATELY drained pool ────────────────────
# ci-heartbeat.sh §10c takes idle base runners offline under sustained thrash,
# and lanes on a paused runner die `cancelled` with no failed job — this
# sweep's rerun trigger. A rerun then adds the load that caused the pause. The
# heartbeat publishes its state (§10d); a `paused` export DEFERS the rerun this
# tick. A delay, never a refusal: no notice, no counter consumed, and the next
# tick re-asks. A missing, stale or malformed export is `unknown` and changes
# nothing — the scheduled workflow layer runs off-host and can never see it.

#: How old the export may be and still describe NOW: the heartbeat rewrites it
#: every ~60s tick, so five missed ticks means it has died, not that the pool
#: is still drained.
JANITOR_THROTTLE_STATE_MAX_AGE_DEFAULT=300

# janitor_pool_throttled
# — echo `paused|<detail>`, `clear|<detail>` or `unknown|<why>` from the export
#   at CI_JANITOR_THROTTLE_STATE_FILE (the host tick points it at the
#   heartbeat's). Always returns 0. An unrecognised state is `unknown`, never a
#   fallback to `clear`: falling toward "not throttled" reopens the loop.
janitor_pool_throttled() {
  local file="${CI_JANITOR_THROTTLE_STATE_FILE:-}" line max_age state count written age
  if [[ -z "${file}" || ! -r "${file}" ]]; then
    printf 'unknown|no readable throttle export (%s)' "${file:-CI_JANITOR_THROTTLE_STATE_FILE unset}"
    return 0
  fi
  if ! line="$(head -n 1 "${file}" 2>&1)" || [[ "${line}" != v1\|* ]]; then
    printf 'unknown|the throttle export at %s is not the v1 contract: %q' "${file}" "${line}"
    return 0
  fi
  local __r__throttle_export_age=''
  _throttle_export_age
  [[ -z "$__r__throttle_export_age" ]] || return "$__r__throttle_export_age"
  case "${state}" in
    paused) printf 'paused|%s base runner(s) held offline by the host-load throttle as of %ss ago' "${count}" "${age}" ;;
    clear) printf 'clear|throttle idle as of %ss ago' "${age}" ;;
    *) printf 'unknown|the throttle export carries the unrecognised state %q' "${state}" ;;
  esac
}

# Read the export's state and age; an unreadable epoch or a stale export says nothing about now
# Split out of janitor_pool_throttled for the size cap (#1489) and called in place, so it runs in
# janitor_pool_throttled's scope.
_throttle_export_age() {
  max_age="$(positive_int_or_default CI_JANITOR_THROTTLE_STATE_MAX_AGE_SECONDS \
    "${CI_JANITOR_THROTTLE_STATE_MAX_AGE_SECONDS:-${JANITOR_THROTTLE_STATE_MAX_AGE_DEFAULT}}" \
    "${JANITOR_THROTTLE_STATE_MAX_AGE_DEFAULT}" 18)"
  IFS='|' read -r _ state count written _ <<< "${line}"
  if [[ ! "${written}" =~ ^[0-9]{1,18}$ ]]; then
    printf 'unknown|the throttle export carries a non-numeric write epoch %q' "${written}"
    { __r__throttle_export_age=0; return 0; }
  fi
  age=$(( $(date +%s) - written ))
  if (( age < 0 || age > max_age )); then
    printf 'unknown|the throttle export is %ss old (allowed 0..%ss) — its heartbeat is not ticking, so it says nothing about NOW' "${age}" "${max_age}"
    { __r__throttle_export_age=0; return 0; }
  fi
  return 0
}


# janitor_throttle_gate <pr_num> <pr_sha> <run_id>
# — 1 (deferred and counted) while the tick's throttle reading is `paused`.
janitor_throttle_gate() {
  local pr_num="$1" pr_sha="$2" run_id="$3"
  [[ "${throttle_state%%|*}" == "paused" ]] || return 0
  echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} — DEFERRING the rerun of cancelled run ${run_id}: the base pool is deliberately drained right now (${throttle_state#paused|}); a rerun would add the load that caused the pause. Retried on a later tick." >&2
  throttle_deferred=$((throttle_deferred + 1))
  return 1
}

reaped=0
rerun_grace=0
retriggered=0
breaker_skipped=0
coverage_runless=0
probe_indeterminate=0
# Carry the count-race streak of the last tick; only the end-of-tick gate of
# this tick writes it back (janitor_count_race_streak_open, count-race part).
janitor_count_race_streak_open
# Per-tick membership set of run IDs already cancelled by an earlier sweep.
# GitHub's async cancel is eventually-consistent: a run cancelled AND counted in
# sweep-1 (or sweep-3) can still surface as in_progress in sweep-4's probe within
# the same tick. Re-cancelling it would double-count hung_reaped or turn the
# benign already-cancelled race into a fatal cancel-failure (the plain cancel
# POST 409s while the re-fetch still reads in_progress → fatal). Space-delimited
# set (bash-3.2 safe; same idiom as gh()'s ``joined`` accumulator).
janitor_cancelled_ids=" "

# ── 1. Superseded live + gate-held CI runs ───────────────────
# Fail LOUD on probe errors (rate limit, auth): a janitor that
# silently no-ops trains everyone to assume the queue is clean.
#
# Five live/gate-held statuses, same superseded predicates (branch gone / head
# moved):
#   queued      — the original sweep (wedged concurrency groups under backlog).
#   in_progress — GitHub's own cancel-in-progress misses superseded in-progress
#     runs under backlog, and the push-triggered off-pool reaper
#     (pr-ci-supersede-cancel.yml, ubuntu) can itself be down or starved; this
#     sweep is the symmetric off-pool BACKSTOP so a superseded run holding
#     runners dies within one 180s tick instead of waiting for sweep-4's 75m
#     dead-runner line. No K-breaker here: cancelling a superseded PR run FREES
#     pool capacity (unlike sweep-2 retriggers, which consume it), and PR CI has
#     no Main-CI-style last-tested stamp to starve (sweep-3's K-bound rationale
#     does not apply). The head-moved predicate is inherently supersede-safe:
#     the newest run's head == the live branch tip, so it is never selected.
#   pending     — a run HELD by its concurrency group. Held runs ACCEPT a plain
#     cancel POST and can silently no-op it (2026-07-16 #4805→#4890), so rows
#     seen pending pass held="held" and the cancel helper confirms the
#     completed readback, escalating to force-cancel while the run stays live.
#   waiting     — a run HELD at an environment-approval gate (deployment
#     protection rule). A consumer with such a gate can strand a SUPERSEDED run
#     in waiting indefinitely; widening the held CLASSIFIER alone left the
#     ENUMERATION at three states, so a run already waiting at snapshot time was
#     never enumerated and stayed wedged. Enumerating it lets the head-moved /
#     branch-gone predicates reap it, and, like pending, it passes held="held"
#     for the readback-confirmed force-cancel path.
#   requested   — the pre-queue transient and the other gate-approval holding
#     state; enumerated for the same reason and with the same held handling.
# waiting/requested runs on the CURRENT head are never cancelled: cur_sha still equals run_sha, so neither
# superseded predicate fires (same supersede-safety as in_progress) — a
# legitimately-gated current-head run is left untouched. These are canonical
# asset bytes deployed to ANY consumer, so the enumeration must not bake in "this
# repo has no approval gates": the two extra status filters are valid Actions
# run-status values, empty probes on repos without gates and load-bearing on
# repos with them.
#
# Two orphan predicates, one abandonment oracle: a run whose head BRANCH is gone
# (HTTP 404) and a run on a still-current head whose every PR is CLOSED (a PR
# closed without a merge keeps its branch, so neither superseded predicate sees
# it; this is the off-pool backstop for medium-defer-watchdog.yml, which queues on
# the same starved pool as the runs it should cancel). Before either cancels,
# janitor_sweep1_orphan_gate asks whether the row is an explicit rerun that is
# still moving, and spares it (see the oracle's header above).
sweep1_rows=""
for sweep1_status in queued in_progress pending waiting requested; do
  if ! rows="$(gh api "repos/${REPO}/actions/runs?status=${sweep1_status}&per_page=100" --paginate \
      --jq '.workflow_runs[] | select((((.path // "") | split("@")[0]) == ".github/workflows/ci.yml") and .event=="pull_request") | if ((.head_sha | type)=="string" and (.head_sha | test("^[0-9a-fA-F]{40}$")) and (.head_branch | type)=="string" and (.head_branch | length)>0 and (.head_repository.full_name | type)=="string") then "\(.id) \(.head_sha) \(.head_branch) \(.status) \(.head_repository.full_name) \(.run_attempt // "MISSING") \(.run_started_at // "MISSING") \([.pull_requests[]?.number | tostring] | join(",") | if . == "" then "-" else . end) \(.display_title // "")" else error("malformed live CI run identity for id=\(.id)") end' 2>"${probe_err}")"; then
    echo "ci-janitor: ${sweep1_status}-runs probe $(janitor_probe_outcome "$(cat "${probe_err}")") for ${REPO}: $(tr '\n' ' ' < "${probe_err}") — no ${sweep1_status} run is swept this tick; the other statuses and the later sweeps still run" >&2
    janitor_contain_probe_fault superseded "${sweep1_status}-runs listing" "$(cat "${probe_err}")"
    continue
  fi
  sweep1_rows+="${rows}"$'\n'
done
# The three status probes above are separate snapshots taken at slightly
# different instants, so a run that transitions queued -> in_progress -> pending
# between them appears in more than one snapshot with the SAME id. Deduplicate
# by run id (column 1) BEFORE the cancel loop: re-cancelling one run inside a
# single tick would double-count reaped, or turn the benign already-cancelled
# race into a fatal cancel-failure (the plain cancel POST 409s while the
# re-fetch still reads a live state).
#
# Keep the LAST observation per id, not the first. The snapshots are appended in
# status order queued -> in_progress -> pending, so the last snapshot a run
# appears in carries its MOST-ADVANCED (most-informative) status. This matters
# because held="held" is set below only for a gate-held status (of the enumerated
# statuses, that is "pending"): a run first seen queued and later seen pending is
# HELD by its concurrency group, and
# a held run can silently no-op a plain cancel POST (2026-07-16 #4805). Keeping
# the FIRST (queued) row would drop held, take the readback-free cancel path,
# and over-count reaped even though the held run stayed live; keeping the LAST
# (pending) row preserves held and routes it to the readback-confirmed
# force-cancel path. The awk keeps first-appearance ORDER for deterministic
# output while substituting the last-seen VALUE. The per-tick
# janitor_cancelled_ids cross-sweep guard stays intact — this only collapses the
# intra-sweep dupes.
sweep1_rows="$(printf '%s' "${sweep1_rows}" | awk 'NF { if (!($1 in seen)) ord[++n]=$1; seen[$1]=$0 } END { for (i=1;i<=n;i++) print seen[ord[i]] }')"
