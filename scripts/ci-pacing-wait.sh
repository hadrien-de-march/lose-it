#!/usr/bin/env bash
# ci-pacing-wait.sh — pace a fix-commit push so it does not supersede an
# in-flight CI run that is SECONDS from a clean verdict.
#
# WHY THIS EXISTS
# ---------------
# Consumer CI (e.g. QTP's forked ci.yml) uses workflow-level
# `concurrency: cancel-in-progress: true` — load-bearing on the shared
# self-hosted Mac so a superseded run's docker-DB shards don't collide on
# ports (QTP #1388). A side effect: when a NEW push lands while the PRIOR
# commit's run is still finalizing, GitHub stamps that prior run `cancelled`
# at the RUN level even though every JOB had already passed — the
# "cancelled-after-pass" supersession badge. It is benign for the merge gate
# (which reads only the CURRENT head's rollup), but it produces a noisy
# check history (cancelled → cancelled → success) that operators misread as a
# broken/stuck PR, and it wastes the prior run's near-complete finalize work.
#
# The window is widened by gate-job starvation: the trivial `ci` aggregate
# queues behind the saturated heavy lanes, so a run can sit "finalizing" for
# minutes after its real work is done (QTP audit: "even the 5s ci aggregate
# queued 390s once"). A push landing in that window cancels an
# already-green-on-the-lanes run.
#
# This helper closes the COMMON case of that window: before you push a
# superseding fix commit, if the in-flight run on the current head has all its
# REQUIRED TEST LANES already terminal-OK and is only pending the cosmetic
# aggregate/coordination jobs, briefly wait (bounded) for the run to finalize
# so the prior SHA records a clean terminal verdict instead of `cancelled`.
#
# IT DOES NOT (by design):
#   * wait when the required lanes are still RUNNING — superseding a
#     mid-work run is the intended cancel-in-progress behavior; blocking the
#     push for many minutes would be worse than the cancelled badge.
#   * change any CI concurrency setting, runner, shard/worker count, or the
#     merge gate. It is a push-cadence optimization at the agent layer only.
#   * fix the saturation TAIL: under peak contention the aggregate can queue
#     longer than the timeout; the helper then gives up and lets the push
#     proceed (the prior badge is then cancelled — the documented residual
#     that only a second runner host removes).
#
# CONTRACT: fail-OPEN and bounded. ANY error, missing tool, or timeout exits 0
# so it can NEVER block or delay a push beyond the cap. It is purely advisory.
# The one exception is a malformed numeric knob (CI_PACING_WAIT_TIMEOUT_SECONDS
# or CI_PACING_WAIT_POLL_SECONDS), one set to the empty string included: it
# exits 2 naming the knob and its value before any gh call (hstack#4879,
# hstack#5153), so a typo is seen rather than silently replaced. Only an UNSET
# knob takes its default. Callers run it with `|| true`.
#
# USAGE:  bash ci-pacing-wait.sh <pr-number> [--repo <owner/name>]
#
# ENV KNOBS (all optional):
#   CI_PACING_WAIT_DISABLED=1          — skip entirely (exit 0 immediately).
#   CI_PACING_WAIT_TIMEOUT_SECONDS=150 — max total wait (cap; default 150).
#   CI_PACING_WAIT_POLL_SECONDS=60     — poll interval (default 60: each poll spends the
#                                        account's shared REST bucket, hstack#4872).
#   CI_PACING_WAIT_WORKFLOW_NAME=CI     — exact workflowName to pace.
#   CI_PACING_WAIT_REQUIRED_LANE_RE    — extended-regex matching the REQUIRED
#                                        test-lane job names whose completion
#                                        means "only the cosmetic aggregate is
#                                        left". Default below covers the fleet
#                                        lane names (quality / pytest* / lint /
#                                        typecheck / tests / shellcheck).
# NOTE: deliberately NOT `set -e`. The fail-open contract is enforced by an
# explicit `|| exit 0` on every gh/jq call below, so a transient API/parse
# failure exits 0 (proceed with the push) rather than surfacing an error.
set -uo pipefail

