# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 16 of 25 (orchestrate-defer). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

_followup_branch_has_no_unique_commits_vs_main() {
  local parent_pr="${1:-}" followup_branch="${2:-}" main_sha="${3:-}"
  if [[ -z "$parent_pr" || -z "$followup_branch" || -z "$main_sha" ]]; then
    log_err "_followup_branch_has_no_unique_commits_vs_main: parent PR, follow-up branch, and main SHA are all required."
    return 2
  fi

  local branch_sha="" branch_sha_stderr="" compare_status="" compare_stderr="" _branch_sha_rc=0 _compare_rc=0 __r__followup_branch_head_sha='' __r__followup_branch_compare_status=''
  _followup_branch_head_sha
  [[ -z "$__r__followup_branch_head_sha" ]] || return "$__r__followup_branch_head_sha"

  _followup_branch_compare_status
  [[ -z "$__r__followup_branch_compare_status" ]] || return "$__r__followup_branch_compare_status"
  compare_status="$(printf '%s' "$compare_status" | tr -d '[:space:]')"
  case "$compare_status" in
    identical|ahead)
      return 0
      ;;
    behind|diverged)
      return 1
      ;;
    *)
      log_err "orchestrate-defer: PR #${parent_pr} — compare returned unexpected status '${compare_status}' for existing follow-up branch ${followup_branch} vs main ${main_sha:0:8}; aborting defer."
      return 1
      ;;
  esac
}

# Compare the follow-up branch with main
# Split out of _followup_branch_has_no_unique_commits_vs_main for the size cap (#1489) and called in place, so
# it runs in _followup_branch_has_no_unique_commits_vs_main's scope.
_followup_branch_compare_status() {
  gh api "repos/${REPO}/compare/${branch_sha}...${main_sha}" --jq '.status' \
    >/tmp/_followup_branch_compare_stdout_$$ 2>/tmp/_followup_branch_compare_stderr_$$ || _compare_rc=$?
  compare_stderr="$(cat /tmp/_followup_branch_compare_stderr_$$ 2>/dev/null || true)"
  rm -f /tmp/_followup_branch_compare_stderr_$$
  compare_status="$(cat /tmp/_followup_branch_compare_stdout_$$ 2>/dev/null || true)"
  rm -f /tmp/_followup_branch_compare_stdout_$$
  if (( _compare_rc != 0 )); then
    log_err "orchestrate-defer: PR #${parent_pr} — failed to compare existing follow-up branch ${followup_branch} (${branch_sha:0:8}) against main ${main_sha:0:8} while deciding whether a missing marker can be recreated (repo=${REPO} rc=${_compare_rc} stderr=$(_clip_for_log "$compare_stderr")); aborting defer."
    __r__followup_branch_compare_status=1
    return 0
  fi
  return 0
}


# Resolve the follow-up branch's head SHA, failing on an empty one
# Split out of _followup_branch_has_no_unique_commits_vs_main for the size cap (#1489) and called in place, so
# it runs in _followup_branch_has_no_unique_commits_vs_main's scope.
_followup_branch_head_sha() {
  gh api "repos/${REPO}/git/ref/heads/${followup_branch}" --jq '.object.sha' \
    >/tmp/_followup_branch_sha_stdout_$$ 2>/tmp/_followup_branch_sha_stderr_$$ || _branch_sha_rc=$?
  branch_sha_stderr="$(cat /tmp/_followup_branch_sha_stderr_$$ 2>/dev/null || true)"
  rm -f /tmp/_followup_branch_sha_stderr_$$
  branch_sha="$(cat /tmp/_followup_branch_sha_stdout_$$ 2>/dev/null || true)"
  rm -f /tmp/_followup_branch_sha_stdout_$$
  if (( _branch_sha_rc != 0 )); then
    log_err "orchestrate-defer: PR #${parent_pr} — failed to resolve head SHA for existing follow-up branch ${followup_branch} while deciding whether a missing marker can be recreated (repo=${REPO} rc=${_branch_sha_rc} stderr=$(_clip_for_log "$branch_sha_stderr")); aborting defer."
    __r__followup_branch_head_sha=1
    return 0
  fi
  branch_sha="$(printf '%s' "$branch_sha" | tr -d '[:space:]')"
  if [[ -z "$branch_sha" || "$branch_sha" == "null" ]]; then
    log_err "orchestrate-defer: PR #${parent_pr} — existing follow-up branch ${followup_branch} returned an empty head SHA while deciding whether a missing marker can be recreated; aborting defer."
    __r__followup_branch_head_sha=1
    return 0
  fi
  return 0
}


