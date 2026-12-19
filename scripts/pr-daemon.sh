#!/usr/bin/env bash
set -euo pipefail

PR_NUMBER="${LOSEIT_PR_DAEMON_PR_NUMBER:-}"
STATE_DIR="${LOSEIT_PR_DAEMON_STATE_DIR:-coordination/.pr-daemon}"
STATE_FILE="${STATE_DIR}/state.env"

usage() {
  cat <<'EOF'
Usage:
  scripts/pr-daemon.sh status
  scripts/pr-daemon.sh tick
  scripts/pr-daemon.sh pause
  scripts/pr-daemon.sh resume

Semantics:
  status  Refresh PR state and print it. Does NOT pause the daemon.
  tick    Refresh PR state and print the next required action.
  pause   Persist paused state.
  resume  Persist active state, then run one tick.
EOF
}

ensure_repo_root() {
  git rev-parse --show-toplevel >/dev/null
}

ensure_pr_number() {
  if [[ -z "${PR_NUMBER}" ]]; then
    echo "ERROR: set LOSEIT_PR_DAEMON_PR_NUMBER to the target PR number." >&2
    exit 1
  fi
}

mkdir_state_dir() {
  mkdir -p "${STATE_DIR}"
}

default_state() {
  cat <<EOF
ACTIVE=1
DAEMON_STATE=waiting_for_checks
LAST_HEAD=
LAST_MERGEABLE=
LAST_MERGE_STATE=
LAST_SUMMARY=
UPDATED_AT=
EOF
}

load_state() {
  mkdir_state_dir
  ACTIVE=1
  DAEMON_STATE="waiting_for_checks"
  LAST_HEAD=""
  LAST_MERGEABLE=""
  LAST_MERGE_STATE=""
  LAST_SUMMARY=""
  UPDATED_AT=""
  if [[ ! -f "${STATE_FILE}" ]]; then
    default_state > "${STATE_FILE}"
  fi
  # shellcheck disable=SC1090
  source "${STATE_FILE}"
}

save_state() {
  mkdir_state_dir
  local tmp_file
  tmp_file="$(mktemp "${STATE_FILE}.XXXXXX")"
  {
    printf 'ACTIVE=%q\n' "${ACTIVE}"
    printf 'DAEMON_STATE=%q\n' "${DAEMON_STATE}"
    printf 'LAST_HEAD=%q\n' "${LAST_HEAD}"
    printf 'LAST_MERGEABLE=%q\n' "${LAST_MERGEABLE}"
    printf 'LAST_MERGE_STATE=%q\n' "${LAST_MERGE_STATE}"
    printf 'LAST_SUMMARY=%q\n' "${LAST_SUMMARY}"
    printf 'UPDATED_AT=%q\n' "${UPDATED_AT}"
  } > "${tmp_file}"
  mv "${tmp_file}" "${STATE_FILE}"
}

PR_DAEMON_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_pr_daemon_checks.sh
source "${PR_DAEMON_SCRIPT_DIR}/_pr_daemon_checks.sh"

if [[ -z "${OWN_PR_DAEMON_OPTIONAL_CHECKS:-}" ]]; then
  # The resolver itself returns 0 in every controlled branch
  # (resolver failure, missing config, missing key, ci enabled,
  # ci disabled). Run it without ``|| true`` so any genuinely
  # unhandled non-zero exit (e.g. mktemp failure on a broken host)
  # crashes the daemon at startup with a visible bash error rather
  # than silently leaving the opt-out list empty. hstack#106e.
  OWN_PR_DAEMON_OPTIONAL_CHECKS="$(_derive_optional_checks_from_hstack_yaml)"
fi
OWN_PR_DAEMON_OPTIONAL_CHECKS="${OWN_PR_DAEMON_OPTIONAL_CHECKS:-}"

