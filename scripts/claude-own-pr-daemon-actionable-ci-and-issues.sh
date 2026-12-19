# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 15 of 25 (actionable-ci-and-issues). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Classify failed non-review checks: CI_FAILED_INFRA, CI_FAILED under the retry cap, else USERBLOCKED
# Split out of is_actionable for the size cap (#1489) and called in place, so it runs in is_actionable's
# scope.
_is_actionable_ci_failure() {
  # Pre-review-gate failure: SOMETHING in the CI graph upstream of
  # Agent PR Review failed (lint, typecheck, drift, shellcheck,
  # tests). Agent PR Review then skipped, leaving review_conclusion
  # neither SUCCESS nor FAILURE. Honor a per-PR retry cap so
  # transient flakes get a few re-triggers but persistent failures
  # escalate to USERBLOCKED instead of looping forever.
  #
  # Counter is keyed only by PR number. The earlier branch-key design
  # fixed the original per-SHA bug, but review surfaced another split
  # path: retries could accrue under a fallback `lookup-failed` key and
  # then reset when `headRefName` later resolved. One PR has one retry
  # budget; head-branch resolution is informational only. (hstack#520
  # cycle-1 HIGH; hstack#535 follow-up MEDIUMs.)
  (( pre_review_failures > 0 )) || return 0
  _ci_failure_is_infra
  [[ -z "$__r__is_actionable_ci_failure" ]] || return 0
  local branch_raw retry_count_file
  branch_raw=$(resolve_ci_retry_branch_raw "$pr" "is_actionable")
  retry_count_file="$(_ci_retry_count_file "$pr")"
  local prior_retries
  if ! prior_retries=$(read_ci_retry_count "$pr" "is_actionable"); then
    echo "USERBLOCKED"
    __r__is_actionable_ci_failure="$?"
    return 0
  fi
  _ci_failure_retry_cap_gate
  [[ -z "$__r__is_actionable_ci_failure" ]] || return 0
  if (( prior_retries == CI_FAIL_MAX_RETRIES )); then
    log_err "is_actionable: PR #$pr at cap on branch ${branch_raw} ($prior_retries retries) — final CI_FAILED for USER DECISION REQUIRED summary; next poll will be USERBLOCKED."
  fi
  echo "CI_FAILED"
  __r__is_actionable_ci_failure="$?"
  return 0
  return 0
}

# Reopen the budget after a real user reply, then decide what an exhausted budget means
# Split out of _is_actionable_ci_failure for the size cap (#1489) and called in place, so it runs in
# _is_actionable_ci_failure's scope.
_ci_failure_retry_cap_gate() {
  local __r__reopen_retry_budget_after_reply='' __r__retry_cap_exhausted_verdict=''
  _reopen_retry_budget_after_reply
  [[ -z "$__r__reopen_retry_budget_after_reply" ]] || { __r__is_actionable_ci_failure="$__r__reopen_retry_budget_after_reply"; return 0; }
  _retry_cap_exhausted_verdict
  [[ -z "$__r__retry_cap_exhausted_verdict" ]] || { __r__is_actionable_ci_failure="$__r__retry_cap_exhausted_verdict"; return 0; }
  return 0
}


# CI_FAILED_INFRA when the classifier calls the failure infra
# Split out of _is_actionable_ci_failure for the size cap (#1489) and called in place, so it runs in
# _is_actionable_ci_failure's scope.
_ci_failure_is_infra() {
  # Phase 3d: classify before falling through to the CODE-class
  # CI_FAILED path. INFRA-class failures (ENOSPC, runner offline,
  # queue eviction, pre-test step failure) are re-run via
  # ``gh run rerun --failed`` without spawning an LLM session, on
  # their own retry budget (``$INFRA_RETRY_CAP``). When classification
  # returns ``infra``, the helper has already cached the JSON result
  # at ``$STATE_DIR/ci-classification-<pr>`` for drive_pr to consume
  # on the same poll cycle. CODE / UNCERTAIN / UNAVAILABLE all fall
  # through to today's CI_FAILED behavior unchanged.
  local _classification
  _classification=$(_classify_pr_ci_failure "$pr" "$data" "is_actionable" || echo "uncertain")
  if [[ "$_classification" == "infra" ]]; then
    echo "CI_FAILED_INFRA"
    __r__is_actionable_ci_failure="$?"
    return 0
  fi
  return 0
}