_resolve_daemon_owner_slug() {
  # Resolve the canonical daemon agent slug used as the tracking-issue
  # ``Owner: <slug>``. This MUST match the slug ``codex-fix-issue.sh``
  # resolves the intake daemon to (``codex_own_pr.state.resolve_daemon_agent``:
  # ``OWN_PR_DAEMON_AGENT`` env, then the configured ``daemon``/``cto`` role),
  # NOT the ``ENV_VAR_PREFIX_LOWER`` fallback ``agent_slug`` carries — those
  # diverge in hstack-self (prefix=``hstack`` but daemon role=``codex``), and
  # an owner intake can't resolve makes the ``deferred-medium`` issue ownerless so
  # no real-fix PR is produced (hstack#1104 agent-review HIGH; #422 fail-closed).
  # Mirrors ``codex-fix-issue.sh::followup_agent_slug`` exactly (default=""
  # so the implicit last-resort ``codex`` fallback in ``resolve_daemon_agent``
  # is NOT used here — an empty result is handled loudly by the caller).
  local repo_root="$1"
  python3 - "$repo_root" <<'PY' || true
import sys
from pathlib import Path

repo_root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(repo_root / "scripts"))

try:
    from codex_own_pr.state import resolve_daemon_agent

    print(resolve_daemon_agent(str(repo_root), default=""))
except Exception as exc:  # surface the cause; an empty result is failed-closed by the caller
    print(f"owner-resolver failed ({type(exc).__name__}): {exc}", file=sys.stderr)
    print("")
PY
}

