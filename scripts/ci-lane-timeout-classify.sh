#!/usr/bin/env bash
# ci-lane-timeout-classify.sh — distinguish a job that hit ITS OWN
# timeout-minutes cap from a job that was cancelled some other way (a sibling
# lane's fail-fast, an operator's manual cancel, a superseding push).
#
# WHY THIS EXISTS (donor: lose-it #7400)
#
# GitHub reports every one of those outcomes identically:
# `conclusion=cancelled`, no failing step. Three same-job timeouts on QTP PR #7353
# (run 32724990915, attempts at 1h5m/1h3m/1h2m against a 60-minute cap) and the
# identical shape one notch up in main-ci.yml (run 32994240710, 75m22s against a
# 75-minute cap) each read as a mystery cancel, and every reader — including
# this issue's own six comments — had to reconstruct "was this the cap, or
# something else" from raw job timestamps by hand, every time. Nothing on the
# checks page said which.
#
# THE MECHANISM
#
# The job's FIRST step writes its own start epoch to
# $CI_LANE_START_EPOCH_FILE. This script runs from a step with `if:
# cancelled()` — it fires whenever the job's overall status is cancelled,
# whether GitHub's own timeout enforcement did it or something else cancelled
# the run. It compares elapsed wall-clock against the job's configured
# timeout-minutes (TIMEOUT_MINUTES): within CI_LANE_TIMEOUT_MARGIN_SECONDS of
# the cap means the job's OWN timeout fired; well short of it means the job was
# cancelled some other way and the real cause lives elsewhere (the
# `ci-lane-failure` status a sibling's fail-fast writes, or an operator/push
# event this script does not attempt to identify further).
#
# A genuine TIMEOUT writes a `ci-lane-timeout` commit status — a channel
# DISTINCT from `ci-lane-failure` (scripts/ci-lane-fail-fast.sh). A lane that
# failed a TEST and a lane that ran out of TIME are different facts; writing
# them to the same context would let one silently overwrite the other on a run
# where both are stamped by different lanes. `ci-lane-failure`'s ci aggregate
# clearer (ci.yml "Resolve ci-lane-failure") only clears that context; this
# script's status is left for a human/daemon reader to interpret — a stale
# `ci-lane-timeout` on an old head is a completed run's own history, and the
# NEXT run's push creates a new head with no status of its own.
#
# THIS IS THE CANCELLED-HAS-THREE-CAUSES LESSON, made mechanical. hstack's own
# audit recorded the same shape: a lane cancelled at exactly 55:00 was its
# timeout-minutes 45 plus GitHub's 10-minute dead-runner grace
# (docs/ci_optimization_audit.d/1775-quality-lane-outage.bottleneck.md), and a
# fail-fast cascade and ENOSPC read identically on the checks page.
#
# Canonicalized from lose-it scripts/ci-lane-timeout-classify.sh (QTP
# port Prompt 5). Guard test: tests/test_ci_lane_timeout_classify.py
#
# Usage: ci-lane-timeout-classify.sh <lane> [shard]
#
# Exit status: 0 when the cancel was classified (timeout or external cancel);
# 1 when it could NOT be — an unreadable or malformed start marker, or a
# non-integer TIMEOUT_MINUTES. The visible `undetermined` annotation is kept,
# the cause also goes to stderr, and the nonzero exit lets a caller detect the
# failed classification (#2260). The canonical wiring runs this under
# `if: cancelled()`, so the job is already cancelled and stays so.
set -euo pipefail

lane="${1:?ci-lane-timeout-classify.sh: missing <lane> argument}"
shard="${2:-}"

