# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 14 of 25 (status-and-actionable). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Print the stranded record a previous stop left behind
# Split out of cmd_status for the size cap (#1489) and called in place, so it runs in cmd_status's scope.
_status_report_stranded() {
  if [[ -e "$STRANDED_FILE" || -L "$STRANDED_FILE" ]]; then
    # Before the running/not-running line, because "not running" is exactly
    # what this state can look like while a child is still alive.
    # stderr AND a non-zero exit, because this IS a failure state: reporting it
    # only on stdout while returning success meant every scripted consumer read
    # a healthy daemon while children might still be alive (review of
    # hstack#1592).
    stranded_status=1
    printf 'STRANDED: a previous stop left children unaccounted for (%s)\n' "$STRANDED_FILE" >&2
    # CHECKED here for the same reason as in the refusal: "and I cannot read
    # it either" is itself what an operator needs to know (review of
    # hstack#1592).
    if ! cat "$STRANDED_FILE" >&2; then
      printf 'and the record itself could not be read; inspect %s directly\n' "$STRANDED_FILE" >&2
    fi
  fi
  return 0
}


cmd_watch() {
  local sub="${1:-list}"
  shift || true
  case "$sub" in
    add)
      _watch_add "$@"
      ;;
    remove|rm)
      _watch_remove "$@"
      ;;
    list|ls|"")
      if [[ -s "$WATCHFILE" ]]; then
        cat "$WATCHFILE"
      else
        echo "(empty — drives every open PR)"
      fi
      ;;
    *)
      printf 'usage: %s watch {add|remove|list} [pr...]\n' "$0" >&2
      exit 1
      ;;
  esac
}

