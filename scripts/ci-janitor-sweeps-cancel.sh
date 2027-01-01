# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 2 of 15: cancelling a run, the held-run refresh and the sweep-1 abandonment oracle.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

# janitor_cancel_run <run_id> <context> [held] [run_facts] — cancel a workflow run,
# tolerating the two-layer race. Returns 0 when the run was ended by US
# (caller counts it), 1 when the run had ALREADY finished or the failure is
# tolerated (benign race / GitHub phantom — logged, caller must NOT count it),
# 4 when GitHub refused cancel and force-cancel of an old queued run (_force_cancel_listed).
# Any other failure exits 1 LOUD, with the context naming the sweep, run, and
# heads involved (#4437: never count an unconfirmed cancel; never hide a real
# cancel failure).
#
# held="held": the run was observed in a concurrency-/gate-HELD state
# (pending, waiting, or requested — all three accept-then-no-op a plain cancel).
# GitHub ACCEPTS a plain cancel POST for a held run and can silently NO-OP it —
# the run stays held and its concurrency-group slot stays wedged (observed
# 2026-07-16, #4805→#4890: a held superseded run survived its "successful"
# cancel and pinned the group). For held rows an accepted POST is therefore NOT
# proof: confirm the completed readback and escalate to force-cancel while the
# run is still live.
janitor_cancel_run() {
  local run_id="$1" context="$2" held="${3:-}" run_facts="${4:-}"
  local cancel_err run_state
  if [[ -n "${DRY_RUN}" ]]; then
    echo "DRY-RUN: would cancel run ${run_id} (${context})"
    return 0
  fi
  cancel_err="$(mktemp)"
  local __r__cancel_accepted=''
  _cancel_accepted
  [[ -z "$__r__cancel_accepted" ]] || return "$__r__cancel_accepted"
  # Cancel failed. Distinguish the benign race (run already finished — the
  # other janitor layer, or the run itself, got there first) from a REAL
  # failure (auth, rate limit, stale id) by re-fetching the run's status.
  if ! run_state="$(gh api "repos/${REPO}/actions/runs/${run_id}" \
      --jq '"\(.status) \(.conclusion // "null")"' 2>>"${cancel_err}")"; then
    echo "ci-janitor: cancel FAILED for run ${run_id} (${context}) and the post-failure status re-fetch ALSO failed: $(tr '\n' ' ' < "${cancel_err}")" >&2
    rm -f "${cancel_err}"
    exit 1
  fi
  local __r__cancel_run_over=''
  _cancel_run_over
  [[ -z "$__r__cancel_run_over" ]] || return "$__r__cancel_run_over"
  local __r__cancel_phantom_escalate=''
  _cancel_phantom_escalate
  [[ -z "$__r__cancel_phantom_escalate" ]] || return "$__r__cancel_phantom_escalate"
  echo "ci-janitor: cancel FAILED for run ${run_id} (${context}) and the run is still '${run_state}': $(tr '\n' ' ' < "${cancel_err}")" >&2
  rm -f "${cancel_err}"
  exit 1
}



# janitor_refresh_held — re-read run ${run_id}'s CURRENT status immediately
# before a sweep-1 cancel and re-derive whether it is concurrency-HELD, closing
# the TOCTOU between sweep-1's status snapshot and the cancel POST. The three
# status probes and the per-row branch probe all read state from earlier
# instants; a run seen queued/in_progress (held="") that transitioned into a
# gate-HELD state by cancel time would otherwise keep the stale held="", take the
# readback-FREE plain cancel path, and be counted reaped while its accepted POST
# silently no-ops and the run keeps its slot (2026-07-16 #4805). This is a FRESH
# readback, so the current status can be ANY live state — including waiting or
# requested, which sweep-1's snapshot enumeration never yields but a run can
# transition into after the snapshot (e.g. an in_progress run whose next job hits
# an environment approval gate goes 'waiting'). ALL THREE gate-held states
# (pending/waiting/requested) accept-then-no-op a plain cancel, so match the same
# predicate sweep-3 uses (main_held). This only ever UPGRADES held (never
# downgrades), so a false positive is harmless — it just routes to the
# readback-confirmed force-cancel path. Reads globals run_id/held/REPO/probe_err;
# sets held. A status re-read FAILURE is FATAL — probe failures are fatal
# everywhere in this script and a reaping decision on an unknown live state is
# never safe.
janitor_refresh_held() {
  local fresh_status
  if ! fresh_status="$(gh api "repos/${REPO}/actions/runs/${run_id}" \
      --jq .status 2>"${probe_err}")"; then
    echo "ci-janitor: sweep-1 could not re-read status for run ${run_id} before cancel: $(tr '\n' ' ' < "${probe_err}")" >&2
    exit 1
  fi
  [[ "${fresh_status}" =~ ^(pending|waiting|requested)$ ]] && held="held"
  return 0
}

# janitor_reconfirm_branch_stale — the SECOND half of sweep-1's final pre-cancel
# guard (janitor_refresh_held above is the first). janitor_refresh_held only
# revalidates the run STATUS; it never re-reads the BRANCH, so a run judged
# stale can silently become CURRENT AGAIN between the earlier per-row branch
# probe and the cancel POST while status stays live. Immediately before the
# cancel this guard RE-READS the branch to confirm the row is STILL the stale
# target it was judged, closing two windows the status-only refresh misses:
#   * head-moved rows: the branch is force-pushed BACK to run_sha after the
#     moved-head check, so run_sha is the live tip again.
#   * orphaned (404) rows: the branch is RE-CREATED at run_sha after the 404,
#     so the once-deleted branch now points exactly at run_sha.
# In BOTH cases the following cancel would kill a run that is CURRENT again.
# Re-GET repos/${run_branch_repo}/branches/${run_branch_uri}:
#   * commit sha == run_sha  -> the branch points at run_sha again -> ABORT the
#     cancel (log loud, return 1); the caller skips the row. A caught race is
#     NOT a fault, so it does not count probe_indeterminate.
#   * commit sha != run_sha  -> still superseded (moved head) or orphaned (an
#     orphaned run head is never the branch tip) -> return 0 (proceed).
#   * HTTP 404 (branch gone)  -> still orphaned. Branch-API access was already
#     proven for this row (a successful earlier read on the moved-head path, or
#     verify_branch_api_access on the orphan path), so a 404 now is a genuine
#     branch-absent, not auth masking -> return 0 (proceed).
#   * malformed SHA / any OTHER probe failure -> INDETERMINATE; a transient
#     auth/rate-limit/network error or null-like body must never authorize a
#     cancel on unknown live state -> count probe_indeterminate, return 1 (fail
#     closed, skip the row). Mirrors the first branch probe taxonomy exactly.
# Sets branch_still_gone=1 when this last look was a 404, else empties it.
# Reads globals run_id/run_sha/run_branch_repo/run_branch_uri/run_branch/
# run_status/run_head_repo/REPO/probe_err; may bump probe_indeterminate.
janitor_reconfirm_branch_stale() {
  local reconfirm_sha
  branch_still_gone=""
  if ! reconfirm_sha="$(gh api "repos/${run_branch_repo}/branches/${run_branch_uri}" --jq .commit.sha 2>"${probe_err}")"; then
    if grep -q "HTTP 404" "${probe_err}"; then
      branch_still_gone=1
      return 0
    fi
    printf 'ci-janitor: sweep-1 pre-cancel branch re-probe FAILED for run %s (branch %s:%s, %s) — NOT a proven 404, so the cancel is SKIPPED (a transient auth/rate-limit/network error must never authorize cancelling a possibly-current run); gh diagnostic: %s\n' \
      "${run_id}" "${run_head_repo}" "${run_branch}" "${run_status}" "$(tr '\n' ' ' < "${probe_err}")" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    return 1
  fi
  if [[ ! "${reconfirm_sha}" =~ ^[0-9a-fA-F]{40}$ ]]; then
    printf 'ci-janitor: sweep-1 pre-cancel branch re-probe returned malformed commit SHA %q for run %s (branch %s:%s, %s) — branch state indeterminate, cancel SKIPPED\n' \
      "${reconfirm_sha}" "${run_id}" "${run_head_repo}" "${run_branch}" "${run_status}" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    return 1
  fi
  if [[ "${reconfirm_sha}" == "${run_sha}" ]]; then
    printf 'skip: sweep-1 run %s (%s) branch %s:%s points at %s again (recreated or force-pushed back since it was judged stale) — the run is CURRENT again; NOT cancelling\n' \
      "${run_id}" "${run_status}" "${run_head_repo}" "${run_branch}" "${run_sha:0:9}" >&2
    return 1
  fi
  return 0
}

# ── Sweep-1 abandonment oracle (ported from the QTP donor, its issue #7063) ──
#
# "Head branch 404" and "every PR closed" are correct orphan tests for a run
# NOBODY asked for, and wrong ones for the documented recovery path. The
# retry rule requires a needed retry to rerun ONLY the existing exact job
# (`gh run rerun --job <job-id>`), and GitHub deletes a head branch
# when its PR merges. So every sanctioned post-merge rerun is branchless (and
# PR-closed) by construction, and a sweep that reaps on those predicates alone
# kills it. Measured on the donor (run 32158773194, 2026-08-18): the rerun
# started attempt 2 at 22:13:51Z, the host tick cancelled it 54s later as an
# orphan, and its job died 82s after starting with no assertion failed.
#
# The distinguishing evidence is the ATTEMPT, not the run. A rerun bumps
# `run_attempt` and resets `run_started_at`; `created_at` keeps naming the
# original creation. Hence:
#   * attempt 1                -> reap. Nobody re-requested it.
#   * attempt >= 2, MOVING     -> grace. Someone restarted it and it progresses.
#   * attempt >= 2, IDLE past  -> reap. The grace is BOUNDED, which keeps orphan
#     the stale line              cleanup intact: nothing else reaps a
#                                 branchless attempt stuck `queued` (sweep 4
#                                 only sees in_progress jobs).
# The stale line is the SAME one sweep 4 uses (derive_run_job_stale_seconds:
# the run's own workflow revisions' largest timeout-minutes plus the margin),
# because both rest on one proof: a job cap is enforced by the runner, so an
# attempt that has not moved for longer than any job may run is dead.
#
# A PRE-MERGE retry is reaped at once (ported from the reference consumer, its #15352,
# 2026-10-19). `run_attempt >= 2` alone cannot tell a deliberate post-merge
# rerun from one an agent or sweep 2 submitted on the PR head BEFORE it merged:
# the Actions API records no requester. The order can be proven instead: the
# attempt start against the exact-head PR merge instant, both read from the
# API by ci_janitor_post_merge.py. Proven pre-merge -> reap. Proven post-merge
# -> the bounded idle grace below. Not proven (no single exact-head PR, a PR
# closed unmerged, an equal-second stamp, a read fault) -> never the early reap;
# and on a DELETED branch no stale-line reap either: past that line the run is
# kept, and the tick is red so that a person looks at it.

#: The workflow sweep 1 enumerates (its listing's `.path` filter names it too).
JANITOR_SWEEP1_WORKFLOW_PATH=".github/workflows/ci.yml"
# janitor_attempt_jobs_epoch <run_id>
# — echo the newest job start/completion epoch in the run's CURRENT attempt, or
#   echo a diagnostic and return 1. `/runs/<id>/jobs` returns the latest
#   attempt only, which is the scope wanted. EVERY page is read (the slurp is
#   aggregated after the fact, see gh_api_slurp_jq): a run can carry more than
#   100 jobs, and activity on a later page is exactly the evidence that keeps a
#   live rerun alive. A failure on any page fails the whole probe.
#   MAX over BOTH timestamps: a skipped job can carry a `completed_at` from the
#   PREVIOUS attempt (measured on the donor, run 32158773194 attempt 2).
janitor_attempt_jobs_epoch() {
  local run_id="$1" jobs_epoch jobs_err
  jobs_err="$(mktemp)"
  if ! jobs_epoch="$(gh_api_slurp_jq "${jobs_err}" \
      '[.[].jobs[] | (.started_at, .completed_at) | select(. != null and . != "") | fromdateiso8601] | max // 0' \
      "repos/${REPO}/actions/runs/${run_id}/jobs?per_page=100")"; then
    printf 'attempt job-activity probe FAILED: %s' "$(tr '\n' ' ' < "${jobs_err}")"
    rm -f "${jobs_err}"
    return 1
  fi
  rm -f "${jobs_err}"
  if [[ ! "${jobs_epoch}" =~ ^[0-9]+$ ]]; then
    printf 'malformed attempt job-activity epoch %q' "${jobs_epoch}"
    return 1
  fi
  printf '%s' "${jobs_epoch}"
}

# janitor_attempt_stale_line <run_id> <run_sha> <display_title>
# — echo sweep 4's stale line for this PR run, or echo the diagnostic and
#   return 1.
janitor_attempt_stale_line() {
  local run_id="$1" run_sha="$2" display_title="$3" revisions stale_line line_err
  line_err="$(mktemp)"
  if ! revisions="$(resolve_run_workflow_revisions "${run_id}" pull_request "${run_sha}" \
      "${display_title}" 2>"${line_err}")" \
      || ! stale_line="$(derive_run_job_stale_seconds "${JANITOR_SWEEP1_WORKFLOW_PATH}" \
      "${revisions}" 2>>"${line_err}")"; then
    printf 'stale line underivable: %s' "$(tr '\n' ' ' < "${line_err}")"
    rm -f "${line_err}"
    return 1
  fi
  rm -f "${line_err}"
  printf '%s' "${stale_line}"
}

# janitor_attempt_idle_decision <attempt_epoch> <jobs_epoch> <stale_line> <run_attempt>
# — echo `grace|<idle_seconds>|<stale_line>` when the attempt's newest activity
#   (its start or any job transition, whichever is later) is within the stale
#   line, else `reap|<why>`. Always returns 0.
janitor_attempt_idle_decision() {
  local attempt_epoch="$1" jobs_epoch="$2" stale_line="$3" run_attempt="$4" newest idle
  newest="${attempt_epoch}"
  if [[ "${jobs_epoch}" -gt "${newest}" ]]; then
    newest="${jobs_epoch}"
  fi
  idle=$(( $(date +%s) - newest ))
  if [[ "${idle}" -lt "${stale_line}" ]]; then
    printf 'grace|%s|%s' "${idle}" "${stale_line}"
    return 0
  fi
  printf 'reap|attempt %s idle %ss >= %ss stale line — the rerun is abandoned too' \
    "${run_attempt}" "${idle}" "${stale_line}"
}

# janitor_merge_order <run_id> <run_attempt> <attempt_started_at> <run_sha> <run_branch>
# — echo ci_janitor_post_merge.py's `premerge|<why>`, `postmerge|<why>` or
#   `unproven|<why>`. A helper that fails or prints anything else proves
#   nothing: `unproven|`, with what it said. Always returns 0.
janitor_merge_order() {
  local order
  if ! order="$(python3 "${SWEEPS_DIR}/ci_janitor_post_merge.py" "${REPO}" "$1" "$2" "$3" "$4" "$5" \
      "${JANITOR_SWEEP1_WORKFLOW_PATH}" 2>&1)"; then
    order="unproven|the post-merge order helper failed: ${order}"
  fi
  case "${order}" in
    "premerge|"* | "postmerge|"* | "unproven|"*) ;;
    *) order="unproven|the post-merge order helper printed the unknown token ${order}" ;;
  esac
  printf '%s' "${order}" | tr '\n' ' '
}