start_file="${CI_LANE_START_EPOCH_FILE:?ci-lane-timeout-classify.sh: CI_LANE_START_EPOCH_FILE is unset}"
timeout_minutes="${TIMEOUT_MINUTES:?ci-lane-timeout-classify.sh: TIMEOUT_MINUTES is unset}"
# How close to the cap counts as "the cap fired" rather than "cancelled early
# for some other reason". 90s covers step-transition and API-call overhead
# around the boundary without so wide a band that a fail-fast cancel landing
# in the job's final minute could be misread as a timeout.
margin_seconds="${CI_LANE_TIMEOUT_MARGIN_SECONDS:-90}"

what="${lane}"
[[ -n "$shard" ]] && what="${what} shard ${shard}"

# The classification could not be made: keep the visible annotation, name the
# cause on stderr, and exit 1 so the failure is not a silent success.
undetermined() {
  echo "::warning title=ci-lane-timeout undetermined::$1"
  echo "ci-lane-timeout-classify: classification FAILED: $1" >&2
  exit 1
}

if [[ ! -r "$start_file" ]]; then
  undetermined "start marker ${start_file} is unreadable — cannot classify this cancel as a timeout or an external cancel for '${what}'."
fi
start_epoch="$(tr -d '[:space:]' < "$start_file")"
if ! [[ "$start_epoch" =~ ^[0-9]+$ ]]; then
  undetermined "start marker ${start_file} does not contain an integer epoch ('${start_epoch}') — cannot classify this cancel for '${what}'."
fi
if ! [[ "$timeout_minutes" =~ ^[0-9]+$ ]]; then
  undetermined "TIMEOUT_MINUTES='${timeout_minutes}' is not an integer — cannot classify this cancel for '${what}'."
fi

now_epoch="$(date +%s)"
elapsed_seconds=$(( now_epoch - start_epoch ))
cap_seconds=$(( timeout_minutes * 60 ))
elapsed_minutes=$(( elapsed_seconds / 60 ))

if (( elapsed_seconds < cap_seconds - margin_seconds )); then
  echo "::notice title=cancel is NOT a timeout::'${what}' was cancelled after ${elapsed_minutes}m against a ${timeout_minutes}m cap — well short of the cap, so this was cancelled some other way (a sibling lane's fail-fast, an operator, or a superseding push). Check the 'ci-lane-failure' commit status and the run's other jobs for the real cause; this script does not identify it further."
  exit 0
fi

desc="TIMEOUT: ${what} ran ${elapsed_minutes}m against a ${timeout_minutes}m cap"
if (( ${#desc} > 140 )); then
  desc="${desc:0:137}..."
fi

run_url="${GITHUB_SERVER_URL:-https://github.com}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
echo "::error title=CI timed out in ${what}::'${lane}' ran ${elapsed_minutes}m against its ${timeout_minutes}m timeout-minutes cap and was cancelled by GitHub's OWN timeout enforcement — NOT a test failure and NOT an external cancel. Read docs/ci_optimization_audit.md \"Dropped during review\" before raising the cap: a capped lane has been a starved host or a stale shard-duration map far more often than a suite that outgrew its budget."

head_sha="${CI_LANE_HEAD_SHA:-}"
if [[ -z "$head_sha" ]]; then
  echo "::warning title=ci-lane-timeout not published::CI_LANE_HEAD_SHA is empty, so the timeout on '${what}' could not be stamped on the PR head. Read this run's annotations instead: ${run_url}"
elif [[ -z "${GITHUB_REPOSITORY:-}" ]]; then
  echo "::warning title=ci-lane-timeout not published::GITHUB_REPOSITORY is empty, so the timeout on '${what}' could not be stamped on ${head_sha}. Read this run's annotations instead: ${run_url}"
else
  if ! gh api "repos/${GITHUB_REPOSITORY}/statuses/${head_sha}" \
      -f state=failure \
      -f context="ci-lane-timeout" \
      -f description="$desc" \
      -f target_url="$run_url" \
      --silent; then
    echo "::warning title=ci-lane-timeout not published::Could not write the ci-lane-timeout status on ${head_sha} for '${what}'. Read this run's annotations instead: ${run_url}"
  fi
fi