# Remove PRs from the explicit watch set
# Split out of cmd_watch for the size cap (#1489) and called in place, so it runs in cmd_watch's scope.
_watch_remove() {
  [[ $# -gt 0 ]] || { echo "usage: $0 watch remove <pr> [<pr>...]" >&2; exit 1; }
  for pr in "$@"; do
    if [[ -s "$WATCHFILE" ]]; then
      grep -vx "$pr" "$WATCHFILE" >"${WATCHFILE}.tmp" || true
      mv "${WATCHFILE}.tmp" "$WATCHFILE"
    fi
  done
  cmd_watch list
  return 0
}


# Add PRs to the explicit watch set
# Split out of cmd_watch for the size cap (#1489) and called in place, so it runs in cmd_watch's scope.
_watch_add() {
  [[ $# -gt 0 ]] || { echo "usage: $0 watch add <pr> [<pr>...]" >&2; exit 1; }
  for pr in "$@"; do
    grep -qx "$pr" "$WATCHFILE" 2>/dev/null || printf '%s\n' "$pr" >>"$WATCHFILE"
  done
  sort -u -o "$WATCHFILE" "$WATCHFILE"
  cmd_watch list
  return 0
}


# _step_back_classify <pr_number>
#
# Called by ``is_actionable`` AFTER it has classified a verdict as
# FAIL. Resolves the current head SHA, finds the matching
# ``## Agent Review`` comment, hands the body to ``python3 -m
# hstack.registry detect-step-back`` (which also records the verdict
# idempotently), and routes the answer back through globals.
#
# Returns 0 (step-back fired) only when the detector responded with
# ``{"signal": "step_back", ...}`` AND we successfully extracted the
# body / trigger / fp into STEP_BACK_BODY / STEP_BACK_TRIGGER /
# STEP_BACK_FP. In every other case (registry unavailable, env-var
# kill-switch, gh probe failure, no matching verdict comment,
# detector exit ≠ 0, signal != step_back) we return non-zero so
# ``is_actionable`` falls through to the existing FAIL classification.
#
# The function never raises and never blocks the daemon — step-back
# is an optimisation; FAIL is still safe to fall back to.
_step_back_classify() {
  local pr="$1"
  STEP_BACK_BODY=""
  STEP_BACK_TRIGGER=""
  STEP_BACK_FP=""

  if [[ -z "$REGISTRY_DAEMON_ID" ]]; then
    return 1
  fi
  if [[ "${HSTACK_DAEMON_STEPBACK_DISABLED:-0}" == "1" ]]; then
    return 1
  fi

  local head_sha
  if ! head_sha=$("$GH" pr view "$pr" --repo "$REPO" --json headRefOid --jq '.headRefOid' 2>&1); then
    log_err "_step_back_classify: PR #$pr — gh pr view headRefOid failed: $(_clip_for_log "$head_sha")"
    return 1
  fi
  head_sha="$(printf '%s' "$head_sha" | tr -d '[:space:]')"
  if [[ -z "$head_sha" ]]; then
    return 1
  fi

  # Most recent ``## Agent Review`` comment whose body embeds this SHA.
  # Pagination is OLDEST-first; @base64 each body so newlines in the
  # finding text cannot fragment the per-row output, and ``tail -n1``
  # picks the latest match. (Plain ``.body`` here would join multi-line
  # bodies onto adjacent rows and ``tail -n1`` would return the trailing
  # line of one comment, not the most recent matching comment.)
  local bodies_b64 latest_b64 verdict_body __r__step_back_verdict_body='' __r__step_back_detect=''
  _step_back_verdict_body
  [[ -z "$__r__step_back_verdict_body" ]] || return "$__r__step_back_verdict_body"

  _step_back_detect
  [[ -z "$__r__step_back_detect" ]] || return "$__r__step_back_detect"
  return 0
}

# Ask the registry whether the verdict is a step-back signal and keep its rendered body, trigger and
# fingerprint
# Split out of _step_back_classify for the size cap (#1489) and called in place, so it runs in
# _step_back_classify's scope.
_step_back_detect() {
  local detect_json detect_rc=0
  detect_json=$(printf '%s' "$verdict_body" | _registry_call detect-step-back \
    --daemon-id "$REGISTRY_DAEMON_ID" --pr "$pr" 2>&1) || detect_rc=$?
  if (( detect_rc != 0 )); then
    log_err "_step_back_classify: PR #$pr — registry detect-step-back exit ${detect_rc}: $(_clip_for_log "$detect_json")"
    __r__step_back_detect=1
    return 0
  fi

  local signal
  signal=$(printf '%s' "$detect_json" | jq -r '.signal // "none"' 2>/dev/null)
  if [[ "$signal" != "step_back" ]]; then
    __r__step_back_detect=1
    return 0
  fi

  STEP_BACK_BODY=$(printf '%s' "$detect_json" | jq -r '.body // ""' 2>/dev/null)
  STEP_BACK_TRIGGER=$(printf '%s' "$detect_json" | jq -r '.trigger // ""' 2>/dev/null)
  STEP_BACK_FP=$(printf '%s' "$detect_json" | jq -r '.fp // ""' 2>/dev/null)
  if [[ -z "$STEP_BACK_BODY" ]]; then
    # Detector said step_back but didn't render a body — shouldn't
    # happen; treat as no-signal so we don't post an empty comment.
    log_err "_step_back_classify: PR #$pr — detector returned step_back without a rendered body; falling back to FAIL"
    STEP_BACK_TRIGGER=""
    STEP_BACK_FP=""
    __r__step_back_detect=1
    return 0
  fi
  return 0
}


# The latest Agent Review verdict body for the head SHA, decoded
# Split out of _step_back_classify for the size cap (#1489) and called in place, so it runs in
# _step_back_classify's scope.
_step_back_verdict_body() {
  if ! bodies_b64=$("$GH" api --paginate "repos/$REPO/issues/$pr/comments" \
    --jq ".[] | select(.user.login == \"github-actions[bot]\" or .user.login == \"github-actions\") | select(.body | contains(\"## Agent Review\") and contains(\"${head_sha}\")) | .body | @base64" 2>&1); then
    log_err "_step_back_classify: PR #$pr — gh api comments failed: $(_clip_for_log "$bodies_b64")"
    __r__step_back_verdict_body=1
    return 0
  fi
  if [[ -z "$bodies_b64" ]]; then
    # No verdict comment for the current SHA yet — nothing to step
    # back on. (Caller falls through to FAIL, which is correct: the
    # rollup said FAILURE but the comment hasn't propagated.)
    __r__step_back_verdict_body=1
    return 0
  fi
  latest_b64=$(printf '%s' "$bodies_b64" | tail -n1)
  if ! verdict_body=$(printf '%s' "$latest_b64" | base64 -d 2>/dev/null); then
    log_err "_step_back_classify: PR #$pr — base64 decode of verdict body failed"
    __r__step_back_verdict_body=1
    return 0
  fi
  if [[ -z "$verdict_body" ]]; then
    __r__step_back_verdict_body=1
    return 0
  fi
  return 0
}


# _handle_step_back_required <pr_number>
#
# Posts the rendered ``USER DECISION REQUIRED`` body via ``gh pr
# comment`` and marks the PR blocked in the registry. Skips both
# steps when STEP_BACK_BODY is empty (shouldn't happen — that means
# the dispatcher entered STEP_BACK_REQUIRED without
# ``_step_back_classify`` having set the globals).
#
# Idempotency: every subsequent poll sees USER DECISION REQUIRED at
# the top of the comment thread, so ``is_actionable``'s USERBLOCKED
# branch fires first on the next iteration and we never re-post.
_handle_step_back_required() {
  local pr="$1"
  if [[ -z "$STEP_BACK_BODY" ]]; then
    log_err "loop: PR #$pr STEP_BACK_REQUIRED but body is empty — skipping escalation (bug in _step_back_classify)"
    return 1
  fi
  local _step_back_gh_out
  _step_back_gh_out="$("$GH" pr comment "$pr" --repo "$REPO" --body "$STEP_BACK_BODY" 2>&1)" || {
    log_err "loop: PR #$pr STEP_BACK comment post failed; will retry next poll: $(_clip_for_log "$_step_back_gh_out")"
    return 1
  }
  log "loop: PR #$pr STEP_BACK escalated trigger=$STEP_BACK_TRIGGER fp=$STEP_BACK_FP"
  if [[ -n "$REGISTRY_DAEMON_ID" ]]; then
    _registry_safe_call pr-blocked \
      --daemon-id="$REGISTRY_DAEMON_ID" \
      --pr="$pr" \
      --reason="step_back:${STEP_BACK_TRIGGER}:${STEP_BACK_FP}" \
      --on-user-decision >/dev/null || true
  fi
  return 0
}

# is_actionable <pr_number>
# stdout: PASS | FAIL | CI_FAILED | CI_FAILED_INFRA | INPROGRESS | USERBLOCKED
#         | STALE | STEP_BACK_REQUIRED | SKIP
#
# Classification ladder (first match wins):
#   USERBLOCKED — newest USER DECISION REQUIRED comment has no later real-user reply.
#                 Daemon must NOT drive (would burn tokens on blocked PR).
#   STALE       — branch base needs merging (mergeable=CONFLICTING || mergeStateStatus
#                 in DIRTY/BEHIND).
#   INPROGRESS  — Agent PR Review is IN_PROGRESS or QUEUED. Wait.
#   PASS        — Agent PR Review succeeded AND mergeStateStatus=CLEAN. Drive merge.
#   FAIL        — Agent PR Review's conclusion is FAILURE. Drive fix-and-push.
#   CI_FAILED_INFRA — Phase 3d. Some CI gate BEFORE Agent PR Review failed AND the
#                 failure is classified as infra-cause (ENOSPC, runner offline,
#                 queue eviction, pre-test step failure, etc.). The daemon will
#                 ``gh run rerun --failed`` instead of spawning an LLM session,
#                 capped by a SEPARATE counter (``$INFRA_RETRY_CAP``) so a bad
#                 runner can't park healthy PRs on the LLM-burning CODE budget.
#   CI_FAILED   — Some CI gate BEFORE Agent PR Review failed (lint, typecheck, drift,
#                 shell-lint, real test failure, etc.) and the failure is NOT
#                 classified as infra. The daemon spawns with a 'diagnose CI failure'
#                 prompt instead of the generic /own-pr, capped by a per-PR retry
#                 counter so direct run/job reruns cannot loop forever on known-
#                 flaky tests even if headRefName lookups flap.
#   SKIP        — None of the above (e.g. all checks passed but Agent PR Review hasn't
#                 reported yet, or the PR is in some transient state). Wait one cycle.
is_actionable() {
  local pr="$1"
  local data
  if ! data=$("$GH" pr view "$pr" --repo "$REPO" --json mergeable,mergeStateStatus,statusCheckRollup,headRefOid 2>&1); then
    log_err "is_actionable: gh pr view failed for #$pr in $REPO — skipping. cause: $(_clip_last_line_for_log "$data" 200)"
    echo "SKIP"; return
  fi
  local mergeable; mergeable=$(echo "$data" | jq -r '.mergeable')
  local state; state=$(echo "$data" | jq -r '.mergeStateStatus')
  # Match the agent-review check by EITHER canonical name. The
  # ``Agent PR Review`` workflow (.github/workflows/agent-pr-review.yml)
  # is the manual-dispatch variant some consumers run; ``agent-review``
  # is the ci.yml job name most consumers actually have on their PRs.
  # Filtering on only one name silently SKIPped every PR on consumers
  # that use the other name (hstack#613 — operator observed three
  # mergeable PRs sitting untouched while the daemon never matched
  # ``agent-review`` against its hardcoded ``Agent PR Review`` filter).
  #
  # Rank-collapse duplicate rollup entries (hstack#620). GitHub's
  # ``statusCheckRollup`` returns one row per workflow-job invocation,
  # so a check that ran twice (e.g. once SKIPPED on the workflow-level
  # path filter, once SUCCESS on the actual job execution) appears as
  # TWO entries with the same ``name``. ``first | .conclusion`` then
  # picks whichever appeared first in the API response — and SKIPPED
  # often wins, leaving the daemon convinced the verdict is "we have
  # no verdict" even though one of the entries actually carries SUCCESS
  # or FAILURE. Collapse by priority:
  #   1. any SUCCESS  → SUCCESS  (a passing verdict was emitted)
  #   2. any FAILURE  → FAILURE  (a failing verdict was emitted)
  #   3. any IN_PROGRESS/QUEUED status → use that status (run still going)
  #   4. fall back to first.{conclusion,status}  (all SKIPPED / single-row case)
  # QTP PR #1981 was the trigger: mergeable+CLEAN+PASS verdict sat
  # un-acted for hours because ``first`` picked a SKIPPED twin entry.
  local review_conclusion
  _rollup_review_conclusion
  local review_status
  _rollup_review_status
  # Pre-review-gate failure detection. Any check whose conclusion is
  # FAILURE BEFORE Agent PR Review runs (lint, typecheck, drift,
  # shell-lint, alembic, anything that ``ci`` job depends on) means
  # Agent PR Review will be skipped and the daemon's classic
  # PASS/FAIL classification leaves the PR stranded forever. The
  # daemon previously dropped these into SKIP and never re-engaged.
  # Now we classify them as CI_FAILED, drive a 'diagnose CI failure'
  # spawn, and cap retries on a stable per-PR branch key (or the
  # lookup-failed sentinel until the branch lookup succeeds) so direct
  # run/job reruns cannot loop forever on a known-flaky test.
  local pre_review_failures
  _rollup_pre_review_failures

  # USERBLOCKED: a USER DECISION REQUIRED comment more recent than the most
  # recent non-agent-pattern comment. Agent-pattern comments (USER DECISION
  # REQUIRED, MEDIUMs deferred, Status update, 🛑, Watching CI, etc.) are
  # NOT user replies — they are agent activity.
  #
  # On gh-api failure we fail CLOSED (treat as USERBLOCKED + log) instead
  # of fail-open: a transient auth / rate-limit / network glitch must NOT
  # let the daemon drive a PR whose newest comment is a USER DECISION
  # REQUIRED escalation (would burn Anthropic tokens on a blocked PR).
  # hstack#492 cycle-1 MEDIUM.
  #
  # ``--paginate`` on both probes (QTP#1813 review MEDIUM): GitHub's
  # /issues/<n>/comments endpoint returns 100 comments per page in
  # oldest-first order. Without pagination, a USER DECISION REQUIRED
  # comment posted past page 1 (PR with > 100 comments) is silently
  # missed and the USERBLOCKED gate falsely opens. With ``--paginate``,
  # ``gh api`` follows ``Link: rel="next"`` headers across all pages
  # and runs ``--jq`` per-page; we accumulate matching ``created_at``
  # lines and ``tail -n1`` to take the latest across the full set
  # (the API's oldest-first ordering across pages preserves the
  # right semantics).
  local last_decision_at last_decision_err last_real_user_reply="" __r__is_actionable_user_block='' __r__is_actionable_review_running='' __r__is_actionable_ci_failure='' __r__is_actionable_by_review=''
  _is_actionable_user_block
  [[ -z "$__r__is_actionable_user_block" ]] || return "$__r__is_actionable_user_block"

  _is_actionable_by_review
  [[ -z "$__r__is_actionable_by_review" ]] || return "$__r__is_actionable_by_review"
  _is_actionable_ci_failure
  [[ -z "$__r__is_actionable_ci_failure" ]] || return "$__r__is_actionable_ci_failure"
  echo "SKIP"
}

# STALE on a conflict, INPROGRESS while Agent Review runs, PASS on a clean pass, FAIL (or STEP_BACK_REQUIRED)
# on a failed review
# Split out of is_actionable for the size cap (#1489) and called in place, so it runs in is_actionable's
# scope.
_is_actionable_by_review() {
  if [[ "$mergeable" == "CONFLICTING" ]] || [[ "$state" == "DIRTY" || "$state" == "BEHIND" ]]; then
    echo "STALE"
    __r__is_actionable_by_review="$?"
    return 0
  fi
  _is_actionable_review_running
  [[ -z "$__r__is_actionable_review_running" ]] || { __r__is_actionable_by_review="$__r__is_actionable_review_running"; return 0; }
  if [[ "$review_conclusion" == "SUCCESS" ]] && [[ "$state" == "CLEAN" ]]; then
    echo "PASS"
    __r__is_actionable_by_review="$?"
    return 0
  fi
  if [[ "$review_conclusion" == "FAILURE" ]]; then
    # Step-Back detection (Phase 5): inspect the verdict comment's
    # findings against the PR's recorded review history. A flip-flop
    # pattern (same fingerprint reappearing across rounds, or a (file,
    # line) finding contradicting itself between cycles N and N-2)
    # short-circuits the FAIL → spawn-LLM path with a USER DECISION
    # REQUIRED escalation instead. Helper resets its globals on every
    # entry and never raises; if it returns non-zero we fall through
    # to the historical FAIL behaviour.
    if _step_back_classify "$pr"; then
      echo "STEP_BACK_REQUIRED"
      __r__is_actionable_by_review="$?"
      return 0
    fi
    echo "FAIL"
    __r__is_actionable_by_review="$?"
    return 0
  fi
  return 0
}
