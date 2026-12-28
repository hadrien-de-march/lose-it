#!/usr/bin/env bash
# GitHub's call limit during one Agent Review, the shell half. agent-review.sh sources it from beside itself, or from
# $AGENT_REVIEW_LEDGER_MODULES when the workflow names that folder of trusted main's copies. It puts a `gh` first on the
# PATH that runs agent-review-call-limit.py, says how long a call may wait in each part of the review, and ends a review
# that met a refusal past that time as "not reviewed". It uses MODE, AGENT_REVIEW_PYTHON, die, log, agent_review_mktemp
# and AGENT_REVIEW_TOTAL_TIMEOUT_SECONDS of the script.
#
#   call_limit start          once the time budget is known: from here a refused read waits for the reset
#   call_limit reviewers      before the first reviewer: stops the review when a read stayed refused; nothing waits after it
#   call_limit publish        after the last reviewer: the reads and the two writes of the verdict may wait again
#   call_limit waited         prints the seconds this review has waited so far
#   call_limit finish <code>  at the exit: shows the waits, says on the pull request why there is no verdict, removes the folder
#
# Guard tests: tests/test_agent_review/test_agent_review_call_limit_script.py

#: Trusted main's folder: the Python half and the modules it loads come from here, never from the pull request.
CALL_LIMIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
#: The job may use this much of its time before the script starts (checkout and setup). UNVALIDATED.
CALL_LIMIT_SETUP_SECONDS=300
#: Kept free at the end for the closing comment and the cleanup.
CALL_LIMIT_CLOSING_SECONDS=60
#: Lines of the log already shown.
CALL_LIMIT_SHOWN=0

# call_limit_settings: the two settings, or a stop that names the wrong one.
call_limit_settings() {
  export AGENT_REVIEW_GITHUB_LIMIT_WAIT_SECONDS="${AGENT_REVIEW_GITHUB_LIMIT_WAIT_SECONDS:-600}"
  if ! [[ "$AGENT_REVIEW_GITHUB_LIMIT_WAIT_SECONDS" =~ ^(0|[1-9][0-9]{0,3})$ ]]; then
    die "AGENT_REVIEW_GITHUB_LIMIT_WAIT_SECONDS='$AGENT_REVIEW_GITHUB_LIMIT_WAIT_SECONDS' is not a whole number of seconds from 0 to 9999 (review.github_call_limit.max_wait_seconds)."
  fi
  # The workflow says how long its job may run; without that, the 20 minutes this script was first written for.
  AGENT_REVIEW_JOB_MINUTES="${AGENT_REVIEW_JOB_MINUTES:-20}"
  if ! [[ "$AGENT_REVIEW_JOB_MINUTES" =~ ^[1-9][0-9]{0,2}$ ]]; then
    die "AGENT_REVIEW_JOB_MINUTES='$AGENT_REVIEW_JOB_MINUTES' is not a whole number of minutes from 1 to 999 (the review job's timeout-minutes)."
  fi
}

# call_limit_until <seconds kept free>: no wait ends later than the job's time minus what must still fit after it.
call_limit_until() {
  local started
  started="$(cat "$AGENT_REVIEW_CALL_LIMIT_STATE/started")" || die "GitHub's call limit: $AGENT_REVIEW_CALL_LIMIT_STATE/started cannot be read."
  AGENT_REVIEW_CALL_LIMIT_UNTIL=$(( started + AGENT_REVIEW_JOB_MINUTES * 60 - CALL_LIMIT_SETUP_SECONDS - CALL_LIMIT_CLOSING_SECONDS - $1 ))
  # What a caller adds to its own time limit on a call, so that the wait inside it is not cut; two probes included.
  AGENT_REVIEW_CALL_LIMIT_EXTRA_SECONDS=$(( AGENT_REVIEW_GITHUB_LIMIT_WAIT_SECONDS + 120 ))
  export AGENT_REVIEW_CALL_LIMIT_UNTIL AGENT_REVIEW_CALL_LIMIT_EXTRA_SECONDS
}

# call_limit_missing: what this run lacks to handle the limit, or nothing.
call_limit_missing() {
  local name
  for name in agent-review-call-limit.py agent_review_call_limit_rules.py gh_backoff.py; do
    [[ -f "$CALL_LIMIT_DIR/$name" ]] || { printf '%s is not beside agent-review-call-limit.sh' "$name"; return 0; }
  done
  for name in GITHUB_REPOSITORY GITHUB_RUN_ID PR_NUMBER REVIEW_SHA; do
    [[ -n "${!name:-}" ]] || { printf '%s is not set' "$name"; return 0; }
  done
  command -v gh > /dev/null || printf 'gh is not on the PATH'
}