# The PR-lifecycle half of the state machine: paused, merged, closed,
# draft, conflicting. Sets DAEMON_STATE/LAST_SUMMARY and returns 0 when one
# of them applies; returns 1 so the caller falls through to the checks.
_classify_pr_lifecycle() {
  local merged_at="$1" pr_state="$2" is_draft="$3"
  if [[ "${ACTIVE}" != "1" ]]; then
    DAEMON_STATE="paused"
    LAST_SUMMARY="paused"
  elif [[ -n "${merged_at}" ]]; then
    DAEMON_STATE="merged"
    LAST_SUMMARY="PR merged at ${merged_at}"
  elif [[ "${pr_state}" != "OPEN" ]]; then
    DAEMON_STATE="escalated"
    LAST_SUMMARY="PR state=${pr_state} without merge; inspect before continuing"
  elif [[ "${is_draft}" == "true" ]]; then
    DAEMON_STATE="waiting_for_checks"
    LAST_SUMMARY="PR is draft; waiting for it to be marked ready"
  elif [[ "${LAST_MERGEABLE}" == "CONFLICTING" ]]; then
    DAEMON_STATE="merge_conflict"
    LAST_SUMMARY="Merge conflict blocks head ${LAST_HEAD}"
  else
    return 1
  fi
}

# The CI / review half of the state machine, evaluated only once the PR is
# an open, ready, non-conflicting one.
_classify_pr_checks() {
  local quality="$1" shellcheck="$2" gate="$3" review="$4"
  if _check_terminal_failure "${quality}" \
       || _check_terminal_failure "${shellcheck}" \
       || _check_terminal_failure "${gate}"; then
    DAEMON_STATE="ci_failed"
    LAST_SUMMARY="CI failed on head ${LAST_HEAD} (quality=${quality:-missing} shellcheck=${shellcheck:-missing} gate=${gate:-missing})"
  elif _check_terminal_failure "${review}"; then
    DAEMON_STATE="review_failed"
    LAST_SUMMARY="Agent PR Review failed on head ${LAST_HEAD} (status=${review})"
  elif [[ "${LAST_MERGEABLE}" != "MERGEABLE" ]]; then
    DAEMON_STATE="waiting_for_checks"
    LAST_SUMMARY="PR mergeable=${LAST_MERGEABLE}; waiting on GitHub state for ${LAST_HEAD}"
  elif [[ "${review}" != "SUCCESS" ]]; then
    # Agent PR Review is the only check that's NEVER opt-out — it's
    # a review-required gate that every consumer ships. Stay in
    # waiting_for_checks until the review run completes with SUCCESS,
    # whether the current state is missing (in-flight) or any other
    # non-success status.
    DAEMON_STATE="waiting_for_checks"
    LAST_SUMMARY="Waiting for Agent PR Review on ${LAST_HEAD} (quality=${quality:-missing} shellcheck=${shellcheck:-missing} gate=${gate:-missing} review=${review:-missing})"
  elif [[ "${LAST_MERGE_STATE}" == "CLEAN" ]] \
       && _check_ok_or_optional "${quality}" "${CHECK_QUALITY}" \
       && _check_ok_or_optional "${shellcheck}" "${CHECK_SHELLCHECK}" \
       && _check_ok_or_optional "${gate}" "${CHECK_GATE}"; then
    # Require both signals:
    #   * ``mergeStateStatus == CLEAN`` — GitHub confirms all
    #     branch-protection required checks pass and no review is
    #     requesting changes. This eliminates the rollup-timing race
    #     where a check is briefly missing from the API snapshot.
    #   * ``_check_ok_or_optional`` on the canonical checks — keeps
    #     the failure message specific when the daemon itself spots
    #     a known-bad state and stops asking GitHub to recompute.
    DAEMON_STATE="ready_to_merge"
    LAST_SUMMARY="Checks green and mergeable on ${LAST_HEAD} (quality=${quality:-missing} shellcheck=${shellcheck:-missing} gate=${gate:-missing} review=${review} merge_state=${LAST_MERGE_STATE})"
  else
    DAEMON_STATE="waiting_for_checks"
    LAST_SUMMARY="Waiting for checks on ${LAST_HEAD} (quality=${quality:-missing} shellcheck=${shellcheck:-missing} gate=${gate:-missing} review=${review:-missing} merge_state=${LAST_MERGE_STATE:-missing})"
  fi
}