[ "${CI_PACING_WAIT_DISABLED:-0}" = "1" ] && exit 0

PR=""
REPO=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) REPO="${2:-}"; shift 2 || exit 0 ;;
    --repo=*) REPO="${1#--repo=}"; shift ;;
    -h|--help)
      grep -E '^# ' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) [ -z "$PR" ] && PR="$1"; shift ;;
  esac
done

# A numeric PR is required; anything else is a no-op (fail-open).
case "$PR" in
  ''|*[!0-9]*) exit 0 ;;
esac

command -v gh >/dev/null 2>&1 || exit 0
command -v jq >/dev/null 2>&1 || exit 0

# `-`, not `:-`: the default stands in for an UNSET knob only. A knob set to the empty string reaches
# _decimal_seconds, which refuses it by name instead of replacing it silently (hstack#5153).
TIMEOUT="${CI_PACING_WAIT_TIMEOUT_SECONDS-150}"
POLL="${CI_PACING_WAIT_POLL_SECONDS-60}"
WORKFLOW_NAME="${CI_PACING_WAIT_WORKFLOW_NAME:-CI}"
LANE_RE="${CI_PACING_WAIT_REQUIRED_LANE_RE:-^(quality|pytest|lint|typecheck|tests|shellcheck|lint \+ typecheck \+ tests)}"
# Every numeric knob goes through this one reader (hstack#4879): decimal digits
# only, at most 9 of them, read in base 10, so a leading zero (08) is eight
# seconds, never an octal error in the arithmetic below.
_decimal_seconds() {  # <knob name> <value>: prints the value in base 10, or names the knob and returns 2
  case "$2" in
    ''|*[!0-9]*) ;;
    *) if [ "${#2}" -le 9 ]; then printf '%s\n' "$((10#$2))"; return 0; fi ;;
  esac
  printf 'ci-pacing-wait: %s=%q must be a decimal integer number of seconds (at most 9 digits)\n' "$1" "$2" >&2
  return 2
}
TIMEOUT="$(_decimal_seconds CI_PACING_WAIT_TIMEOUT_SECONDS "$TIMEOUT")" || exit 2
POLL="$(_decimal_seconds CI_PACING_WAIT_POLL_SECONDS "$POLL")" || exit 2
[ "$POLL" -lt 1 ] && POLL=1
[ -n "$WORKFLOW_NAME" ] || WORKFLOW_NAME="CI"

repo_args=()
[ -n "$REPO" ] && repo_args=(--repo "$REPO")

# Resolve the PR head ref + SHA (fail-open on any error).
pr_err="$(mktemp "${TMPDIR:-/tmp}/ci-pacing-pr-view.XXXXXX")" || exit 0
if pr_json="$(gh pr view "$PR" "${repo_args[@]}" --json headRefName,headRefOid 2>"$pr_err")"; then
  rm -f "$pr_err"
else
  pr_rc=$?
  pr_cause="$(tr '\n' ' ' < "$pr_err" | sed 's/[[:space:]]*$//')"
  rm -f "$pr_err"
  echo "ci-pacing-wait: skipped for PR #$PR in ${REPO:-current repository}: gh pr view failed (exit ${pr_rc}): ${pr_cause:-no stderr}" >&2
  exit 0
fi
head_ref="$(printf '%s' "$pr_json" | jq -r '.headRefName // empty' 2>/dev/null)" || exit 0
head_sha="$(printf '%s' "$pr_json" | jq -r '.headRefOid // empty' 2>/dev/null)" || exit 0
[ -n "$head_ref" ] || exit 0
[ -n "$head_sha" ] || exit 0