# Past the cap: USERBLOCKED once the decision comment exists (posting the fallback one when missing)
# Split out of is_actionable for the size cap (#1489) and called in place, so it runs in is_actionable's
# scope.
_retry_cap_exhausted_verdict() {
  # Cap policy: at the cap we still emit ONE final CI_FAILED so a
  # /own-pr-ci-failed session can post the USER DECISION REQUIRED
  # summary the prompt body promises. drive_pr bumps the counter to
  # CAP+1 before spawning that final session, so the next poll sees
  # ``> CAP`` and the slot is truly USERBLOCKED. Without this final
  # session a persistent pre-review CI failure becomes a daemon-log
  # entry only — operators watching the PR thread see no signal.
  # (hstack#520 cycle-2 MEDIUM-1.)
  if (( prior_retries > CI_FAIL_MAX_RETRIES )); then
    if [[ -z "$last_decision_at" ]]; then
      if post_ci_retry_cap_fallback_comment "$pr" "$branch_raw" "$pre_review_failures" "is_actionable"; then
        echo "USERBLOCKED"
        __r__retry_cap_exhausted_verdict="$?"
        return 0
      fi
      # Comment post failed (gh down / rate-limited / auth) AND no
      # USER DECISION REQUIRED marker exists. Advancing to USERBLOCKED
      # here would silently drop the PR with zero PR-thread signal —
      # the exact log-only exhausted state hstack#535 set out to
      # eliminate. Returning SKIP keeps the PR actionable so the next
      # poll cycle re-attempts the comment post; the helper already
      # logged the gh failure cause, and this site logs the deferred
      # USERBLOCKED advancement explicitly.
      log_err "is_actionable: PR #$pr fallback USER DECISION REQUIRED comment post failed; staying in actionable state (SKIP) so the next poll retries the post — operator visibility on the PR thread must precede USERBLOCKED."
      echo "SKIP"
      __r__retry_cap_exhausted_verdict="$?"
      return 0
    fi
    log_err "is_actionable: PR #$pr has $pre_review_failures CI failure(s) on branch ${branch_raw} after $prior_retries retries — fully USERBLOCKED (USER DECISION REQUIRED already posted by the cap-reached session)."
    echo "USERBLOCKED"
    __r__retry_cap_exhausted_verdict="$?"
    return 0
  fi
  return 0
}


# A real user reply after the cap's USER DECISION REQUIRED reopens the CI_FAILED retry budget
# Split out of is_actionable for the size cap (#1489) and called in place, so it runs in is_actionable's
# scope.
_reopen_retry_budget_after_reply() {
  if (( prior_retries > CI_FAIL_MAX_RETRIES )) && [[ -n "$last_decision_at" ]] && [[ -n "$last_real_user_reply" ]] && [[ "$last_real_user_reply" > "$last_decision_at" ]]; then
    if ! clear_ci_retry_state "$pr" "is_actionable"; then
      log_err "is_actionable: PR #$pr saw a real user reply after USER DECISION REQUIRED but could not clear exhausted retry state — refusing to reopen the CI_FAILED loop until the state dir is repaired."
      echo "USERBLOCKED"
      __r__reopen_retry_budget_after_reply="$?"
      return 0
    fi
    log_err "is_actionable: PR #$pr saw a real user reply after USER DECISION REQUIRED — reopening the CI_FAILED retry budget from exhausted state."
    prior_retries=0
  fi
  return 0
}


# INPROGRESS while Agent Review runs, clearing the CI retry state first
# Split out of is_actionable for the size cap (#1489) and called in place, so it runs in is_actionable's
# scope.
_is_actionable_review_running() {
  if [[ "$review_status" == "IN_PROGRESS" || "$review_status" == "QUEUED" ]]; then
    if ! clear_ci_retry_state "$pr" "is_actionable"; then
      log_err "is_actionable: PR #$pr continuing after retry-state cleanup failure while Agent PR Review is $review_status; stale counter/cache state may affect a future CI_FAILED classification until the state dir is repaired."
    fi
    # Phase 3d: CI made it past the pre-review gate, so any earlier
    # infra-class failures on this PR are fully resolved. Reset the
    # infra counter so a future blip on a later commit gets a fresh
    # $INFRA_RETRY_CAP budget.
    if ! clear_ci_infra_retry_state "$pr" "is_actionable"; then
      log_err "is_actionable: PR #$pr continuing after infra-retry-state cleanup failure while Agent PR Review is $review_status; stale infra counter may shorten the next CI_FAILED_INFRA budget until the state dir is repaired."
    fi
    echo "INPROGRESS"
    __r__is_actionable_review_running="$?"
    return 0
  fi
  return 0
}


