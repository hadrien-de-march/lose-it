# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 6 of 25 (ci-retry). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Post a USER DECISION REQUIRED comment when the daemon has exhausted
# the INFRA retry budget for a PR. The marker file prevents duplicate
# posts on repeated polls while still at cap.
#
# Returns 0 on success (or marker already present), 1 on gh failure.
post_ci_infra_cap_escalation_comment() {
  local pr="$1" run_id="$2" matched_signal="$3" count="$4" context="$5" head_sha="${6:-}" cap="${7:-$INFRA_RETRY_CAP}"
  local marker_file body comment_out
  marker_file="$(_ci_infra_cap_comment_marker "$pr")"
  if [[ -e "$marker_file" ]]; then
    return 0
  fi
  local head_line=""
  if [[ -n "$head_sha" ]]; then
    head_line="Current head-sha: ${head_sha}"$'\n\n'
  fi
  _infra_cap_comment_body
  if ! comment_out="$("$GH" pr comment "$pr" --repo "$REPO" --body "$body" 2>&1)"; then
    log_err "${context}: PR #$pr infra cap-comment post failed: $(_clip_last_line_for_log "$comment_out" 200)"
    return 1
  fi
  if ! : > "$marker_file"; then
    log_err "${context}: PR #$pr infra cap-comment posted but marker $marker_file could not be created — next poll may double-post."
  fi
  return 0
}

