#!/usr/bin/env bash
# main_ci_supersede_still_valid.sh — re-read ONE Main CI run immediately before
# the supersede canceller cancels it, and say whether the decision still holds.
#
# Usage: main_ci_supersede_still_valid.sh <owner/repo> <run_id> <expected_status> \
#          <expected_attempt> <expected_did_start> [<superseder_run_id>]
#   The status/attempt/did_start are the decision-time preconditions
#   main_ci_supersede.py prints under --include-status; a dispatch candidate
#   also carries the run that supersedes it (the last column there).
#   did_start is true, false, or cancelled: a run that was cancelled before and
#   only holds its waiting line, which is proven again here.
#
# Exit 0: still valid, cancel it.
# Exit 1: STALE — the run changed since the decision (status, attempt, a
#         free-reap candidate that has since occupied a runner, or a cancelled
#         run one of whose jobs runs again), or its
#         superseder ended without a verdict (cancelled, timed out, ...), so
#         nothing would verify the ancestor any more; the reason is on stdout. Cancelling it would spend a preemption the K bound never
#         authorised (hstack#2289: a queued ancestor nominated as
#         a free reap that starts before the cancel call).
# Exit 2: a probe failed; the reason is on stderr. The caller must NOT cancel.
#
# The same three checks ci-janitor-sweeps.sh sweep 3 makes at its mutation
# boundary; that caller exits the tick on a mismatch, this one skips the run
# (the workflow is the best-effort layer and the janitor retries).
set -euo pipefail

if [[ $# -ne 5 && $# -ne 6 ]]; then
  echo "main_ci_supersede_still_valid: expected <repo> <run_id> <status> <attempt> <did_start> [<superseder>], got $# argument(s)" >&2
  exit 2
fi
REPO="$1" RUN_ID="$2" EXPECTED_STATUS="$3" EXPECTED_ATTEMPT="$4" EXPECTED_DID_START="$5" SUPERSEDER="${6:-}"
err="$(mktemp)"
trap 'rm -f "${err}"' EXIT

if ! live="$(gh api "repos/${REPO}/actions/runs/${RUN_ID}" \
    --jq '[.status, ((.run_attempt // 1) | tostring)] | @tsv' 2>"${err}")"; then
  echo "main_ci_supersede_still_valid: run ${RUN_ID} readback failed: $(tr '\n' ' ' < "${err}")" >&2
  exit 2
fi
IFS=$'\t' read -r live_status live_attempt <<< "${live}"

if [[ "${live_attempt}" != "${EXPECTED_ATTEMPT}" ]]; then
  echo "stale: run ${RUN_ID} attempt changed from ${EXPECTED_ATTEMPT} to ${live_attempt}"
  exit 1
fi
if [[ "${live_status}" != "${EXPECTED_STATUS}" ]]; then
  echo "stale: run ${RUN_ID} status changed from ${EXPECTED_STATUS} to ${live_status}"
  exit 1
fi
# A run that was cancelled before is ended only while GitHub still says so and
# none of its jobs runs (main_ci_run_cancelled.py, the proof of the decision).
if [[ "${EXPECTED_DID_START}" == "cancelled" ]]; then
  if ! cancelled="$(python3 "$(dirname "${BASH_SOURCE[0]}")/main_ci_run_cancelled.py" "${REPO}" "${RUN_ID}" 2>"${err}")"; then
    echo "main_ci_supersede_still_valid: run ${RUN_ID} cancelled probe failed: $(tr '\n' ' ' < "${err}")" >&2
    exit 2
  fi
  if [[ "${cancelled}" != "1" ]]; then
    echo "stale: run ${RUN_ID} is no longer a cancelled run whose last jobs only wait for a machine"
    exit 1
  fi
fi
# A free reap (did_start=false) can start a job and return to a gate-held
# pre-start state with status and attempt unchanged; only the jobs API proves
# it stayed free (same query as main_ci_supersede_runs.sh). EVERY page is read
# (--paginate --slurp, then jq: real gh refuses --slurp with --jq): a started
# job on page 2 must refuse the cancel as surely as one on page 1, and a failed
# later page is a failed probe, never "no job started".
#
# A free reap is did_start=false AND a pre-start status, exactly decide()'s
# classification (main_ci_supersede.py) and sweep 3's inline check. did_start
# alone is not enough: an in_progress run that started in the second it was
# created reads did_start=false (run_started_at == created_at), yet decide()
# budgets it against K. Probing it here found its started job and refused it as
# stale on every retry (hstack#2289 13063b66d).
free_reap=0
if [[ "${EXPECTED_DID_START}" == "false" ]]; then
  case "${EXPECTED_STATUS}" in
    queued|pending|waiting|requested) free_reap=1 ;;
  esac
fi
if [[ "${free_reap}" -eq 1 ]]; then
  if ! pages="$(gh api "repos/${REPO}/actions/runs/${RUN_ID}/jobs?filter=all&per_page=100" \
      --paginate --slurp 2>"${err}")" \
    || ! started="$(jq '[.[].jobs[] | select(.started_at != null and ((has("runner_id") | not) or (.runner_id // 0) > 0))] | length' <<< "${pages}" 2>>"${err}")"; then
    echo "main_ci_supersede_still_valid: run ${RUN_ID} jobs probe failed: $(tr '\n' ' ' < "${err}")" >&2
    exit 2
  fi
  if [[ "${started}" != "0" ]]; then
    echo "stale: run ${RUN_ID} was a free reap but ${started} job(s) have started since the decision"
    exit 1
  fi
fi
# The superseder must still be able to give the verdict that discharges this
# run: live, or completed with a verdict (success/failure). Anything else --
# cancelled, timed_out, skipped, a null conclusion -- verifies nothing.
if [[ -n "${SUPERSEDER}" ]]; then
  if ! sup="$(gh api "repos/${REPO}/actions/runs/${SUPERSEDER}" \
      --jq '[.status, (.conclusion // "none")] | @tsv' 2>"${err}")"; then
    echo "main_ci_supersede_still_valid: superseder run ${SUPERSEDER} readback failed: $(tr '\n' ' ' < "${err}")" >&2
    exit 2
  fi
  IFS=$'\t' read -r sup_status sup_conclusion <<< "${sup}"
  if [[ "${sup_status}" == "completed" && "${sup_conclusion}" != "success" && "${sup_conclusion}" != "failure" ]]; then
    echo "stale: run ${RUN_ID}'s superseder ${SUPERSEDER} ended ${sup_conclusion} without a verdict"
    exit 1
  fi
fi
exit 0