# USERBLOCKED while a USER DECISION REQUIRED marker has no later real user reply (fail closed on a lookup
# error)
# Split out of is_actionable for the size cap (#1489) and called in place, so it runs in is_actionable's
# scope.
_is_actionable_user_block() {
  if ! last_decision_at=$("$GH" api --paginate "repos/$REPO/issues/$pr/comments" \
    --jq '.[] | select(.body | startswith("USER DECISION REQUIRED") or startswith("🛑") or contains("DECISION REQUIRED")) | .created_at' 2>&1); then
    last_decision_err="$last_decision_at"
    log_err "is_actionable: gh api comments failed for #$pr in $REPO — fail-CLOSED (USERBLOCKED). cause: $(_clip_last_line_for_log "$last_decision_err" 200)"
    echo "USERBLOCKED"
    __r__is_actionable_user_block="$?"
    return 0
  fi
  last_decision_at="$(printf '%s' "$last_decision_at" | tail -n1)"
  if [[ -n "$last_decision_at" ]]; then
    if ! last_real_user_reply=$("$GH" api --paginate "repos/$REPO/issues/$pr/comments" \
      --jq '.[] | select(.user.login != "github-actions[bot]") | select((.body | startswith("USER DECISION REQUIRED")) | not) | select((.body | startswith("MEDIUMs deferred to")) | not) | select((.body | startswith("Status update")) | not) | select((.body | startswith("🛑")) | not) | select((.body | startswith("Watching CI")) | not) | select((.body | startswith("Re-running")) | not) | select((.body | startswith("Deferring to")) | not) | select((.body | contains("DECISION REQUIRED")) | not) | select((.body | startswith("AGENT HANDOFF")) | not) | select((.body | startswith("User sign-off")) | not) | .created_at' 2>&1); then
      log_err "is_actionable: gh api comments (real-user-reply probe) failed for #$pr in $REPO — fail-CLOSED (USERBLOCKED). cause: $(_clip_last_line_for_log "$last_real_user_reply" 200)"
      echo "USERBLOCKED"
      __r__is_actionable_user_block="$?"
      return 0
    fi
    last_real_user_reply="$(printf '%s' "$last_real_user_reply" | tail -n1)"
    if [[ -z "$last_real_user_reply" ]] || [[ "$last_real_user_reply" < "$last_decision_at" ]]; then
      echo "USERBLOCKED"
      __r__is_actionable_user_block="$?"
      return 0
    fi
  fi
  return 0
}