# janitor_abandoned_run_decision <run_id> <run_sha> <run_attempt>
#   <attempt_started_at> <display_title> <run_branch> <branch_deleted|prs_closed>
# — echo `reap|<why>`, `grace|<idle_seconds>|<stale_line>` or
#   `indeterminate|<cause>` for a run already shown orphaned; the last argument
#   names what showed it. ALWAYS returns 0: the token is the decision, and the
#   sweep-1 call site is not a condition (a non-zero return would end the tick).
janitor_abandoned_run_decision() {
  local run_id="$1" run_sha="$2" run_attempt="$3" attempt_started_at="$4" display_title="$5" run_branch="$6"
  local orphan="$7" attempt_epoch order
  if [[ ! "${run_attempt}" =~ ^[1-9][0-9]*$ ]]; then
    printf 'indeterminate|unusable run_attempt %q' "${run_attempt}"
    return 0
  fi
  if [[ "${run_attempt}" -eq 1 ]]; then
    printf 'reap|attempt 1 — no rerun was ever requested for this run'
    return 0
  fi
  if ! attempt_epoch="$(utc_epoch_of "${attempt_started_at}" 2>&1)"; then
    printf 'indeterminate|unparseable attempt start: %s' "$(printf '%s' "${attempt_epoch}" | tr '\n' ' ')"
    return 0
  fi
  # Only a rerun (attempt >= 2) reaches the pre-merge proof: attempt 1 returned
  # above, so the early reap never cuts the idle rule short for it (hstack#5331).
  order="$(janitor_merge_order "${run_id}" "${run_attempt}" "${attempt_started_at}" "${run_sha}" "${run_branch}")"
  if [[ "${order}" == "premerge|"* ]]; then
    printf 'reap|pre-merge retry: %s' "${order#premerge|}"
    return 0
  fi
  printf 'ci-janitor: sweep-1 run %s attempt %s: %s; judging the attempt by its idle rule\n' \
    "${run_id}" "${run_attempt}" "${order}" >&2
  janitor_idle_orphan_decision "${run_id}" "${run_sha}" "${run_attempt}" "${attempt_epoch}" "${display_title}" \
    "${orphan}" "${order}"
}