refresh_from_github() {
  local json
  json="$(gh pr view "${PR_NUMBER}" --json headRefOid,statusCheckRollup,mergeable,mergeStateStatus,state,isDraft,mergedAt)"
  LAST_HEAD="$(printf '%s' "${json}" | jq -r '.headRefOid // ""')"
  LAST_MERGEABLE="$(printf '%s' "${json}" | jq -r '.mergeable // ""')"
  # ``mergeStateStatus`` is GitHub's authoritative signal for branch
  # protection: CLEAN = all required checks pass; BLOCKED = missing
  # or failing required checks; UNSTABLE = non-required checks
  # failing but required pass; BEHIND/DIRTY/DRAFT/HAS_HOOKS/UNKNOWN
  # = various not-ready states. The daemon uses this INSTEAD of
  # heuristically inferring "which checks are required" from
  # ``.hstack.yaml``'s ``templates.ci``. Rationale: the .hstack.yaml
  # heuristic races GitHub rollup timing — a check that is temporarily
  # missing because GitHub hasn't emitted its rollup entry yet looks
  # identical to a check that's permanently optional via consumer
  # opt-out, so the daemon would prematurely flip to ``ready_to_merge``.
  # GitHub computes ``mergeStateStatus`` server-side from actual
  # branch-protection config and doesn't suffer the race.
  # Surfaced by QTP PR #1534's agent-review on the v0.4.20 sync.
  LAST_MERGE_STATE="$(printf '%s' "${json}" | jq -r '.mergeStateStatus // ""')"

  local pr_state is_draft merged_at quality shellcheck gate review
  pr_state="$(printf '%s' "${json}" | jq -r '.state // "OPEN"')"
  is_draft="$(printf '%s' "${json}" | jq -r '.isDraft // false')"
  merged_at="$(printf '%s' "${json}" | jq -r '.mergedAt // ""')"
  quality="$(_resolve_check "${json}" "${CHECK_QUALITY}")"
  shellcheck="$(_resolve_check "${json}" "${CHECK_SHELLCHECK}")"
  gate="$(_resolve_check "${json}" "${CHECK_GATE}")"
  review="$(_resolve_check "${json}" "${CHECK_REVIEW}")"

  _classify_pr_lifecycle "${merged_at}" "${pr_state}" "${is_draft}" \
    || _classify_pr_checks "${quality}" "${shellcheck}" "${gate}" "${review}"

  UPDATED_AT="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
}

print_status() {
  cat <<EOF
pr=${PR_NUMBER}
active=${ACTIVE}
state=${DAEMON_STATE}
head=${LAST_HEAD}
mergeable=${LAST_MERGEABLE}
merge_state=${LAST_MERGE_STATE}
updated_at=${UPDATED_AT}
summary=${LAST_SUMMARY}
EOF
}

cmd_status() {
  load_state
  refresh_from_github
  save_state
  print_status
}

cmd_tick() {
  load_state
  refresh_from_github
  save_state
  print_status
  case "${DAEMON_STATE}" in
    paused|merged|escalated)
      echo "next_action=pause"
      ;;
    ci_failed)
      echo "next_action=inspect_ci_failure"
      ;;
    review_failed)
      echo "next_action=read_latest_agent_review"
      ;;
    merge_conflict)
      echo "next_action=resolve_merge_conflict"
      ;;
    ready_to_merge)
      echo "next_action=merge_pr"
      ;;
    *)
      echo "next_action=wait_and_poll"
      ;;
  esac
}

cmd_pause() {
  load_state
  ACTIVE=0
  DAEMON_STATE="paused"
  LAST_SUMMARY="paused by operator"
  UPDATED_AT="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  save_state
  print_status
}

cmd_resume() {
  load_state
  ACTIVE=1
  UPDATED_AT="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  save_state
  cmd_tick
}

main() {
  ensure_repo_root
  ensure_pr_number
  local cmd="${1:-}"
  case "${cmd}" in
    status) cmd_status ;;
    tick) cmd_tick ;;
    pause) cmd_pause ;;
    resume) cmd_resume ;;
    ""|-h|--help|help)
      usage
      ;;
    *)
      echo "Unknown command: ${cmd}" >&2
      usage >&2
      exit 1
      ;;
  esac
}

main "$@"
