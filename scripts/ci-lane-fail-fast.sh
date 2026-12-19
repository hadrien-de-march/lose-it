#!/usr/bin/env bash
# Publish THIS lane's failure identity somewhere the checks page can read it,
# THEN cancel the run to free the sibling self-hosted runners.
#
# WHY THE IDENTITY NEEDS ITS OWN CHANNEL
#
# The cancel below cancels the WHOLE run — including the job that issued it.
# GitHub then records THIS job `cancelled` as well, so the checks page shows N
# cancelled rows and NOT ONE red row: the lane that actually failed is
# indistinguishable from the lanes it took down with it. #7205 added the failing
# LABEL to the `::error` annotation, which is real progress, but an annotation
# lives inside the run page — a reader still has to open the run, and the
# per-lane log the annotation points at is the one this cancel truncates.
# Measured on QTP #7433: `quality` failed on `function-size-cap`, cancelled its own
# run, and three separate readings of that run each named a different innocent
# mechanism before the real failure surfaced.
#
# A commit status on the PR head survives the cancel and is readable straight
# from the PR's checks list. This script writes `ci-lane-failure` = failure with
# the lane (and its shard, and the label the lane published) in the description.
# It does NOT clear it: the `ci` aggregate is the sole clearer, in the same step
# that resolves `pr-ci/expected`, because the aggregate is the only job that
# sees every lane's result. A lane must never write `success` here — a green
# lane proves nothing about its siblings.
#
# Usage: ci-lane-fail-fast.sh <lane> [shard]
#
# CI_LANE_FAIL_FAST_CANCEL — "true" (the default) publishes the identity AND
# cancels the run; "false" publishes the identity and does NOT cancel. A lane
# that is not a per-merge gate passes "false": cancelling the run from it would
# restamp still-running GATING siblings as `cancelled` and refuse the merge
# through the CI aggregate for a failure the merge does not wait on. Any other
# value is a wiring defect and fails loud rather than guessing a direction.
#
# Canonicalized from lose-it scripts/ci-lane-fail-fast.sh (QTP port
# Prompt 5). Issue numbers below are the DONOR's (QTP #N). The janitor that
# reads what this writes is canonical: scripts/ci_janitor_lane_evidence.py.
# Guard test: tests/test_ci_lane_fail_fast.py
set -euo pipefail

# UNSET-only default (`-`, not `:-`): an explicitly EMPTY value is a wiring
# defect like any other, refused below -- never silently read as "true" and
# allowed to cancel gating siblings (review HIGH on #2255).
cancel_run="${CI_LANE_FAIL_FAST_CANCEL-true}"
case "$cancel_run" in
  true|false) ;;
  *)
    echo "::error title=ci-lane-fail-fast wiring defect::CI_LANE_FAIL_FAST_CANCEL must be 'true' or 'false', got '${cancel_run}' (lane '${1:-<unset>}')" >&2
    exit 2
    ;;
esac

lane="${1:?ci-lane-fail-fast.sh: missing <lane> argument}"
shard="${2:-}"

# The failing LABEL, when the lane published one (QTP #7205). Without it the
# annotation named only the lane, and the reader's next move was to open a log
# this script is about to truncate by cancelling.
#
# ABSENT and EMPTY are reported DIFFERENTLY, and neither is reported as silence
# (QTP #7534 defect 2). Before this, a lane that published nothing produced the bare
# `FAILED: pytest-targeted shard 1` — indistinguishable from a lane that ran its
# extraction and genuinely had nothing to add, and from a publish that failed.
# The reader cannot act on a message whose absence they cannot interpret.
label=""
label_note=""
if [[ ! -r "${RUNNER_TEMP:-}/ci-failed-labels" ]]; then
  label_note="no failing-check label published"
else
  label="$(cat "${RUNNER_TEMP}/ci-failed-labels")"
  [[ -n "$label" ]] || label_note="lane published an EMPTY label"
fi