call_limit_start() {
  local missing
  [[ "$MODE" == "cascade" ]] || return 0
  missing="$(call_limit_missing)"
  if [[ -n "$missing" ]]; then
    log "GitHub's call limit: $missing, so a refused call fails at once in this run."
    return 0
  fi
  call_limit_settings
  # A review that judges a changed description again runs the script a second time: the same job, the same waits.
  if [[ ! -f "${AGENT_REVIEW_CALL_LIMIT_STATE:-/nonexistent}/started" ]]; then
    AGENT_REVIEW_CALL_LIMIT_STATE="$(agent_review_mktemp directory call-limit)" || exit 1
    mkdir "$AGENT_REVIEW_CALL_LIMIT_STATE/bin"
    printf '#!/usr/bin/env bash\nexec %q -I %q call "$@"\n' "$AGENT_REVIEW_PYTHON" "$CALL_LIMIT_DIR/agent-review-call-limit.py" \
      > "$AGENT_REVIEW_CALL_LIMIT_STATE/bin/gh"
    chmod +x "$AGENT_REVIEW_CALL_LIMIT_STATE/bin/gh"
    date +%s > "$AGENT_REVIEW_CALL_LIMIT_STATE/started"
    export AGENT_REVIEW_CALL_LIMIT_STATE PATH="$AGENT_REVIEW_CALL_LIMIT_STATE/bin:$PATH"
  fi
  # A second pass has its own reviewers still to come.
  rm -f -- "$AGENT_REVIEW_CALL_LIMIT_STATE/reviewed"
  call_limit_until "$AGENT_REVIEW_TOTAL_TIMEOUT_SECONDS"
  trap 'call_limit finish "$?"' EXIT
}

# call_limit_show: the waits and refusals since the last time, on the job log.
call_limit_show() {
  local total
  [[ -f "$AGENT_REVIEW_CALL_LIMIT_STATE/log" ]] || return 0
  total="$(wc -l < "$AGENT_REVIEW_CALL_LIMIT_STATE/log")"
  tail -n "+$(( CALL_LIMIT_SHOWN + 1 ))" "$AGENT_REVIEW_CALL_LIMIT_STATE/log" | sed "s/^/[agent-review] GitHub's call limit: /" >&2
  CALL_LIMIT_SHOWN="$(( total ))"
}

call_limit_reviewers() {
  call_limit_show
  if compgen -G "$AGENT_REVIEW_CALL_LIMIT_STATE/refused-*" > /dev/null; then
    die "GitHub's call limit refused a read of this review and the wait for its reset did not fit (above), so no reviewer is started."
  fi
  export AGENT_REVIEW_CALL_LIMIT_UNTIL=0 AGENT_REVIEW_CALL_LIMIT_EXTRA_SECONDS=0
}

call_limit_waited() {
  local total=0 wait
  if [[ -f "$AGENT_REVIEW_CALL_LIMIT_STATE/waits" ]]; then
    while read -r wait; do total=$(( total + wait )); done < "$AGENT_REVIEW_CALL_LIMIT_STATE/waits"
  fi
  printf '%s\n' "$total"
}

call_limit_finish() {
  call_limit_show || log "GitHub's call limit: the waits of this review could not be shown."
  if ! "$AGENT_REVIEW_PYTHON" -I "$CALL_LIMIT_DIR/agent-review-call-limit.py" finish "$1"; then
    echo "::error title=Agent Review ended without a word on the pull request::agent-review-call-limit.py finish $1 failed (above); when the pull request shows no verdict, run this job again."
  fi
  rm -rf -- "$AGENT_REVIEW_CALL_LIMIT_STATE" || log "GitHub's call limit: $AGENT_REVIEW_CALL_LIMIT_STATE stays behind."
}

call_limit() {
  if [[ "$1" == start ]]; then
    call_limit_start
  elif [[ -z "${AGENT_REVIEW_CALL_LIMIT_STATE:-}" ]]; then
    [[ "$1" != waited ]] || echo 0
  elif [[ "$1" == publish ]]; then
    # From here a review that ends early has a verdict it could not publish; before, it was not reviewed.
    : > "$AGENT_REVIEW_CALL_LIMIT_STATE/reviewed"
    call_limit_until 0
  else
    "call_limit_$1" "${@:2}"
  fi
}