# janitor_idle_orphan_decision <run_id> <run_sha> <run_attempt> <attempt_epoch>
#   <display_title> <branch_deleted|prs_closed> <merge_order>
# — the idle rule's token for a rerun not proven pre-merge. One reap is withheld:
#   on a deleted branch, with the order unproven, an idle rerun is
#   `indeterminate`. A moving one keeps its grace, and the next tick asks again.
janitor_idle_orphan_decision() {
  local run_id="$1" run_sha="$2" run_attempt="$3" attempt_epoch="$4" display_title="$5" orphan="$6" order="$7"
  local jobs_epoch stale_line decision
  if ! jobs_epoch="$(janitor_attempt_jobs_epoch "${run_id}")"; then
    printf 'indeterminate|%s' "${jobs_epoch}"
    return 0
  fi
  if ! stale_line="$(janitor_attempt_stale_line "${run_id}" "${run_sha}" "${display_title}")"; then
    printf 'indeterminate|%s' "${stale_line}"
    return 0
  fi
  decision="$(janitor_attempt_idle_decision "${attempt_epoch}" "${jobs_epoch}" "${stale_line}" "${run_attempt}")"
  if [[ "${orphan}" == "branch_deleted" && "${order}" == "unproven|"* && "${decision}" == "reap|"* ]]; then
    printf 'indeterminate|merge order not proven (%s); %s; kept: cancel it by hand if nobody needs it' \
      "${order#unproven|}" "${decision#reap|}"
    return 0
  fi
  printf '%s' "${decision}"
}