# How many non-review checks ended in a terminal failure
# Split out of is_actionable for the size cap (#1489) and called in place, so it runs in is_actionable's
# scope.
_rollup_pre_review_failures() {
  pre_review_failures=$(echo "$data" | jq -r '
    ["FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"] as $terminal_failures
    | [.statusCheckRollup[]
      | select(.name != "Agent PR Review" and .name != "agent-review" and .name != "CI gate")
      | select(.conclusion as $conclusion | $terminal_failures | index($conclusion))]
    | length
  ')
  return 0
}


# The Agent Review status, IN_PROGRESS/QUEUED winning over the first row's
# Split out of is_actionable for the size cap (#1489) and called in place, so it runs in is_actionable's
# scope.
_rollup_review_status() {
  review_status=$(echo "$data" | jq -r '
    [.statusCheckRollup[] | select(.name == "Agent PR Review" or .name == "agent-review")] as $rows
    | if ($rows | any(.status == "IN_PROGRESS" or .status == "QUEUED")) then
        ([$rows[] | select(.status == "IN_PROGRESS" or .status == "QUEUED")] | first | .status)
      else ($rows | first | .status // "none")
      end
  ')
  return 0
}


# The Agent Review conclusion: SUCCESS if any row passed, else FAILURE if any failed, else the first row's
# Split out of is_actionable for the size cap (#1489) and called in place, so it runs in is_actionable's
# scope.
_rollup_review_conclusion() {
  review_conclusion=$(echo "$data" | jq -r '
    [.statusCheckRollup[] | select(.name == "Agent PR Review" or .name == "agent-review")] as $rows
    | if ($rows | any(.conclusion == "SUCCESS")) then "SUCCESS"
      elif ($rows | any(.conclusion == "FAILURE")) then "FAILURE"
      else ($rows | first | .conclusion // "none")
      end
  ')
  return 0
}


# Ultramerge per-PR detection — read the PR's labels via gh and check
# for the literal ``ultramerge`` label. Source of truth for whether a
# given PR's session should include the ``ultramerge`` prompt token.
# Returns 0 (true) when the label is present, 1 (false) otherwise.
# A gh failure is treated as "not ultramerge" so a transient gh
# outage cannot accidentally promote standard PRs to the
# velocity-override mode — but the error gets LOGGED so operators
# can correlate "my ultramerge-labeled PR didn't trigger ultramerge"
# with the specific gh failure (QTP #2262 MEDIUM: silent swallow
# made debugging this opaque).
# Daemon-orchestrated ultramerge HIGH defer.
#
# When a PR has the ``ultramerge`` label AND the latest agent-review
# verdict for the current head SHA shows HIGH ≥ 1, the daemon itself
# (NOT the LLM) opens the follow-up PR, posts the deferral comment
# on the parent, and merges the parent. The LLM is NOT spawned on
# the parent — its next opportunity is on the follow-up branch the
# daemon just created. This closes the recurring failure mode where
# the LLM session ignored the ultramerge instruction in own-pr.md
# and pushed fix commits to the parent's branch instead of opening
# the follow-up (observed today 2026-05-20 on QTP #2292, #2300,
# #2307, KLLM #352 — the operator had to manually merge each one).
#
# Operates entirely via the ``gh`` REST API — no local worktree
# checkout, no git fetch, no race against the existing claim
# infrastructure. Steps:
#
#   1. Resolve main's current tip SHA.
#   2. Create a fresh branch ``<agent>/highs-followup-from-<pr>``
#      at that SHA (single API call).
#   3. Write a ``.followups.d/<parent>-highs.md`` marker file with the
#      deferred HIGH findings text via the contents API — this commit makes
#      the follow-up's diff non-zero against main (otherwise GitHub
#      auto-closes the empty follow-up the second main absorbs the
#      parent's diff via squash-merge). One file per (parent, severity)
#      under ``.followups.d/`` so concurrent defers from different parents
#      never collide on the same ``gh api PUT`` path; see
#      ``.followups.d/README.md``.
#   4. Open the follow-up PR targeting main with the canonical
#      ``Follow-up HIGHs from #<parent>`` title.
#   5. Post the ``HIGHs deferred (ultramerge) to #<followup>`` comment
#      on the parent (canonical first line so the audit-trail search
#      and the recovery script both pick it up).
#   6. Call ``pr-finish-deferred-merge.sh`` to retarget any other
#      stacked children, run preflight, and merge the parent.
#
# Idempotent: if the branch already exists or the follow-up PR
# already exists for this parent, skip the create step and proceed.
# Caller (``drive_pr``) checks for an existing defer comment first
# so this function is typically only invoked on a fresh verdict.
#
# Arg 1: parent PR number.
# Returns 0 on success, non-zero on any step failure (the per-PR
# loop logs the error and the next poll cycle re-evaluates).
_lookup_open_followup_pr_number() {
  local parent_pr="${1:-}" followup_branch="${2:-}"
  if [[ -z "$parent_pr" || -z "$followup_branch" ]]; then
    log_err "_lookup_open_followup_pr_number: parent PR and follow-up branch are both required."
    return 2
  fi
  local followup_pr="" _followup_list_stderr="" _followup_list_rc=0
  gh pr list --repo "$REPO" --state open --head "${followup_branch}" --json number --jq '.[0].number' \
    >/tmp/_followup_pr_stdout_$$ 2>/tmp/_followup_pr_stderr_$$ || _followup_list_rc=$?
  _followup_list_stderr="$(cat /tmp/_followup_pr_stderr_$$ 2>/dev/null || true)"
  rm -f /tmp/_followup_pr_stderr_$$
  followup_pr="$(cat /tmp/_followup_pr_stdout_$$ 2>/dev/null || true)"
  rm -f /tmp/_followup_pr_stdout_$$
  if (( _followup_list_rc != 0 )); then
    log_err "orchestrate-defer: PR #${parent_pr} — follow-up PR lookup failed for branch ${followup_branch} (repo=${REPO} rc=${_followup_list_rc} stderr=$(_clip_for_log "$_followup_list_stderr")); aborting defer."
    return 1
  fi
  printf '%s' "$followup_pr"
}

_lookup_existing_open_issue_by_title() {
  # Issue-based deferral (A1b): the create-or-reuse idempotency key is
  # parent + exact tracking-issue title (NOT branch / head SHA). Return
  # "<number> OPEN" for an existing OPEN title match, or "".
  #
  # Only OPEN matches are reused. A CLOSED tracking issue is a RESOLVED
  # tracker: the real-fix PR auto-produced by a follow-up PR already landed
  # and closed it. Re-pointing a resolved tracker at NEW (different-SHA)
  # findings would silently attach current-head findings to an issue whose
  # body + auto-fix context still describe the OLD, already-fixed findings,
  # and the closed issue would no longer re-trigger a follow-up PR. So a
  # CLOSED-only title match is treated as "no reusable issue": the caller
  # files a FRESH issue and the closed one stays as audit history
  # (hstack#1104 agent-review HIGH). The CLOSED-only case is logged, not
  # silent. OPEN matches: oldest number wins (deterministic on a race).
  local parent_pr="${1:-}" issue_title="${2:-}"
  if [[ -z "$parent_pr" || -z "$issue_title" ]]; then
    log_err "_lookup_existing_open_issue_by_title: parent PR and issue title are both required."
    return 2
  fi

  local _title_list_rc=0 _title_list_stderr="" _title_jq_rc=0 _title_jq_stderr="" title_match="" closed_only_match=""
  gh issue list --repo "$REPO" --state all --search "\"${issue_title}\" in:title" \
    --json number,state,title --limit 30 \
    >/tmp/_followup_title_stdout_$$ 2>/tmp/_followup_title_stderr_$$ || _title_list_rc=$?
  _title_list_stderr="$(cat /tmp/_followup_title_stderr_$$ 2>/dev/null || true)"
  rm -f /tmp/_followup_title_stderr_$$
  if (( _title_list_rc != 0 )); then
    rm -f /tmp/_followup_title_stdout_$$
    log_err "orchestrate-defer: PR #${parent_pr} — tracking-issue title lookup failed for '${issue_title}' (repo=${REPO} rc=${_title_list_rc} stderr=$(_clip_for_log "$_title_list_stderr")); aborting defer to avoid duplicate issue creation."
    return 1
  fi
  title_match="$(
    jq -r --arg title "$issue_title" '
      [ .[] | select(.title == $title and .state == "OPEN") ]
      | sort_by(.number)
      | if length == 0 then "" else (.[0] | "\(.number) \(.state)") end
    ' /tmp/_followup_title_stdout_$$ 2>/tmp/_followup_title_jq_stderr_$$
  )" || _title_jq_rc=$?
  _title_jq_stderr="$(cat /tmp/_followup_title_jq_stderr_$$ 2>/dev/null || true)"
  if (( _title_jq_rc != 0 )); then
    rm -f /tmp/_followup_title_stdout_$$ /tmp/_followup_title_jq_stderr_$$
    log_err "orchestrate-defer: PR #${parent_pr} — tracking-issue title lookup JSON parse failed for '${issue_title}' (repo=${REPO} rc=${_title_jq_rc} stderr=$(_clip_for_log "$_title_jq_stderr")); aborting defer to avoid duplicate issue creation."
    return 1
  fi
  _note_closed_only_title_match
  rm -f /tmp/_followup_title_stdout_$$ /tmp/_followup_title_jq_stderr_$$
  printf '%s' "$title_match"
}

# Log when the title only matches CLOSED issues (a fresh tracker will be filed)
# Split out of _lookup_existing_open_issue_by_title for the size cap (#1489) and called in place, so it runs
# in _lookup_existing_open_issue_by_title's scope.
_note_closed_only_title_match() {
  if [[ -z "$title_match" ]]; then
    # No OPEN match: surface a CLOSED-only match loudly so the deliberate
    # "file fresh, don't re-point a resolved tracker" decision is visible.
    # MUST log to stderr (log_err): this function returns ``title_match`` on
    # stdout via command substitution, so a stdout ``log`` here would be
    # captured into the caller's match value and mis-read as a reuse hit.
    closed_only_match="$(
      jq -r --arg title "$issue_title" '
        [ .[] | select(.title == $title and .state == "CLOSED") ]
        | sort_by(.number) | (.[0].number // "" | tostring)
      ' /tmp/_followup_title_stdout_$$ 2>/dev/null || true
    )"
    if [[ -n "$closed_only_match" && "$closed_only_match" != "null" ]]; then
      log_err "orchestrate-defer: PR #${parent_pr} — tracking-issue title '${issue_title}' has only CLOSED match(es) (e.g. #${closed_only_match}); the prior deferral already resolved, filing a FRESH issue and leaving the closed one as audit history."
    fi
  fi
  return 0
}