what="${lane}"
[[ -n "$shard" ]] && what="${what} shard ${shard}"
[[ -n "$label" ]] && what="${what}: ${label}"
[[ -n "$label_note" ]] && what="${what} (${label_note})"

# The ATTEMPT is part of the identity, not decoration. `gh run rerun` starts
# attempt N+1 on the SAME run id, so a URL ending at `/runs/<id>` is identical
# across every attempt of a run — and scripts/ci_janitor_lane_evidence.py groups
# the statuses this script writes BY RUN IDENTITY to decide whether a failure
# REPEATS. Without the attempt segment those groups collapse, fifty attempts of
# one run look like one observation, and a genuinely deterministic red can never
# be recognised (agent-review HIGH on QTP #8408). `/attempts/<n>` is also a real
# GitHub URL, so the link a human follows gets more precise, not less.
run_url="${GITHUB_SERVER_URL:-https://github.com}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}/attempts/${GITHUB_RUN_ATTEMPT:-1}"

# The LANE identity, as a URL FRAGMENT — never sent to any server, so it
# cannot break the link, but readable by scripts/ci_janitor_lane_evidence.py's
# `coverage_key` (QTP #10633 round 2). ATTEMPT alone cannot tell two
# DIFFERENT failing lanes of one attempt apart: several lanes can each fail and
# each independently run this script before the fleet-wide cancel lands, each
# writing its OWN `ci-lane-failure` status and its OWN `ci-lane-failure-ids`
# check run. Without a lane identity on BOTH, the janitor could match one
# lane's status to a DIFFERENT lane's check-run ids and silently report a
# partial set `Resolved` (agent-review HIGH). Stamped on `$run_url` here, once,
# so the status (`target_url`) and the check run (`details_url`) below can
# never drift into disagreeing about which lane a row is.
lane_id="${lane}"
[[ -n "$shard" ]] && lane_id="${lane_id}:${shard}"
lane_id_encoded="$(printf '%s' "$lane_id" | jq -sRr @uri)"
run_url_with_lane="${run_url}#lane=${lane_id_encoded}"

# ── 1. The durable identity, written BEFORE the cancel ──────────────────────
#
# Order is load-bearing: `gh run cancel` can land on this job at any moment
# after it is issued, so anything that must outlive the cancel is written first.
# A status-write failure is announced LOUDLY (it is the whole point of this
# script) but does not abort HERE — refusing to cancel would strand every
# sibling heavy lane on the shared self-hosted host, which is a worse outcome
# than a lane failure that is merely harder to attribute. It is RECORDED in
# `identity_failure` instead: the summary below then says the status was NOT
# published rather than claiming it names the culprit, and the script exits 1
# only AFTER the cancel (or, with CI_LANE_FAIL_FAST_CANCEL=false, after the
# summary) so a caller can tell a published identity from a lost one (#2260).
head_sha="${CI_LANE_HEAD_SHA:-}"
identity_failure=""  # empty = the ci-lane-failure status was written
if [[ -z "$head_sha" ]]; then
  identity_failure="CI_LANE_HEAD_SHA is empty"
  echo "::warning title=ci-lane-failure not published::CI_LANE_HEAD_SHA is empty, so the failing lane ('${what}') could not be stamped on the PR head. The checks page will show only cancelled rows — read this run's annotations instead: ${run_url}"
elif [[ -z "${GITHUB_REPOSITORY:-}" ]]; then
  identity_failure="GITHUB_REPOSITORY is empty"
  echo "::warning title=ci-lane-failure not published::GITHUB_REPOSITORY is empty, so the failing lane ('${what}') could not be stamped on ${head_sha}. Read this run's annotations instead: ${run_url}"