_daemon_orchestrate_defer() {
  # Parameterised orchestrator: opens a follow-up PR for the deferred
  # findings, posts the canonical deferral comment on the parent
  # (with the parent head SHA classified by the caller — recovery
  # script gates on it), and merges the parent via
  # pr-finish-deferred-merge.sh.
  #
  # Args:
  #   $1: parent PR number
  #   $2: severity mode — one of:
  #         high-ultramerge  — HIGH≥1 + ultramerge label deferral
  #         medium-only      — HIGH=0 + MEDIUM/LOW≥1 (Rule 3 always-defer)
  #   $3: classified head SHA — the SHA the caller resolved when it
  #       parsed the verdict that triggered this defer. The
  #       orchestrator re-reads the live head before stamping the
  #       defer comment and ABORTS if it differs from this value. A
  #       force-push during branch/follow-up creation would otherwise
  #       let the recovery script merge the new head while keying off
  #       a defer comment whose findings reference the old head.
  #       (hstack#772 cycle-2 HIGH.)
  #
  # The MEDIUM-only mode does NOT depend on the ultramerge label:
  # MEDIUM-only verdicts MUST defer-and-merge (Agent PR Review Rule 2/3)
  # regardless of label.
  local pr="$1" mode="$2" classified_head_sha="${3:-}"
  local __r__defer_require_classified_head='' __r__defer_mode_settings='' __r__defer_require_unmoved_head='' __r__defer_post_parent_comment='' __r__defer_verify_tracking_issue='' __r__defer_finish_parent_merge='' __r__defer_track_and_merge=''
  _defer_require_classified_head
  [[ -z "$__r__defer_require_classified_head" ]] || return "$__r__defer_require_classified_head"
  local agent_slug="${OWN_PR_DAEMON_AGENT_SLUG:-${ENV_VAR_PREFIX_LOWER}}"

  # ``agent_slug`` no longer names a follow-up branch (issue-based
  # deferral, A1b, creates no branch), but is retained as a local for
  # signature/debug parity with the prior shape.
  : "${agent_slug:=}"

  # Resolve the tracking-issue OWNER as a COURTESY pointer (recorded in the
  # issue body when available). Medium-defer is codex-free (2026-07-21): a plain
  # ownerless ``deferred-medium`` tracking issue is accepted by the merge gate
  # (no owner/auto-fixer required), so an unresolved owner is NOT a reason to
  # refuse the tracker and fall through to an LLM session (which would spend the
  # exact Codex credit this change removes). An empty slug is fine — the finding
  # is resolved by a normal follow-up PR later. (Parity with the Python daemon,
  # which also no longer fails closed on a missing owner.)
  local owner_slug
  owner_slug="$(_resolve_daemon_owner_slug "$DRIVE_REPO_PATH")"
  owner_slug="$(printf '%s' "$owner_slug" | tr -d '[:space:]')"

  # Per-mode strings used in the tracking-issue title and the defer
  # comment first line. ``defer_first_line`` is the canonical first
  # line that pr-finish-deferred-merge.sh and guarded-gh-pr-merge.sh
  # both key on — DO NOT change without updating those consumers'
  # matchers in lock-step. It is now the ISSUE form (``... to issue #``).
  #
  # ``issue_title`` is the create-or-reuse idempotency key (parent +
  # severity), mirroring the codex daemon's ``issue_title_prefix``.
  #
  # ``verdict_sections`` lists every ``### <SECTION> (N)`` block the
  # findings-extraction pass should pull into the tracking issue and
  # defer comment. ``medium-only`` includes BOTH MEDIUM and LOW — the
  # dispatch in ``drive_pr`` routes LOW-only verdicts (HIGH=0,
  # MEDIUM=0, LOW≥1) into medium-only mode, so the orchestrator must
  # carry LOW findings into the issue too. Without this, a LOW-only
  # verdict would post the generic "(verdict text not available)"
  # fallback instead of the deferred LOW finding. (hstack#772 cycle-3
  # MEDIUM-2.)
  local severity_lc severity_uc defer_first_line issue_title
  local -a verdict_sections=()
  _defer_mode_settings
  [[ -z "$__r__defer_mode_settings" ]] || return "$__r__defer_mode_settings"

  log "orchestrate-defer: PR #$pr mode=${mode} — daemon orchestrating defer (filing deferred-medium tracking issue)"

  # Pull the latest verdict for context. Extract the section block
  # for the relevant severity (HIGH for high-ultramerge, MEDIUM for
  # medium-only). The block extraction is intentionally forgiving —
  # failing to find a section just means the daemon ships the
  # comments without the inline citation, which is acceptable (the
  # verdict comment itself is still cross-linked).
  local verdict_body="" verdict_at_head="" _head_jq_rc=0 _verdict_comments_stderr="" _verdict_jq_stderr="" _verdict_comments_rc=0 _verdict_jq_rc=0
  _defer_fetch_verdict_body
  local findings_block="" _sec_block _sec
  _defer_findings_block
  # Build the deferred-medium tracking-issue body: the deferred findings, the
  # Source SHA, the a follow-up PR flow note, and a link back to the
  # parent PR so the auto-fired real-fix PR has full context.
  # Capture rc/stderr like the surrounding probes instead of swallowing
  # the cause with `2>/dev/null || echo ""`: an auth/rate-limit/network
  # gh failure must be logged loudly, not silently downgraded to the
  # `#<pr>` fallback (hstack#1104 agent-review MEDIUM).
  local _parent_url="" _parent_url_stderr="" _parent_url_rc=0 _parent_ref="#${pr}"
  _defer_parent_ref
  # ``Owner: <slug>`` is REQUIRED — ``codex-fix-issue.sh`` parses it
  # (``^owner\s*:\s*<slug>``, case-insensitive) to resolve the owning daemon
  # before opening the real-fix PR. ``owner_slug`` is the canonical daemon
  # identity, so it canonicalizes to the same slug intake resolves itself to.
  local issue_body
  # bash 3.2's ``$( )`` pre-scan does not skip heredoc bodies, so a LITERAL
  # apostrophe inside the heredoc below opens a quote that runs to the next one
  # and unbalances the whole substitution — the file then fails to parse, at an
  # unrelated later line (hstack#1589). The sentence must stay byte-identical to
  # the Python producer's in ``codex_own_pr/_daemon_orchestrate_defer.py`` (the
  # two emit one artifact, and the watchdog's tracker fixtures assert that
  # text), so the apostrophe is supplied through this variable rather than
  # reworded away. The heredoc is unquoted, so it expands and the emitted bytes
  # are unchanged.
  local _apostrophe="'"
  _defer_issue_body

  # Create-or-reuse the tracking issue. The parent+title idempotency key
  # runs under the caller's (drive_pr's) PR writer lease. An OPEN title
  # match is reused, but its body is FIRST rewritten to the current
  # findings (a reused OPEN issue may have been filed by an earlier,
  # different-SHA attempt, so reusing it as-is would cross-link the
  # current head to stale findings — hstack#1104 agent-review HIGH). A
  # CLOSED-only title match is NOT reused (resolved tracker); only the
  # absence of an OPEN match creates a new issue.
  local issue_number="" issue_title_match="" issue_title_match_state=""
  _defer_track_and_merge
  [[ -z "$__r__defer_track_and_merge" ]] || return "$__r__defer_track_and_merge"
  log "orchestrate-defer: PR #$pr mode=${mode} — daemon defer complete: tracking-issue=#${issue_number}, parent merged"
  return 0
}