# The USER DECISION REQUIRED body: a persistent cancel reads as a timeout, anything else as a broken runner
# Split out of post_ci_infra_cap_escalation_comment for the size cap (#1489) and called in place, so it runs
# in post_ci_infra_cap_escalation_comment's scope.
_infra_cap_comment_body() {
  if [[ "$matched_signal" == "cancelled_no_failure" ]]; then
    body="$(cat <<EOF
USER DECISION REQUIRED: PR #${pr} infra-class CI retry cap exhausted

The daemon has re-run this cancelled run ${count} consecutive time(s) and it keeps coming back **cancelled with no genuine failure** (signal: \`${matched_signal:-unknown}\`, run-id: ${run_id}). A run cancelled by a one-off concurrency supersede passes on the first re-run, so a persistent cancel is most likely a real workflow **timeout** (a hung / too-slow test) rather than a supersede.

${head_line}
Recommended action:
1. Inspect the failing run at https://github.com/${REPO}/actions/runs/${run_id}.
2. Inspect the run for a hung or timed-out job; fix the slow/hung test (or raise the job \`timeout-minutes\`), then push.
3. If the failures are NOT actually infra (classifier false positive), reply on this PR with the keyword \`override-infra-classification\` and the daemon will route the next failure through the standard CI_FAILED LLM path on the next poll.

Cap is configurable via \`HSTACK_DAEMON_CANCEL_RERUN_CAP\` (current value ${cap}); set \`HSTACK_DAEMON_INFRA_RERUN_DISABLED=1\` to disable auto-rerun entirely.
EOF
)"
  else
    body="$(cat <<EOF
USER DECISION REQUIRED: PR #${pr} infra-class CI retry cap exhausted

The daemon has auto-re-run failed CI jobs ${count} consecutive time(s) and the latest failure is still classified as **infra-cause** (signal: \`${matched_signal:-unknown}\`, run-id: ${run_id}). This pattern suggests a persistently broken runner / host environment rather than a transient blip.

${head_line}
Recommended action:
1. Inspect the failing run at https://github.com/${REPO}/actions/runs/${run_id}.
2. If a self-hosted runner is offline / out of disk / out of memory, repair it and then \`gh run rerun --failed ${run_id} --repo ${REPO}\` once manually so the daemon clears the infra counter on the next pass.
3. If the failures are NOT actually infra (classifier false positive), reply on this PR with the keyword \`override-infra-classification\` and the daemon will route the next failure through the standard CI_FAILED LLM path on the next poll.

Cap is configurable via \`HSTACK_DAEMON_INFRA_RETRY_CAP\` (current value ${cap}); set \`HSTACK_DAEMON_INFRA_RERUN_DISABLED=1\` to disable auto-rerun entirely.
EOF
)"
  fi
  return 0
}


ci_infra_override_requested() {
  local pr="$1" head_sha="${2:-}"
  local latest_cap_at latest_override_at cap_jq
  if [[ -z "$head_sha" ]]; then
    return 1
  fi
  cap_jq=".[] | select(.body | startswith(\"USER DECISION REQUIRED\") and contains(\"infra-class CI retry cap exhausted\") and contains(\"Current head-sha: ${head_sha}\")) | .created_at"
  if ! latest_cap_at=$("$GH" api --paginate "repos/$REPO/issues/$pr/comments" \
    --jq "$cap_jq" 2>&1); then
    log_err "ci_infra_override_requested: gh api comments failed for #$pr in $REPO while checking infra-cap escalation: $(_clip_last_line_for_log "$latest_cap_at" 200)"
    return 1
  fi
  latest_cap_at="$(printf '%s' "$latest_cap_at" | tail -n1)"
  if [[ -z "$latest_cap_at" ]]; then
    return 1
  fi
  if ! latest_override_at=$("$GH" api --paginate "repos/$REPO/issues/$pr/comments" \
    --jq '.[] | select(.user.login != "github-actions[bot]") | select(.body | contains("override-infra-classification")) | .created_at' 2>&1); then
    log_err "ci_infra_override_requested: gh api comments failed for #$pr in $REPO while checking override keyword: $(_clip_last_line_for_log "$latest_override_at" 200)"
    return 1
  fi
  latest_override_at="$(printf '%s' "$latest_override_at" | tail -n1)"
  [[ -n "$latest_override_at" && "$latest_override_at" > "$latest_cap_at" ]]
}

# Phase 3d. Extract the run-id of a representative failing CI run
# from a ``statusCheckRollup`` payload. CheckRun entries use
# ``detailsUrl``; legacy StatusContext entries use ``targetUrl``. Each
# URL points at the Actions UI URL for the job:
#   https://github.com/<owner>/<repo>/actions/runs/<RUN_ID>/job/<JOB_ID>
# Multiple failing jobs from the same run share one RUN_ID; we pick
# the first one we find. Echoes the integer run-id on stdout (empty
# on no-match or jq failure).
_extract_failed_run_id() {
  local data="$1"
  local first_url run_id=""
  first_url=$(printf '%s' "$data" | jq -r '
    ["FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"] as $terminal_failures
    | [.statusCheckRollup[]
      | select(.name != "Agent PR Review" and .name != "agent-review" and .name != "CI gate")
      | select(.conclusion as $c | $terminal_failures | index($c))
      | .detailsUrl // .targetUrl // empty]
    | first // ""
  ' 2>/dev/null || true)
  if [[ -n "$first_url" && "$first_url" =~ /actions/runs/([0-9]+)/ ]]; then
    run_id="${BASH_REMATCH[1]}"
  fi
  printf '%s\n' "$run_id"
}

# Phase 3d. Classify a PR's failing CI run via the bash wrapper.
# Side-effect: when category=='infra', writes the JSON result to the
# per-PR classification-cache file so drive_pr can read it without
# re-classifying.
#
# Echoes one of: ``infra`` | ``code`` | ``uncertain`` | ``unavailable``.
# ``unavailable`` is returned when we couldn't even locate a failing
# run-id (e.g. jq parse error on statusCheckRollup, or the classifier
# wrapper itself failed). Caller treats ``unavailable`` and
# ``uncertain`` identically: fall through to today's CI_FAILED path.
_classify_pr_ci_failure() {
  local pr="$1" data="$2" context="$3"
  # This helper is invoked via ``$(...)`` capture; ``log`` (which
  # writes to stdout) would pollute the captured classification.
  # Use ``log_err`` (stderr) for status messages so only the
  # category string lands on stdout.
  # NOTE: ``HSTACK_DAEMON_INFRA_RERUN_DISABLED=1`` is intentionally NOT
  # short-circuited here. Paranoid mode still CLASSIFIES (so infra
  # failures emit ``CI_FAILED_INFRA`` and the operator gets
  # classification logging as a diagnostic aid); the rerun itself is
  # suppressed downstream in ``_drive_pr_ci_failed_infra`` (the
  # ``RERUN_DISABLED`` branch logs "classified as infra but NOT
  # invoking gh run rerun"). Returning ``code`` here instead would skip
  # classification entirely, route infra failures through the CODE-class
  # CI_FAILED path (burning the LLM retry budget), and leave that
  # downstream branch dead — the opposite of the documented contract.
  local run_id
  run_id="$(_extract_failed_run_id "$data")"
  if [[ -z "$run_id" ]]; then
    log_err "${context}: PR #${pr} could not extract failed run-id from statusCheckRollup — treating as CI_FAILED (no rerun)."
    echo "unavailable"
    return 0
  fi
  local classifier="${SCRIPT_DIR}/classify-ci-failure.sh"
  if [[ ! -x "$classifier" ]]; then
    log_err "${context}: PR #${pr} classifier ${classifier} missing or not executable — treating as CI_FAILED."
    echo "unavailable"
    return 0
  fi
  local json category
  if ! json=$(bash "$classifier" "$run_id" "$REPO" 2>&1); then
    log_err "${context}: PR #${pr} classifier rc=$? on run ${run_id}; output: $(_clip_last_line_for_log "$json" 200)"
    echo "uncertain"
    return 0
  fi
  category=$(printf '%s' "$json" | jq -r '.category // "uncertain"' 2>/dev/null || echo "uncertain")
  local __r__cache_infra_classification=''
  _cache_infra_classification
  [[ -z "$__r__cache_infra_classification" ]] || return "$__r__cache_infra_classification"
  echo "$category"
}

# Stamp the head SHA on an infra verdict and cache it for _drive_pr_ci_failed_infra
# Split out of _classify_pr_ci_failure for the size cap (#1489) and called in place, so it runs in
# _classify_pr_ci_failure's scope.
_cache_infra_classification() {
  if [[ "$category" == "infra" ]]; then
    # Cache the full classification for drive_pr.
    local head_sha
    head_sha=$(printf '%s' "$data" | jq -r '.headRefOid // ""' 2>/dev/null || echo "")
    if [[ -n "$head_sha" ]]; then
      json=$(printf '%s' "$json" | jq --arg head_sha "$head_sha" '. + {head_sha: $head_sha}' 2>/dev/null || printf '%s' "$json")
    fi
    local cache_file
    cache_file="$(_ci_classification_cache_file "$pr")"
    if ! printf '%s\n' "$json" > "$cache_file"; then
      log_err "${context}: PR #${pr} could not write classification cache $cache_file — falling back to CI_FAILED."
      echo "uncertain"
      __r__cache_infra_classification=0
      return 0
    fi
  fi
  return 0
}


# Anthropic-side rate-limit signature in a claude session log.
# Returns 0 (true) when the child session was cut short by the
# Anthropic API's transient server-side throttle and NOT by a real
# failure in the agent's logic. The distinguishing phrase is
# ``(not your usage limit)`` — Anthropic uses it specifically to
# distinguish a server-side throttle from a per-account usage cap.
# Also accepts ``temporarily limiting requests`` (leading clause of
# the same error) for robustness against tooling that strips
# parenthetical suffixes from log output.
#
# hstack#609 — QTP PR #1973 burned all 3 retry attempts on
# back-to-back rate-limit responses (each session exited rc=1 in
# 4–40 s because the API throttled the very first request) and the
# daemon then posted a fallback USER DECISION REQUIRED. None of the
# failures involved the agent's review-fix logic; counting them
# against the retry cap defeats the cap's purpose.
_session_was_rate_limited() {
  local pr_log="${1:-}"
  local start_byte="${2:-1}"
  [[ -s "$pr_log" ]] || return 1
  # Same scope-to-current-session rationale as ``_session_hit_usage_cap``:
  # a stale throttle signature from a prior session would otherwise
  # roll back the CI retry counter on every later non-zero session
  # exit, effectively giving CI_FAILED an unlimited retry budget.
  tail -c "+${start_byte}" "$pr_log" \
    | grep -qiE 'temporarily limiting requests|not your usage limit'
}

# Decrement the per-PR CI_FAILED retry counter by 1. Used after a
# child session aborts on an Anthropic-side rate-limit so the next
# poll cycle sees the same retry budget the previous cycle had —
# the agent never got a chance to apply its fix, so the cap should
# not be consumed by infra-side throttle.
#
# Safe to call when:
#   - The counter file does not exist (treat as already 0, no-op).
#   - The counter is already 0 (no-op; never decrements below 0 to
#     a negative value that would later confuse the numeric guard
#     in ``read_ci_retry_count``).
#
# Fails loudly (returns non-zero with a log line) when the counter
# file is unreadable or contains non-numeric content, mirroring
# the existing ``read_ci_retry_count`` failure surface.
rollback_ci_retry_count() {
  local pr="$1" context="$2"
  local retry_count_file current rolled_back
  retry_count_file="$(_ci_retry_count_file "$pr")"
  if [[ ! -e "$retry_count_file" ]]; then
    return 0
  fi
  if [[ -d "$retry_count_file" || ! -r "$retry_count_file" ]]; then
    log_err "${context}: PR #$pr could not read retry counter $retry_count_file for rollback — leaving counter unchanged."
    return 1
  fi
  if ! current=$(<"$retry_count_file"); then
    log_err "${context}: PR #$pr could not read retry counter $retry_count_file for rollback — leaving counter unchanged."
    return 1
  fi
  if [[ ! "$current" =~ ^[0-9]+$ ]]; then
    log_err "${context}: PR #$pr retry counter $retry_count_file contains non-numeric value '${current}' — refusing to rollback."
    return 1
  fi
  current=$(( 10#$current ))
  if (( current == 0 )); then
    return 0
  fi
  rolled_back=$((current - 1))
  if ! printf '%s\n' "$rolled_back" > "$retry_count_file"; then
    log_err "${context}: PR #$pr could not write rolled-back retry counter $retry_count_file."
    return 1
  fi
  return 0
}

read_ci_retry_count() {
  local pr="$1" context="$2"
  local retry_count_file prior_retries
  retry_count_file="$(_ci_retry_count_file "$pr")"
  if [[ ! -e "$retry_count_file" ]]; then
    printf '0\n'
    return 0
  fi
  if [[ -d "$retry_count_file" || ! -r "$retry_count_file" ]]; then
    log_err "${context}: PR #$pr could not read retry counter $retry_count_file — treating the PR as USERBLOCKED until the state dir is repaired."
    return 1
  fi
  if ! prior_retries=$(<"$retry_count_file"); then
    log_err "${context}: PR #$pr could not read retry counter $retry_count_file — treating the PR as USERBLOCKED until the state dir is repaired."
    return 1
  fi
  if [[ ! "$prior_retries" =~ ^[0-9]+$ ]]; then
    log_err "${context}: PR #$pr retry counter $retry_count_file contains non-numeric value '${prior_retries}' — treating the PR as USERBLOCKED until the state dir is repaired."
    return 1
  fi
  # BASE TEN at the producer, so no consumer can read this counter as octal.
  printf '%s\n' "$(( 10#$prior_retries ))"
}

clear_ci_retry_state() {
  local pr="$1" context="$2"
  local retry_count_file branch_cache_file fallback_comment_file failed=0
  retry_count_file="$(_ci_retry_count_file "$pr")"
  branch_cache_file="$(_ci_retry_branch_cache_file "$pr")"
  fallback_comment_file="$(_ci_retry_fallback_comment_file "$pr")"
  if [[ -e "$retry_count_file" ]] && ! rm -f "$retry_count_file"; then
    log_err "${context}: PR #$pr could not clear retry counter $retry_count_file"
    failed=1
  fi
  if [[ -e "$branch_cache_file" ]] && ! rm -f "$branch_cache_file"; then
    log_err "${context}: PR #$pr could not clear retry-branch cache $branch_cache_file"
    failed=1
  fi
  if [[ -e "$fallback_comment_file" ]] && ! rm -f "$fallback_comment_file"; then
    log_err "${context}: PR #$pr could not clear retry fallback-comment marker $fallback_comment_file"
    failed=1
  fi
  return "$failed"
}

post_ci_retry_cap_fallback_comment() {
  local pr="$1" branch_raw="$2" pre_review_failures="$3" context="$4"
  local fallback_comment_file body comment_out
  fallback_comment_file="$(_ci_retry_fallback_comment_file "$pr")"
  if [[ -e "$fallback_comment_file" ]]; then
    log_err "${context}: PR #$pr retry cap fallback comment already posted (marker $fallback_comment_file), but comments API still has no USER DECISION REQUIRED comment; keeping USERBLOCKED to avoid duplicate comments."
    return 0
  fi
  body="$(cat <<EOF
USER DECISION REQUIRED: PR #$pr CI retry cap exhausted without a final summary comment

The daemon retry counter is already above CLAUDE_DAEMON_CI_FAIL_MAX_RETRIES (${CI_FAIL_MAX_RETRIES}) for branch ${branch_raw}, but the PR thread has no USER DECISION REQUIRED comment. This fallback comment prevents the PR from blocking only in daemon logs.

Observed upstream CI failure count: ${pre_review_failures}. Inspect the failed checks and decide whether to repair or retrigger the runner/test failure. Do not merge past failed CI based on this fallback comment; a bypass can be considered only when the documented policy for this repo explicitly allows the exact failure class (for example, billing/spending-limit after the required local bypass gate).
EOF
)"
  # Append the standard daemon-attribution footer so dashboard / reader
  # tooling can disambiguate this daemon-posted USER DECISION REQUIRED
  # from an operator-posted one. The footer's SIGIL is the same one
  # the codex daemon's Python sites emit (mirrors
  # ``codex_own_pr/_attribution.py``). Without this, the daemon emits
  # unattributed escalations from the retry-cap fallback path only,
  # which v0.10.92 missed when it added the footer to every other
  # daemon-posted comment site (hstack#825).
  body+="$(_hstack_attribution_footer "event=ci-retry-cap-fallback pr=${pr} branch=${branch_raw} pre_review_failures=${pre_review_failures}")"
  if comment_out=$("$GH" pr comment "$pr" --repo "$REPO" --body "$body" 2>&1); then
    if ! printf '%s\n' "$(date -u +%FT%TZ)" > "$fallback_comment_file"; then
      log_err "${context}: PR #$pr posted fallback USER DECISION REQUIRED comment but could not write marker $fallback_comment_file"
    fi
    log_err "${context}: PR #$pr posted fallback USER DECISION REQUIRED comment after exhausted CI retry state lacked a PR-thread summary."
    return 0
  fi
  log_err "${context}: PR #$pr exhausted CI retry state has no USER DECISION REQUIRED comment, and fallback comment post failed. cause: $(_clip_last_line_for_log "$comment_out" 200)"
  return 1
}

resolve_ci_retry_branch_raw() {
  local pr="$1" context="$2"
  local data branch_raw branch_cache_file
  branch_cache_file="$(_ci_retry_branch_cache_file "$pr")"
  if data=$("$GH" pr view "$pr" --repo "$REPO" --json headRefName 2>&1); then
    branch_raw=$(echo "$data" | jq -r '.headRefName')
    if [[ -n "$branch_raw" && "$branch_raw" != "null" ]]; then
      if ! printf '%s\n' "$branch_raw" > "$branch_cache_file"; then
        log_err "${context}: PR #$pr resolved headRefName ${branch_raw} but could not write retry-branch cache $branch_cache_file"
      fi
      echo "$branch_raw"
      return
    fi
    log_err "${context}: PR #$pr headRefName response was empty/null — falling back to cache/sentinel"
  else
    log_err "${context}: PR #$pr headRefName lookup failed (cause: $(_clip_last_line_for_log "$data" 200)) — falling back to cache/sentinel"
  fi
  if [[ -f "$branch_cache_file" ]]; then
    if branch_raw=$(<"$branch_cache_file"); then
      if [[ -n "$branch_raw" ]]; then
        echo "$branch_raw"
        return
      fi
      log_err "${context}: PR #$pr retry-branch cache $branch_cache_file is empty — falling back to lookup-failed sentinel"
    else
      log_err "${context}: PR #$pr could not read retry-branch cache $branch_cache_file — falling back to lookup-failed sentinel"
    fi
  fi
  echo "lookup-failed"
}