# Is there an in-flight CI run on the current head SHA? (the run a new push
# would supersede). Pick the newest queued/in_progress pull_request run for the
# CI workflow; other workflows on the same head SHA must not be paced here.
_inflight_run_id() {
  gh run list "${repo_args[@]}" --branch "$head_ref" --event pull_request \
      --limit 20 --json databaseId,headSha,status,workflowName 2>/dev/null \
    | jq -r --arg sha "$head_sha" --arg workflow "$WORKFLOW_NAME" '
        [ .[]
          | select(.headSha == $sha)
          | select(.workflowName == $workflow)
          | select(.status == "in_progress" or .status == "queued")
        ] | sort_by(.databaseId) | last | .databaseId // empty' 2>/dev/null
}

run_id="$(_inflight_run_id)" || exit 0
[ -n "$run_id" ] || exit 0   # no in-flight run on this head → nothing to pace

# Are the REQUIRED TEST LANES of that run all terminal-OK, leaving only the
# cosmetic aggregate/coordination jobs? If a required lane is still running,
# do NOT wait (superseding a mid-work run is the intended behavior).
#   returns: "ready" | "running" | "done" | "error"
_run_phase() {
  local jobs
  jobs="$(gh run view "$run_id" "${repo_args[@]}" --json jobs 2>/dev/null)" || { echo error; return; }
  printf '%s' "$jobs" | jq -r --arg lane_re "$LANE_RE" '
    ( [ .jobs[] | select(.name | test($lane_re)) ] ) as $lanes
    | ( [ $lanes[] | select(.status != "completed") ] | length ) as $lanes_pending
    # A required lane that COMPLETED with a non-OK conclusion means the run is
    # already doomed — pacing to let it "finalize cleanly" is pointless (it will
    # not reach a clean verdict), so do NOT wait, just push the fix. Only
    # success/skipped/neutral count as a clean terminal lane.
    | ( [ $lanes[] | select(.status == "completed"
            and ((.conclusion // "") as $c
                 | (["success","skipped","neutral"] | index($c)) == null)) ] | length ) as $lanes_failed
    | ( [ .jobs[] | select(.status != "completed") ] | length ) as $any_running
    | if ($lanes | length) == 0 then "running"        # no recognized lanes yet — do not pace
      elif $lanes_pending > 0 then "running"           # a required lane is still working — do not wait
      elif $lanes_failed > 0 then "running"            # a required lane FAILED — run is doomed, do not pace
      elif $any_running == 0 then "done"               # whole run already terminal — nothing to wait for
      else "ready" end                                 # lanes green, only cosmetic jobs pending — pace it
  ' 2>/dev/null || echo error
}

phase="$(_run_phase)"
case "$phase" in
  running|done|error|'') exit 0 ;;   # nothing to pace (fail-open on error/'')
esac

# phase == ready: the required lanes are green; the run is only finalizing the
# cosmetic aggregate. Wait (bounded) for it to reach a terminal conclusion so
# the prior SHA records a clean verdict instead of a cancelled supersession.
echo "ci-pacing-wait: PR #$PR run $run_id has all required lanes terminal; waiting up to ${TIMEOUT}s for it to finalize before the superseding push (avoids the cancelled-after-pass badge)." >&2

# Every status check runs under a wall-clock bound: the time left before the cap
# plus STATUS_CHECK_GRACE_SECONDS, so a hung gh cannot hold the push past the
# advertised cap (the check AT the cap gets the grace alone). The time left is
# one account of the polling sleeps AND of the whole seconds the status requests
# themselves took (hstack#5297), so a slow answer shortens the checks after it
# and a late check never gets a fresh grace. The bound is the
# shared with_timeout of ci-heartbeat-bound.sh (process group, TERM then KILL,
# status 142 at the bound), which needs no GNU timeout and so runs on macOS too.
STATUS_CHECK_GRACE_SECONDS=5
bound_helper="$(dirname "${BASH_SOURCE[0]}")/ci-heartbeat-bound.sh"
if [ ! -r "$bound_helper" ]; then
  echo "ci-pacing-wait: PR #$PR run $run_id: the bound helper $bound_helper is missing, so a status check could not be time-bounded; proceeding with the push without waiting." >&2
  exit 0