# File or reuse the tracker, then cross-link it and merge the parent
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_track_and_merge() {
  local defer_theme="" __r__defer_theme_tracker='' __r__defer_reuse_or_create_issue='' __r__defer_cross_link_and_merge=''
  _defer_theme_tracker
  [[ -z "$__r__defer_theme_tracker" ]] || { __r__defer_track_and_merge="$__r__defer_theme_tracker"; return 0; }
  if [[ -z "$defer_theme" ]]; then
    issue_title_match="$(_lookup_existing_open_issue_by_title "$pr" "$issue_title")" || { __r__defer_track_and_merge=1; return 0; }
    _defer_reuse_or_create_issue
    [[ -z "$__r__defer_reuse_or_create_issue" ]] || { __r__defer_track_and_merge="$__r__defer_reuse_or_create_issue"; return 0; }
  else  # the cross-link quotes the very verdict the theme section recorded (#5519), never the latest by time
    local verdict_body="$verdict_at_head"; findings_block=""; _defer_findings_block
  fi

  _defer_cross_link_and_merge
  [[ -z "$__r__defer_cross_link_and_merge" ]] || { __r__defer_track_and_merge="$__r__defer_cross_link_and_merge"; return 0; }
  return 0
}


# Refuse to defer without the classified head SHA (a force-push could not be detected)
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_require_classified_head() {
  if [[ -z "$classified_head_sha" ]]; then
    log_err "orchestrate-defer: PR #$pr mode=${mode} — caller did not pass the classified head SHA (arg 3). Refusing to dispatch defer; without the classified SHA we cannot detect a mid-orchestration force-push that would defeat the recovery-script SHA guard."
    __r__defer_require_classified_head=2
    return 0
  fi
  return 0
}


