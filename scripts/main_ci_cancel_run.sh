#!/usr/bin/env bash
# main_ci_cancel_run.sh — cancel ONE superseded Main CI run and PROVE it settled.
#
# Usage: main_ci_cancel_run.sh <owner/repo> <run_id> <expected_status> \
#          <expected_attempt> <expected_did_start> [<superseder_run_id>]
#   The trailing arguments are the decision-time preconditions
#   main_ci_supersede.py prints under --include-status, passed verbatim to
#   main_ci_supersede_still_valid.sh.
#
# WHY: measured 2026-09-28, `POST /actions/runs/<id>/cancel` answered success on
# about 30 QUEUED Main CI dispatch runs that then stayed queued for hours (one
# 8 h after the cancel), while `POST .../force-cancel` settled each one to
# completed/cancelled within ~20 s. A plain cancel therefore reports success
# and changes nothing. This helper cancels, re-reads the status, and falls back
# to force-cancel when the run is still live, logging every step on stdout.
#
# BOTH mutations are preceded by the SAME eligibility check
# (main_ci_supersede_still_valid.sh). The poll between them takes seconds, long
# enough for a queued free-reap candidate to absorb the plain cancel and then
# start; force-cancelling it would spend a preemption the K budget never
# authorised (review HIGH on hstack#2289 07941090d).
#
# Exit 0: the run is completed (cancelled by us, or already terminal).
# Exit 1: the run is still live after force-cancel, or a call failed; the reason
#         is on stderr.
# Exit 3: the run is no longer eligible (it started, changed attempt, or its
#         superseder ended without a verdict); the reason is on stdout, and no
#         further cancel was sent.
# Exit 4: the eligibility probe failed; the reason is on stderr, and no
#         further cancel was sent.
#
# MAIN_CI_CANCEL_SETTLE_POLLS / MAIN_CI_CANCEL_SETTLE_SECONDS bound each wait
# (default 4 polls x 5 s).
set -euo pipefail

if [[ $# -ne 5 && $# -ne 6 ]]; then
  echo "main_ci_cancel_run: expected <owner/repo> <run_id> <status> <attempt> <did_start> [<superseder>], got $# argument(s)" >&2
  exit 1
fi
REPO="$1" RUN_ID="$2"
PRECONDITIONS=("${@:3}")
POLLS="${MAIN_CI_CANCEL_SETTLE_POLLS:-4}"
PAUSE="${MAIN_CI_CANCEL_SETTLE_SECONDS:-5}"
STILL_VALID="$(dirname "${BASH_SOURCE[0]}")/main_ci_supersede_still_valid.sh"
err="$(mktemp)"
trap 'rm -f "${err}"' EXIT

# still_eligible <mutation> — 0 while the decision's preconditions hold, 3 once
# they no longer do, 4 when the probe failed (this helper's exit codes).
still_eligible() {
  local why rc=0
  why="$(bash "${STILL_VALID}" "${REPO}" "${RUN_ID}" "${PRECONDITIONS[@]}")" || rc=$?
  case "${rc}" in
    0) return 0 ;;
    1) echo "  run ${RUN_ID} is no longer eligible; NOT sending the ${1}: ${why}"
       return 3 ;;
    *) echo "main_ci_cancel_run: eligibility probe for run ${RUN_ID} failed (exit ${rc}); NOT sending the ${1}" >&2
       return 4 ;;
  esac
}

run_status() {
  gh api "repos/${REPO}/actions/runs/${RUN_ID}" --jq .status 2>"${err}"
}

# settled — 0 once the run reads completed within the poll budget.
settled() {
  local status i
  for ((i = 0; i < POLLS; i++)); do
    if ! status="$(run_status)"; then
      echo "main_ci_cancel_run: status readback for run ${RUN_ID} failed: $(tr '\n' ' ' < "${err}")" >&2
      return 2
    fi
    echo "  run ${RUN_ID} status after ${1}: ${status}"
    [[ "${status}" == "completed" ]] && return 0
    sleep "${PAUSE}"
  done
  return 1
}

rc=0
still_eligible "cancel" || rc=$?
[[ "${rc}" -eq 0 ]] || exit "${rc}"
if gh api -X POST "repos/${REPO}/actions/runs/${RUN_ID}/cancel" >/dev/null 2>"${err}"; then
  echo "  cancel requested for run ${RUN_ID}"
else
  echo "  cancel request for run ${RUN_ID} refused: $(tr '\n' ' ' < "${err}")"
fi
settled "cancel" || rc=$?
[[ "${rc}" -eq 0 ]] && exit 0
[[ "${rc}" -eq 2 ]] && exit 1

echo "  run ${RUN_ID} is still live after a plain cancel; re-checking eligibility before force-cancelling"
rc=0
still_eligible "force-cancel" || rc=$?
[[ "${rc}" -eq 0 ]] || exit "${rc}"
if ! gh api -X POST "repos/${REPO}/actions/runs/${RUN_ID}/force-cancel" >/dev/null 2>"${err}"; then
  echo "main_ci_cancel_run: force-cancel for run ${RUN_ID} failed: $(tr '\n' ' ' < "${err}")" >&2
  exit 1
fi
rc=0
settled "force-cancel" || rc=$?
if [[ "${rc}" -ne 0 ]]; then
  echo "main_ci_cancel_run: run ${RUN_ID} is still live after force-cancel" >&2
  exit 1
fi