fi
# shellcheck source=ci-heartbeat-bound.sh
. "$bound_helper"

# The loop includes the deadline: the last check runs AT the timeout, so a run
# that completes between the last periodic poll and the cap is seen (hstack#4879).
#
# ONE elapsed-time account (hstack#5297): `waited` is the polling sleeps plus the
# whole seconds each status request took, so a first check that took 20 s leaves
# 20 s less for everything after it. A check that overran the cap is followed at
# once by a last one, which gets only the grace that is left; a slow response
# never restarts the grace. A request is charged in whole seconds (its fraction
# is not), so the promised bound can be passed by under a second per request.
_stamp() {  # sets NOW_US: microseconds from bash 5's EPOCHREALTIME, else whole seconds from SECONDS
  if [ -n "${EPOCHREALTIME:-}" ]; then NOW_US="${EPOCHREALTIME/[.,]/}"; else NOW_US=$((SECONDS * 1000000)); fi
}
waited=0     # the cap used so far: slept + requested
slept=0      # seconds of polling sleeps
requested=0  # whole seconds the status requests took
while :; do
  check_bound=$((TIMEOUT - waited + STATUS_CHECK_GRACE_SECONDS))
  if [ "$check_bound" -le 0 ]; then
    echo "ci-pacing-wait: PR #$PR in ${REPO:-current repository}, run $run_id: status check skipped after ${waited}s because the ${TIMEOUT}s cap and its ${STATUS_CHECK_GRACE_SECONDS}s grace were already used; its final status is unknown, proceeding with the push." >&2
    exit 0
  fi
  checked_at="$waited"
  _stamp; started_us="$NOW_US"
  # gh says its own error on stderr; the line after it names the run that could not be checked (hstack#4879).
  if status="$(with_timeout "$check_bound" gh run view "$run_id" "${repo_args[@]}" --json status --jq '.status')"; then
    status_rc=0
  else
    status_rc=$?
  fi
  _stamp; took_us=$((NOW_US - started_us)); [ "$took_us" -ge 0 ] || took_us=0   # a clock stepped back counts 0
  requested=$((requested + took_us / 1000000)); waited=$((slept + requested))
  if [ "$status_rc" -eq 142 ]; then
    echo "ci-pacing-wait: PR #$PR in ${REPO:-current repository}, run $run_id: status check after ${checked_at}s gave no answer within its ${check_bound}s bound and was stopped; its final status is unknown, proceeding with the push." >&2
    exit 0
  fi
  if [ "$status_rc" -ne 0 ]; then
    echo "ci-pacing-wait: PR #$PR in ${REPO:-current repository}, run $run_id: status check after ${checked_at}s failed (exit $status_rc); its final status is unknown, proceeding with the push." >&2
    exit 0
  fi
  if [ "$status" = "completed" ]; then
    echo "ci-pacing-wait: run $run_id finalized after ${waited}s; safe to push the superseding commit." >&2
    exit 0
  fi
  [ "$checked_at" -lt "$TIMEOUT" ] || break   # the check that began at the cap was the last one
  remaining=$((TIMEOUT - waited))
  [ "$remaining" -gt 0 ] || continue          # the cap passed during the check: the last check, at once
  sleep_for="$POLL"
  [ "$sleep_for" -le "$remaining" ] || sleep_for="$remaining"
  sleep "$sleep_for"
  slept=$((slept + sleep_for)); waited=$((slept + requested))
done

echo "ci-pacing-wait: run $run_id still finalizing after ${TIMEOUT}s (saturation tail); proceeding with the push — the prior badge may show cancelled (benign supersession)." >&2
exit 0