# janitor_sweep1_orphan_gate <why> <branch_deleted|prs_closed>
# — ask janitor_abandoned_run_decision about the CURRENT sweep-1 row (globals
#   run_id/run_sha/run_branch/run_status/run_attempt/run_attempt_started/run_title) that
#   <why> already names as orphaned. Returns 0 when it may be cancelled (and
#   sets orphan_reap_reason); returns 1 after saying why not, counting a grace
#   in rerun_grace; an undecided attempt is one skipped(indeterminate) ledger row
#   and counts in probe_indeterminate. An unknown token is FATAL.
janitor_sweep1_orphan_gate() {
  local why="$1" decision
  decision="$(janitor_abandoned_run_decision "${run_id}" "${run_sha}" "${run_attempt}" \
    "${run_attempt_started}" "${run_title}" "${run_branch}" "$2")"
  case "${decision}" in
    "reap|"*)
      orphan_reap_reason="${decision#reap|}"
      return 0
      ;;
    "grace|"*)
      local grace="${decision#grace|}"
      echo "grace: run ${run_id} (${run_status}, attempt ${run_attempt}; ${why}) is an EXPLICIT rerun whose attempt last moved ${grace%%|*}s ago (< ${grace#*|}s stale line) — the documented post-merge recovery path, not an orphan; not cancelling"
      rerun_grace=$((rerun_grace + 1))
      ;;
    "indeterminate|"*)
      printf 'ci-janitor: sweep-1 rerun-grace decision INDETERMINATE for run %s (%s, %s, attempt %q): %s — NOT cancelling; a run not proven abandoned is never cancelled\n' \
        "${run_id}" "${why}" "${run_status}" "${run_attempt}" "${decision#indeterminate|}" >&2
      janitor_record superseded skipped indeterminate
      probe_indeterminate=$((probe_indeterminate + 1))
      ;;
    *)
      printf 'ci-janitor: FATAL: janitor_abandoned_run_decision returned the unknown decision %q for run %s\n' \
        "${decision}" "${run_id}" >&2
      exit 1
      ;;
  esac
  return 1
}