else
  # GitHub truncates a commit-status description at 140 characters; truncate
  # here instead so the lane name — the part that matters — is never the half
  # that gets cut.
  desc="FAILED: ${what}"
  if (( ${#desc} > 140 )); then
    desc="${desc:0:137}..."
  fi
  if ! status_err="$(
    gh api "repos/${GITHUB_REPOSITORY}/statuses/${head_sha}" \
      -f state=failure \
      -f context="ci-lane-failure" \
      -f description="$desc" \
      -f target_url="$run_url_with_lane" \
      --silent 2>&1
  )"; then
    identity_failure="the status API refused the write on ${head_sha}: ${status_err:-<no output>}"
    echo "::warning title=ci-lane-failure not published::Could not write the ci-lane-failure status on ${head_sha} for '${what}': ${status_err:-<no output>}. The checks page will show only cancelled rows — read this run's annotations instead: ${run_url}"
  fi
fi

# ── 1b. The UNCAPPED failing-id channel (QTP #8595) ───────────────────────
#
# `ci-lane-failure`'s description above is capped at 140 characters, and
# a label publisher (canonical: `scripts/ci_publish_pytest_failed_labels.py`,
# ported from QTP `ci-publish-pytest-failed-labels.sh`) keeps only the first
# `CI_FAILED_LABEL_MAX_IDS` (default 3) node ids and appends `(+N more)` — both
# by necessity, since the description is the only thing that survives on the
# checks page. Neither limit is a property of the DATA: the complete id list
# already exists, uncapped, in `$RUNNER_TEMP/ci-failed-ids-full` (written by
# the label publisher of the lane) and was being discarded on the way out.
# `scripts/ci_janitor_lane_evidence.py`'s `enumerate_failing_ids` reads a check
# run's `output.text` (GitHub's ceiling: 65535 characters, not 140) in
# PREFERENCE to the capped description, and falls back to `Unresolved` — never
# to the capped description — when this channel carries no matching entry.
#
# A miss here is announced but never fatal: it only means the janitor treats
# this attempt's enumeration as absent, which is the SAFE direction (QTP #8595).
full_ids=""
if [[ -r "${RUNNER_TEMP:-}/ci-failed-ids-full" ]]; then
  full_ids="$(cat "${RUNNER_TEMP}/ci-failed-ids-full")"
fi
if [[ -z "$full_ids" ]]; then
  echo "::warning title=uncapped failing-id channel not published::no readable, non-empty ${RUNNER_TEMP:-<RUNNER_TEMP unset>}/ci-failed-ids-full for '${what}' (the lane may have published no label, or RUNNER_TEMP is unset); the janitor's enumeration will fall back to Unresolved for this attempt"
elif [[ -z "$head_sha" || -z "${GITHUB_REPOSITORY:-}" ]]; then
  echo "::warning title=uncapped failing-id channel not published::head sha or repository is empty, so the ${#full_ids} uncapped byte(s) for '${what}' could not be stamped; the janitor's enumeration will fall back to Unresolved for this attempt"
else
  # GitHub's own ceiling on a check run's `output.text` is 65535 characters.
  # Truncated here to WHOLE LINES, with the SAME `(+N more)` marker the capped
  # description already uses, so `pytest_node_id.elision_reason` detects a
  # truncated channel exactly like a truncated description — never silently
  # trusting a partial list as complete.
  #
  # AGENT-REVIEW HIGH on QTP #10633 round 2. The awk below used to `exit` the
  # instant the budget was exceeded, while `printf` on the LEFT of the pipe was
  # still writing the remainder of a large (~1 MB+) list. `awk` closing its
  # stdin early makes `printf`'s NEXT write hit a closed pipe and die of
  # SIGPIPE (exit 141) — and under this script's `set -euo pipefail`, that
  # failure propagates out of `kept_ids="$(...)"` and aborts the WHOLE script
  # before the check run is published AND before the run is cancelled,
  # stranding the sibling self-hosted runners this fail-fast exists to free.
  # The fix reads every line to EOF regardless of budget (never calls `exit`),
  # so `printf` always finishes writing into an open pipe; only WHICH lines get
  # printed depends on the running byte budget.
  channel_max_chars=60000
  if (( ${#full_ids} > channel_max_chars )); then
    total_lines="$(printf '%s\n' "$full_ids" | grep -c .)"
    kept_ids="$(
      printf '%s\n' "$full_ids" | awk -v max="$channel_max_chars" '
        {
          if (!truncated) {
            n += length($0) + 1
            if (n > max) { truncated = 1 } else { print }
          }
        }
      '
    )"
    kept_lines="$(printf '%s\n' "$kept_ids" | grep -c . || true)"
    dropped=$(( total_lines - kept_lines ))
    full_ids="$(printf '%s\n(+%d more)' "$kept_ids" "$dropped")"
    echo "::warning title=uncapped failing-id channel truncated::the failing-id list for '${what}' exceeded the check-run output ceiling (${channel_max_chars} chars); kept ${kept_lines} of ${total_lines} id(s), marked '(+${dropped} more)' so the janitor reads this attempt as incomplete rather than trusting a partial list"
  fi

  # shellcheck disable=SC2102  # `output[title]` etc. are gh CLI's own nested-field
  # syntax (see .github/workflows/agent-pr-review.yml's identical usage), not a
  # shell glob range.
  #
  # `conclusion=neutral`, DELIBERATELY not `failure` (agent-review LOW). This
  # check run exists to carry DATA (the uncapped id list), not a pass/fail
  # verdict of its own — `ci-lane-failure` is already the failure signal on
  # this head. A `failure` conclusion here would be an extra permanently-red
  # check per lane, and a merge gate that refuses any FAILED check-run row
  # would count it as one more thing blocking the merge for no reason of its
  # own.
  check_run_err="$(
    gh api "repos/${GITHUB_REPOSITORY}/check-runs" \
      -X POST \
      -H "Accept: application/vnd.github+json" \
      -f name="ci-lane-failure-ids" \
      -f head_sha="$head_sha" \
      -f status="completed" \
      -f conclusion="neutral" \
      -f details_url="$run_url_with_lane" \
      -F output[title]="Failing test ids (uncapped) — ${what}" \
      -F output[summary]="The complete failing node-id list for this attempt; the ci-lane-failure commit status keeps only the first few." \
      -F output[text]="$full_ids" \
      --silent 2>&1
  )" || echo "::warning title=uncapped failing-id channel not published::could not create the ci-lane-failure-ids check run on ${head_sha} for '${what}': ${check_run_err}; the janitor's enumeration will fall back to Unresolved for this attempt"
fi

# ── 2. The annotation + run summary ─────────────────────────────────────────
#
# The text says explicitly that THIS lane will read `cancelled` too. The
# previous wording said only that "the OTHER lanes will show cancelled … they
# did not independently fail", which reads as though a red row exists somewhere
# — it does not, and a reader who goes looking for one concludes the run was
# killed from outside.
#
# The status claim is CONDITIONAL on section 1 having published it: a summary
# that says the commit status names the culprit when the write was refused
# sends the reader to a status that does not exist (#2260).
if [[ -z "$identity_failure" ]]; then
  status_claim="the 'ci-lane-failure' commit status on the PR head names it too."
  status_claim_md="The \`ci-lane-failure\` commit status on the PR head carries the same name."
else
  status_claim="the 'ci-lane-failure' commit status was NOT published (${identity_failure}), so nothing on the PR head names it — this annotation is the only record."
  status_claim_md="The \`ci-lane-failure\` commit status was **NOT published** (${identity_failure}), so nothing on the PR head names this lane."
fi

# Exit 1 when section 1 lost the identity. Called only once the required
# cancel (if any) has been issued, so a nonzero exit never skips it.
exit_on_unpublished_identity() {
  [[ -z "$identity_failure" ]] && return 0
  local msg="the failing lane '${what}' has NO ci-lane-failure commit status: ${identity_failure}."
  echo "::error title=ci-lane-failure not published::${msg}"
  echo "ci-lane-fail-fast: ${msg}" >&2
  exit 1
}

if [[ "$cancel_run" == "false" ]]; then
  # No cancel: this job's own row stays RED and every sibling (quality, the
  # review) keeps running. See CI_LANE_FAIL_FAST_CANCEL above.
  echo "::error title=CI failed in ${what}::The '${lane}' lane FAILED${label:+ (${label})}${shard:+ [shard ${shard}]}. The run is NOT cancelled (CI_LANE_FAIL_FAST_CANCEL=false: this lane is not a per-merge gate, and a cancel would restamp its still-running siblings as cancelled). This job's row is the red one; ${status_claim}${label_note:+ NOTE: ${label_note} — this message names the LANE only, which is NOT evidence that the lane had nothing to name.}"
  # shellcheck disable=SC2016  # backticks/%s are literal markdown + printf format, not shell expansions
  printf '## CI failed in the `%s` lane\n\n%sThe run was **not** cancelled (`CI_LANE_FAIL_FAST_CANCEL=false`: this lane is not a per-merge gate). **The real failure is `%s`.** %s\n%s' "$lane" "${label:+**Failing check(s): \`$label\`**\n\n}" "$what" "$status_claim_md" "${label_note:+\n> NOTE: $label_note. This names the LANE only — that is NOT evidence the lane had nothing to name.\n}" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
  exit_on_unpublished_identity
  exit 0
fi
echo "::error title=CI failed in ${what}::The '${lane}' lane FAILED${label:+ (${label})}${shard:+ [shard ${shard}]}. The run is now being cancelled to free sibling self-hosted runners (fleet-wide fail-fast). EVERY row on the checks page will read 'cancelled' — INCLUDING THIS ONE, because the cancel lands on the job that issued it. There is no red row to look for. The real failure is '${what}'; ${status_claim}${label_note:+ NOTE: ${label_note} — this message names the LANE only, which is NOT evidence that the lane had nothing to name; see the label publisher of the lane and the warnings above it in this log.}"
# shellcheck disable=SC2016  # backticks/%s are literal markdown + printf format, not shell expansions
printf '## CI failed in the `%s` lane\n\n%sThe run was cancelled to free sibling self-hosted runners (fail-fast). **Every** job — this one included — is recorded **cancelled**, because the cancel lands on the job that issued it; there is no red row on the checks page. **The real failure is `%s`.** %s\n%s' "$lane" "${label:+**Failing check(s): \`$label\`**\n\n}" "$what" "$status_claim_md" "${label_note:+\n> NOTE: $label_note. This names the LANE only — that is NOT evidence the lane had nothing to name.\n}" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"

# ── 3. The cancel ───────────────────────────────────────────────────────────
#
# A FAILED cancel is not swallowed: the summary above already says the run is
# being cancelled, so a silent failure would leave that claim false while the
# siblings keep their runners (review MEDIUM on #2255). The failing lane is
# still named first -- the identity above is already published -- and the
# failure is reported with the repository, run and cause, then exits 1.
run_id="${GITHUB_RUN_ID:?ci-lane-fail-fast.sh: GITHUB_RUN_ID is unset}"
repo="${GITHUB_REPOSITORY:?ci-lane-fail-fast.sh: GITHUB_REPOSITORY is unset}"
if ! cancel_err="$(gh run cancel "$run_id" --repo "$repo" 2>&1)"; then
  cancel_msg="could not cancel run ${run_id} of ${repo}: ${cancel_err:-<no output>}. The failing lane is '${what}'; its sibling lanes are STILL RUNNING."
  echo "::error title=fail-fast cancel failed::${cancel_msg}"
  echo "ci-lane-fail-fast: ${cancel_msg}" >&2
  printf '\n> **The cancel FAILED** -- %s\n' "$cancel_msg" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
  exit 1
fi

# The cancel above is issued; only now may a lost identity turn the exit red.
exit_on_unpublished_identity