# With the head unmoved, post the cross-link, verify the tracker and merge the parent
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_cross_link_and_merge() {
  _defer_require_unmoved_head
  [[ -z "$__r__defer_require_unmoved_head" ]] || { __r__defer_cross_link_and_merge="$__r__defer_require_unmoved_head"; return 0; }
  local parent_head_sha="$classified_head_sha"

  _defer_post_parent_comment
  [[ -z "$__r__defer_post_parent_comment" ]] || { __r__defer_cross_link_and_merge="$__r__defer_post_parent_comment"; return 0; }

  _defer_verify_tracking_issue
  [[ -z "$__r__defer_verify_tracking_issue" ]] || { __r__defer_cross_link_and_merge="$__r__defer_verify_tracking_issue"; return 0; }

  _defer_finish_parent_merge
  [[ -z "$__r__defer_finish_parent_merge" ]] || { __r__defer_cross_link_and_merge="$__r__defer_finish_parent_merge"; return 0; }
  return 0
}


# Reuse the OPEN tracker with the same title (refreshing it), else file a fresh one
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_reuse_or_create_issue() {
  if [[ -n "$issue_title_match" ]]; then
    issue_number="${issue_title_match%% *}"
    issue_title_match_state="${issue_title_match#* }"
    log "orchestrate-defer: PR #$pr — reusing OPEN title-matched tracking issue #${issue_number} (state=${issue_title_match_state}, title=${issue_title}); refreshing its body to the current findings"
    local __r__defer_refresh_reused_issue=''
    _defer_refresh_reused_issue
    [[ -z "$__r__defer_refresh_reused_issue" ]] || { __r__defer_reuse_or_create_issue="$__r__defer_refresh_reused_issue"; return 0; }
    # Medium-defer is codex-free (2026-07-21): there is no auto-fixer workflow to
    # re-fire, so NO retrigger comment is posted — the refreshed OPEN issue is the
    # durable artifact on its own.
  else
    local __r__defer_create_tracking_issue=''
    _defer_create_tracking_issue
    [[ -z "$__r__defer_create_tracking_issue" ]] || { __r__defer_reuse_or_create_issue="$__r__defer_create_tracking_issue"; return 0; }
    log "orchestrate-defer: PR #$pr — filed deferred-medium tracking issue #${issue_number}"
  fi
  return 0
}


# The parent PR's URL for the tracker body, else its #number
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_parent_ref() {
  _parent_url="$(gh pr view "$pr" --repo "$REPO" --json url --jq '.url' \
    2>/tmp/_orchestrate_parent_url_stderr_$$)" || _parent_url_rc=$?
  _parent_url_stderr="$(cat /tmp/_orchestrate_parent_url_stderr_$$ 2>/dev/null || true)"
  rm -f /tmp/_orchestrate_parent_url_stderr_$$
  if (( _parent_url_rc != 0 )); then
    log_err "orchestrate-defer: PR #$pr — parent URL lookup failed (repo=${REPO} rc=${_parent_url_rc} stderr=$(_clip_for_log "$_parent_url_stderr")); tracking-issue body will use the '#${pr}' fallback reference."
  elif [[ -n "$_parent_url" ]]; then
    _parent_ref="$_parent_url"
  fi
  return 0
}


# Merge the parent through pr-finish-deferred-merge.sh, honouring a do-not-merge hold
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_finish_parent_merge() {
  # Merge the parent via the recovery script — it runs preflight,
  # retargets any stacked children, and only merges when everything is
  # green. The defer comment we just posted is what it keys on.
  local finish_script="$DRIVE_REPO_PATH/scripts/pr-finish-deferred-merge.sh"
  if [[ ! -x "$finish_script" ]]; then
    log_err "orchestrate-defer: PR #$pr — pr-finish-deferred-merge.sh missing at ${finish_script}; cannot complete parent merge. Tracking issue #${issue_number} remains open."
    __r__defer_finish_parent_merge=1
    return 0
  fi
  local _finish_output="" _finish_rc=0
  set +e
  _finish_output="$(bash "$finish_script" "$pr" --repo "$REPO" --lease-repo-root "$DRIVE_REPO_PATH" 2>&1)"
  _finish_rc=$?
  set -e
  if [[ -n "$_finish_output" ]]; then
    printf '%s\n' "$_finish_output" | sed "s/^/orchestrate-defer: PR #$pr finish: /" >>"$LOGFILE"
  fi
  if (( _finish_rc != 0 )); then
    if _finish_output_is_do_not_merge_held "$_finish_rc" "$_finish_output"; then
      log "PR #$pr held by do-not-merge (operator hold); skipping merge, will resume if removed."
      __r__defer_finish_parent_merge="$DAEMON_DO_NOT_MERGE_HELD_RC"
      return 0
    fi
    log_err "orchestrate-defer: PR #$pr — pr-finish-deferred-merge.sh exited non-zero; parent NOT merged. Tracking issue #${issue_number} remains open until a later recovery/merge succeeds."
    __r__defer_finish_parent_merge=1
    return 0
  fi
  return 0
}