# janitor_reconfirm_attempt
# — the pre-cancel half of the orphan gate. The gate decided on the LISTING's
#   attempt; an operator can start a new attempt between that listing and the
#   cancel, and that fresh rerun must never be reaped on its predecessor's
#   evidence. Re-reads the run's live `run_attempt` (globals run_id/run_attempt/
#   run_status/REPO/probe_err). Returns 0 only when it still equals the attempt
#   the gate judged. A changed attempt is skipped this tick (the next tick judges
#   the new attempt). An unreadable one is indeterminate: named, counted in
#   probe_indeterminate, never cancelled.
janitor_reconfirm_attempt() {
  local live_attempt
  if ! live_attempt="$(gh api "repos/${REPO}/actions/runs/${run_id}" --jq .run_attempt 2>"${probe_err}")" \
      || [[ ! "${live_attempt}" =~ ^[1-9][0-9]*$ ]]; then
    printf 'ci-janitor: sweep-1 pre-cancel attempt re-read FAILED for run %s (%s): %q %s — NOT cancelling; an unreadable attempt identity must never read as abandoned\n' \
      "${run_id}" "${run_status}" "${live_attempt:-}" "$(tr '\n' ' ' < "${probe_err}")" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    return 1
  fi
  if [[ "${live_attempt}" != "${run_attempt}" ]]; then
    echo "skip: sweep-1 run ${run_id} (${run_status}) moved from attempt ${run_attempt} to ${live_attempt} since it was listed — a new attempt is never reaped on the old one's evidence; the next tick judges it; NOT cancelling"
    return 1
  fi
  return 0
}

# janitor_pr_state <pr_num>
# — echo the PR's live state (`open`/`closed`; GitHub reports a merged PR as
#   closed); on a probe fault or an unknown state echo the diagnostic and
#   return 1. Read LIVE, never inferred from absence in a listing. Not memoised:
#   sweep 1 dedupes its rows by run id, so one PR normally costs one probe.
janitor_pr_state() {
  local pr="$1" state
  if ! state="$(gh api "repos/${REPO}/pulls/${pr}" --jq .state 2>&1)"; then
    printf 'PR #%s state probe failed: %s' "${pr}" "$(printf '%s' "${state}" | tr '\n' ' ')"
    return 1
  fi
  if [[ "${state}" != "open" && "${state}" != "closed" ]]; then
    printf 'PR #%s reports the unknown state %q' "${pr}" "${state}"
    return 1
  fi
  printf '%s' "${state}"
}
