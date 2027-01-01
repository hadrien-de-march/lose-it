# shellcheck shell=bash
# ci-janitor-sweeps.sh part: the rerun preflight and final checks, and the rerun plan's workflow fetch (size cap, #1489).
# Sourced by ci-janitor-sweeps.sh right after ci-janitor-sweeps-rerun.sh; it runs in that shell. Not executable on its own.

# The PR must still be open and unchanged at the head the run was picked for
# Split out of janitor_rerun_cancelled_run for the size cap (#1489) and called in place, so it runs in
# janitor_rerun_cancelled_run's scope.
_rerun_pr_unchanged() {
  if ! final_pr="$(gh api "repos/${REPO}/pulls/${pr_num}" \
      --jq '"\(.state)|\(.head.sha)|\(.head.ref | @uri)|\(.head.repo.full_name // "")|\(.updated_at)"' 2>"${probe_err}")"; then
    echo "ci-janitor: final PR/head probe FAILED for run ${run_id} (${context}): $(tr '\n' ' ' < "${probe_err}")" >&2
    exit 1
  fi
  if [[ "${final_pr}" != "open|${head_sha}|${pr_branch_uri}|${pr_head_repo}|${expected_pr_updated_at}" ]]; then
    echo "no-op: ${context} is no longer unchanged/open at ${pr_branch}/${head_sha} updated ${expected_pr_updated_at}; current PR tuple is ${final_pr}"
    { __r__rerun_pr_unchanged=1; return 0; }
  fi
  return 0
}

# Build the exact-job rerun plan from the workflow revisions the run executed; a plan with nothing to rerun
# stops here (2)
# Split out of janitor_rerun_cancelled_run for the size cap (#1489) and called in place, so it runs in
# janitor_rerun_cancelled_run's scope.
_rerun_build_plan() {
  # The plan is built BEFORE the abandonment predicates below, so those stay
  # the last reads before the POST. It needs the workflow text the run actually
  # executed: both event parents for a pull_request run, the same revisions
  # sweep 4 reads its stale line from.
  if ! revisions="$(resolve_run_workflow_revisions "${run_id}" "${event}" "${actual_sha}" "${display_title}")"; then
    echo "ci-janitor: run ${run_id} (${context}) does not name the workflow revision(s) it executed — no exact-job rerun can be planned; nothing rerun" >&2
    exit 1
  fi
  if ! plan="$(janitor_exact_job_plan "${run_id}" "${run_workflow_path}" "${revisions}")"; then
    echo "ci-janitor: the exact-job rerun plan for run ${run_id} (${context}) could not be built (see above); nothing rerun" >&2
    exit 1
  fi
  if ! janitor_plan_is_actionable "${run_id}" "${context}" "${plan}"; then
    { __r__rerun_build_plan=2; return 0; }
  fi
  return 0
}

# No new exact-head run and no live branch run may have appeared since the run was picked
# Split out of janitor_rerun_cancelled_run for the size cap (#1489) and called in place, so it runs in
# janitor_rerun_cancelled_run's scope.
_rerun_head_still_quiet() {
  # Repeat every abandonment predicate inside the helper. These are the final
  # read operations before POSTing the rerun, narrowing the push/event race to
  # the unavoidable single request boundary. A moved head, newly-attached run,
  # or branch-inflight run always wins and leaves the cancelled run untouched.
  if ! final_count="$(count_non_cancelled_exact_head_ci_runs "${head_sha}" "${pr_num}" "${pr_branch}" "${pr_head_repo}" 2>"${probe_err}")"; then
    echo "ci-janitor: final exact-head run probe FAILED for run ${run_id} (${context}): $(tr '\n' ' ' < "${probe_err}")" >&2
    exit 1
  fi
  if [[ ! "${final_count}" =~ ^[0-9]+$ ]]; then
    printf 'ci-janitor: FATAL: malformed final exact-head run count %q for run %s (%s)\n' \
      "${final_count}" "${run_id}" "${context}" >&2
    exit 1
  fi
  if [[ "${final_count}" -gt 0 ]]; then
    echo "no-op: ${context} now has ${final_count} non-cancelled exact-head CI run(s); a new run beat this rerun"
    { __r__rerun_head_still_quiet=1; return 0; }
  fi
  _rerun_branch_still_quiet
  [[ -z "$__r__rerun_head_still_quiet" ]] || return 0
  return 0
}

# No live CI run may have appeared on the PR branch since the run was picked
# Split out of _rerun_head_still_quiet for the size cap (#1489) and called in place, so it runs in
# _rerun_head_still_quiet's scope.
_rerun_branch_still_quiet() {
  if ! final_inflight="$(count_inflight_branch_ci_runs "${pr_branch}" "${pr_num}" "${head_sha}" "${pr_head_repo}" 2>"${probe_err}")"; then
    echo "ci-janitor: final branch-inflight probe FAILED for run ${run_id} (${context}): $(tr '\n' ' ' < "${probe_err}")" >&2
    exit 1
  fi
  if [[ ! "${final_inflight}" =~ ^[0-9]+$ ]]; then
    printf 'ci-janitor: FATAL: malformed final branch-inflight count %q for run %s (%s)\n' \
      "${final_inflight}" "${run_id}" "${context}" >&2
    exit 1
  fi
  if [[ "${final_inflight}" -gt 0 ]]; then
    echo "no-op: ${context} now has ${final_inflight} live branch CI run(s); a new run beat this rerun"
    { __r__rerun_head_still_quiet=1; return 0; }
  fi
  return 0
}

# Re-read the run and refuse unless it is still this PR's cancelled ci.yml run on the expected head and
# attempt
# Split out of janitor_rerun_cancelled_run for the size cap (#1489) and called in place, so it runs in
# janitor_rerun_cancelled_run's scope.
_rerun_preflight() {
  if ! before="$(gh api "repos/${REPO}/actions/runs/${run_id}" \
      --jq '"\(.path // "")|\(.event)|\(.head_sha)|\((.head_branch // "") | @uri)|\(.head_repository.full_name // "")|\([.pull_requests[]?.number | tostring] | join(","))|\(.status)|\(.conclusion // "null")|\(.run_attempt // 1)|\(.run_started_at // "")|\(.display_title // "")"' 2>"${probe_err}")"; then
    echo "ci-janitor: rerun preflight FAILED for run ${run_id} (${context}): $(tr '\n' ' ' < "${probe_err}")" >&2
    exit 1
  fi
  # display_title is LAST: `read` hands the final variable the whole remainder,
  # so a title that itself contains the delimiter cannot shift another field.
  IFS='|' read -r run_workflow_path event actual_sha actual_branch actual_head_repo pull_numbers status conclusion actual_attempt attempt_started display_title <<< "${before}"
  if [[ ",${pull_numbers}," == *",${pr_num},"* ]]; then
    run_pr_matches="1"
  elif [[ -z "${pull_numbers}" ]] && repository_names_equal "${actual_head_repo}" "${pr_head_repo}"; then
    # Fork-origin workflow runs can legitimately omit pull_requests. Bind that
    # privacy-redacted row to the caller's live PR via exact head SHA, branch,
    # and head-repository identity instead of treating it as nonexistent.
    run_pr_matches="1"
  fi
  if [[ "${run_workflow_path%%@*}" != ".github/workflows/ci.yml" || "${event}" != "pull_request" || \
        "${actual_sha}" != "${head_sha}" || "${actual_branch}" != "${pr_branch_uri}" || \
        -z "${run_pr_matches}" ]]; then
    echo "ci-janitor: FATAL: refusing rerun ${run_id} (${context}); expected .github/workflows/ci.yml/pull_request/PR#${pr_num}/${pr_head_repo}:${pr_branch}/${head_sha}, got ${run_workflow_path}/${event}/PRs[${pull_numbers}]/${actual_head_repo}:${actual_branch}/${actual_sha}" >&2
    exit 1
  fi
  if [[ "${actual_attempt}" != "${expected_attempt}" || "${status}" != "completed" || "${conclusion}" != "cancelled" ]]; then
    echo "no-op: run ${run_id} (${context}) is now attempt=${actual_attempt} status=${status} conclusion=${conclusion}; concurrent janitor layer already acted"
    { __r__rerun_preflight=1; return 0; }
  fi
  return 0
}

# Fetch each workflow revision the run executed into a temp file the plan oracle reads
# Split out of janitor_exact_job_plan for the size cap (#1489) and called in place, so it runs in
# janitor_exact_job_plan's scope.
_plan_fetch_revisions() {
  for revision in ${revisions}; do
    if ! file="$(mktemp)"; then
      rc=1
      break
    fi
    files+=("${file}")
    args+=(--workflow "${file}")
    janitor_fetch_workflow_revision "${workflow_path}" "${revision}" "${file}" || { rc=1; break; }
  done
  return 0
}

# janitor_attempt_may_be_replaced <run_id> <attempt_started> <context>
# — 0 when the run's CURRENT attempt may be replaced by a rerun; 1 when it is held
#   this tick, said on stdout. GitHub reads a run `completed`/`cancelled` as soon as
#   the cancel is accepted, while its self-hosted jobs may still execute, so the run
#   summary _rerun_preflight checked does not prove that nothing runs. Held while
#   any job of the latest attempt is not `completed`, and until the attempt is
#   CI_JANITOR_RERUN_ATTEMPT_GRACE_SECONDS old, counted from <attempt_started>
#   (`run_started_at`, which a rerun resets; `created_at` keeps the first attempt's).
#   An unreadable job listing, start time or oracle is fatal like the other rerun
#   probes: janitor_guarded ends this rerun, records it and goes on to the next head.
janitor_attempt_may_be_replaced() {
  local run_id="$1" attempt_started="$2" context="$3" grace jobs token
  grace="$(positive_int_or_default CI_JANITOR_RERUN_ATTEMPT_GRACE_SECONDS \
    "${CI_JANITOR_RERUN_ATTEMPT_GRACE_SECONDS:-600}" 600 18)"
  if ! jobs="$(gh_api_slurp_jq "${probe_err}" '[.[].jobs[] | {status}]' \
      "repos/${REPO}/actions/runs/${run_id}/jobs?per_page=100")"; then
    echo "ci-janitor: live-job probe FAILED for run ${run_id} (${context}): $(tr '\n' ' ' < "${probe_err}") — not rerunning an attempt this tick cannot see" >&2
    exit 1
  fi
  if ! token="$(jq -c --arg started "${attempt_started}" '{run: {run_started_at: $started}, jobs: .}' <<< "${jobs}" \
      | python3 "${SWEEPS_DIR}/ci_janitor_attempt.py" --grace-seconds "${grace}")"; then
    echo "ci-janitor: the attempt oracle FAILED for run ${run_id} (${context}) (its diagnostic is above) — not rerunning" >&2
    exit 1
  fi
  case "${token%%|*}" in
    ready) return 0 ;;
    hold)
      echo "hold: NOT rerunning run ${run_id} (${context}) — ${token#*|}"
      return 1 ;;
  esac
  echo "ci-janitor: cannot tell whether the current attempt of run ${run_id} (${context}) is still live: ${token#*|} — not rerunning" >&2
  exit 1
}