# Refuse to merge unless the tracker is OPEN/CLOSED and its title names the parent
# Split out of _daemon_orchestrate_defer for the size cap (#1489) and called in place, so it runs in
# _daemon_orchestrate_defer's scope.
_defer_verify_tracking_issue() {
  # Fail-closed gate (hstack#1015, retargeted to issues by A1b): confirm the
  # tracking issue that captures the deferred findings EXISTS (OPEN or CLOSED)
  # and cross-links this parent BEFORE invoking the merge. This mirrors the
  # invariant pr-finish-deferred-merge.sh enforces on the RECOVERY path. On
  # failure we leave the parent OPEN with the defer comment posted, so the
  # recovery script (or operator) can finish once the issue is healthy.
  # CLOSED is accepted: the real-fix PR auto-produced by a follow-up PR already
  # landed and closed the issue (terminal success).
  local _issue_state="" _issue_title="" _is_state_rc=0 _is_title_rc=0 _is_state_err _is_title_err _is_state_stderr="" _is_title_stderr=""
  _is_state_err="$(mktemp 2>/dev/null || echo "/tmp/is_state_err.$$")"
  _is_title_err="$(mktemp 2>/dev/null || echo "/tmp/is_title_err.$$")"
  _issue_state="$(gh issue view "$issue_number" --repo "$REPO" --json state --jq '.state' 2>"$_is_state_err")" || _is_state_rc=$?
  _issue_title="$(gh issue view "$issue_number" --repo "$REPO" --json title --jq '.title' 2>"$_is_title_err")" || _is_title_rc=$?
  _is_state_stderr="$(tr '\n' ' ' < "$_is_state_err" 2>/dev/null || true)"
  _is_title_stderr="$(tr '\n' ' ' < "$_is_title_err" 2>/dev/null || true)"
  rm -f "$_is_state_err" "$_is_title_err"
  if [[ "$_issue_state" != "OPEN" && "$_issue_state" != "CLOSED" ]]; then
    log_err "orchestrate-defer: PR #$pr — tracking issue #${issue_number} is '${_issue_state:-<unresolved>}' (not OPEN/CLOSED) after defer comment (gh state-probe rc=${_is_state_rc}; stderr: ${_is_state_stderr:-<none>}); refusing to merge parent (fail closed, hstack#1015 (A1b)). Parent stays OPEN with the defer comment so the recovery script (or operator) can finish once the issue is healthy."
    __r__defer_verify_tracking_issue=1
    return 0
  fi
  # A theme tracker (theme-medium-trackers PR 4) names no parent: the CLI already read this parent's section back.
  if [[ -n "$defer_theme" && "$_issue_title" != "Deferred MEDIUM findings, theme ${defer_theme}" ]] \
    || [[ -z "$defer_theme" && "$_issue_title" != *"#${pr}"* ]]; then
    log_err "orchestrate-defer: PR #$pr — tracking issue #${issue_number} title '${_issue_title:-<unresolved>}' does not cross-link parent #${pr} (gh title-probe rc=${_is_title_rc}; stderr: ${_is_title_stderr:-<none>}); refusing to merge parent (fail closed, hstack#1015 (A1b))."
    __r__defer_verify_tracking_issue=1
    return 0
  fi
  return 0
}
