# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 1 of 15: REST path encoding, branch/run probes, and confirming or force-cancelling a run.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

# Encode one untrusted ref name as a single REST path component. Branch names
# may legally contain URL delimiters such as '#' and '|'; interpolating them
# raw can probe a different branch and turn a false 404 into a cancellation.
urlencode_path_component() {
  python3 -I -c 'import sys; from urllib.parse import quote; print(quote(sys.argv[1], safe=""))' "$1"
}

# Count every non-cancelled exact-head PR-CI run. The Actions run index is
# newest-first and can contain arbitrarily many cancelled attempts after an
# older successful/failed verdict. A one-page query can therefore manufacture
# a false coverage gap and rerun a head that already has a verdict.
#
# A workflow_dispatch run counts as coverage ONLY when it was dispatched FOR THIS
# PR. head_sha alone is insufficient: two PRs can share a head SHA (a reused
# branch, or a fork head retargeted onto a different base), and ci.yml resolves
# the lanes+base from the DISPATCHED PR (inputs.pr) — so a dispatch for another
# PR built its checks against the wrong merge base and must NOT suppress this
# PR's recovery. ci.yml's run-name records the PR as ``hstack-manual-pr pr=<N>``
# (github overwrites the REST ``name``/``display_title`` with run-name when set),
# so require that recorded number to equal $pr. A dispatch whose run-name does
# not match this PR is not attributable to it and is correctly excluded.
#
# A CANCELLED run is coverage only when CI fail-fast cancelled it after a job
# failed (hstack#3641): ci.yml cancels its own run when a lane fails, Agent PR
# Review included, so that run DELIVERED its verdict and ends `cancelled` with
# the failed job still `failure`. Counting it as no coverage retriggered the same
# failing head, review included, on every sweep until a new push. A run cancelled
# with no failed job (superseded by a newer head, an operator drain: the
# 2026-07-07 case in sweep 2) stays non-coverage. The jobs are probed only when
# nothing else covers the head; a probe that fails makes coverage indeterminate.
count_non_cancelled_exact_head_ci_runs() {
  local head_sha="$1" pr_num="$2" pr_branch="$3" pr_head_repo="$4" rows kind run_id covered=0
  local -a cancelled=()
  rows="$(gh api "repos/${REPO}/actions/runs?head_sha=${head_sha}&per_page=100" \
    --paginate --slurp \
    | jq -r --arg branch "${pr_branch}" --arg head "${head_sha}" \
      --arg repo "${pr_head_repo}" --argjson pr "${pr_num}" \
      '[.[].workflow_runs[] | select((((.path // "") | split("@")[0]) == ".github/workflows/ci.yml")) | select(.head_branch==$branch) | (.pull_requests // []) as $prs | select((.event=="pull_request" and (any($prs[]?; .number==$pr) or (($prs|length)==0 and .head_sha==$head and ((.head_repository.full_name // "")|ascii_downcase)==($repo|ascii_downcase)))) or (.event=="workflow_dispatch" and .head_sha==$head and ((.display_title // .name // "") == ("hstack-manual-pr pr=" + ($pr|tostring)))))] as $runs | if any($runs[]; .status=="completed" and .conclusion == null) then error("exact-head CI run is completed with a null conclusion; coverage is indeterminate") else [$runs[] | select((.status=="pending" or .status=="queued" or .status=="in_progress" or .status=="requested" or .status=="waiting") or .status=="completed")] | .[] | (if .status=="completed" and .conclusion=="cancelled" then "cancelled" else "covered" end) + "\t" + (.id|tostring) end')" || return 1
  while IFS=$'\t' read -r kind run_id; do
    case "${kind}" in
      covered) covered=$((covered + 1)) ;;
      cancelled) cancelled+=("${run_id}") ;;
      "") ;;
      *) printf 'ci-janitor: unexpected exact-head run classification %q\n' "${kind}" >&2; return 1 ;;
    esac
  done <<<"${rows}"
  if (( covered > 0 || ${#cancelled[@]} == 0 )); then
    printf '%s\n' "${covered}"
    return 0
  fi
  count_failfast_verdict_runs "${cancelled[@]}"
}

# How many of the given cancelled CI runs have a job that concluded `failure`,
# i.e. were cancelled by CI fail-fast after delivering a verdict (hstack#3641).
# Returns 1 when a jobs probe fails: coverage is then indeterminate, never zero.
count_failfast_verdict_runs() {
  local run_id failed count=0
  for run_id in "$@"; do
    failed="$(gh api --paginate "repos/${REPO}/actions/runs/${run_id}/jobs?per_page=100" \
      --jq '.jobs[] | select(.conclusion == "failure") | .id')" || return 1
    if [[ -n "${failed//[[:space:]]/}" ]]; then
      count=$((count + 1))
    fi
  done
  printf '%s\n' "${count}"
}

# GitHub repository owner/name identity is case-insensitive, while API rows use
# canonical casing. A configured lower-case slug must still recognize the same
# repository instead of treating every same-repo PR as fork-headed.
repository_names_equal() {
  local left right
  left="$(printf '%s' "$1" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
  right="$(printf '%s' "$2" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
  [[ "${left}" == "${right}" ]]
}

# A branch-indexed, PR/head-scoped live-run probe is a second, independent
# eventual-consistency guard before rerunning a head. It must also consume every
# page: an old stuck in_progress run can be hidden behind newer completed attempts.
# The workflow_dispatch arm is PR-scoped by the same run-name attribution as
# count_non_cancelled_exact_head_ci_runs (kept identical to avoid drift): a live
# dispatch for a DIFFERENT PR sharing this branch+head must not veto this PR's
# recovery, while a live dispatch for THIS PR still does.
count_inflight_branch_ci_runs() {
  local branch="$1" pr_num="$2" head_sha="$3" pr_head_repo="$4"
  gh api "repos/${REPO}/actions/runs" --method GET \
    -f branch="${branch}" -F per_page=100 \
    --paginate --slurp \
    | jq -r --arg branch "${branch}" --arg head "${head_sha}" \
      --arg repo "${pr_head_repo}" --argjson pr "${pr_num}" \
      '[.[].workflow_runs[] | select((((.path // "") | split("@")[0]) == ".github/workflows/ci.yml")) | select(.head_branch==$branch) | (.pull_requests // []) as $prs | select((.event=="pull_request" and (any($prs[]?; .number==$pr) or (($prs|length)==0 and .head_sha==$head and ((.head_repository.full_name // "")|ascii_downcase)==($repo|ascii_downcase)))) or (.event=="workflow_dispatch" and .head_sha==$head and ((.display_title // .name // "") == ("hstack-manual-pr pr=" + ($pr|tostring))))) | select(.status=="pending" or .status=="queued" or .status=="in_progress" or .status=="requested" or .status=="waiting")] | length'
}

# GitHub deliberately returns 404 for some private-resource authorization
# failures. Before sweep 1 interprets a target-branch 404 as deletion, prove
# that this token can read the SAME branch endpoint for the repository's known
# existing default branch. Cache the base-repository outcome for this tick;
# fork proofs remain per-repository so one fork cannot authenticate another.
branch_api_access_state="unknown"
verify_branch_api_access() {
  local target_repo="${1:-${REPO}}" default_branch default_branch_uri proof_sha
  local cache_base_repo=""
  if repository_names_equal "${target_repo}" "${REPO}"; then
    cache_base_repo="1"
    [[ "${branch_api_access_state}" == "verified" ]] && return 0
    [[ "${branch_api_access_state}" == "failed" ]] && return 1
  fi

  if ! default_branch="$(gh api "repos/${target_repo}" --jq .default_branch 2>"${probe_err}")" || \
      [[ -z "${default_branch}" ]]; then
    printf 'ci-janitor: cannot resolve the known-existing default branch while proving branch-API access for %s: %s\n' \
      "${target_repo}" "$(tr '\n' ' ' < "${probe_err}")" >&2
    [[ -n "${cache_base_repo}" ]] && branch_api_access_state="failed"
    return 1
  fi
  if ! default_branch_uri="$(urlencode_path_component "${default_branch}")"; then
    printf 'ci-janitor: cannot URL-encode default branch %q while proving branch-API access\n' \
      "${default_branch}" >&2
    [[ -n "${cache_base_repo}" ]] && branch_api_access_state="failed"
    return 1
  fi
  if ! proof_sha="$(gh api "repos/${target_repo}/branches/${default_branch_uri}" \
      --jq .commit.sha 2>"${probe_err}")" || \
      [[ ! "${proof_sha}" =~ ^[0-9a-fA-F]{40}$ ]]; then
    printf 'ci-janitor: branch-API access proof FAILED on known-existing default branch %q for %s: %s\n' \
      "${default_branch}" "${target_repo}" "$(tr '\n' ' ' < "${probe_err}")" >&2
    [[ -n "${cache_base_repo}" ]] && branch_api_access_state="failed"
    return 1
  fi
  if [[ -n "${cache_base_repo}" ]]; then
    branch_api_access_state="verified"
  fi
  return 0
}

# Resolve the repository default branch and its current tip as one record.
# Main-CI is a workflow ROLE, not a branch-name contract: consumers may use
# ``trunk`` (or any other legal ref), and an unrelated stale ``main`` must never
# drive supersede decisions. Both the initial decision and the pre-cancel
# revalidation call this helper so a default-branch rename also invalidates the
# snapshot.
resolve_default_branch_head() {
  local default_branch default_branch_uri default_sha
  if ! default_branch="$(gh api "repos/${REPO}" --jq .default_branch 2>"${probe_err}")" || \
      [[ -z "${default_branch}" ]]; then
    printf 'ci-janitor: repository default-branch probe FAILED for %s: %s\n' \
      "${REPO}" "$(tr '\n' ' ' < "${probe_err}")" >&2
    return 1
  fi
  if ! default_branch_uri="$(urlencode_path_component "${default_branch}")"; then
    printf 'ci-janitor: cannot URL-encode repository default branch %q for %s\n' \
      "${default_branch}" "${REPO}" >&2
    return 1
  fi
  if ! default_sha="$(gh api "repos/${REPO}/branches/${default_branch_uri}" \
      --jq .commit.sha 2>"${probe_err}")" || \
      [[ ! "${default_sha}" =~ ^[0-9a-fA-F]{40}$ ]]; then
    printf 'ci-janitor: default-branch head probe FAILED for %s branch %q: %s\n' \
      "${REPO}" "${default_branch}" "$(tr '\n' ' ' < "${probe_err}")" >&2
    return 1
  fi
  printf '%s\t%s\n' "${default_branch}" "${default_sha}"
}

probe_err="$(mktemp)"
trap 'rm -f "${probe_err}" "${JANITOR_LEDGER:-}" "${JANITOR_LEDGER:+${JANITOR_LEDGER}.floor}"' EXIT

# janitor_confirm_completed <run_id> <context> — poll the run (3 reads,
# CI_JANITOR_FORCE_CANCEL_POLL_SECONDS apart, default 5s) until it reads back
# status=completed. GitHub processes cancels ASYNCHRONOUSLY, so an immediate
# readback can race a cancel that IS landing — the short poll absorbs that
# without ever counting an unconfirmed cancel (#4437).
#
# Three-way return, because VERIFIED-LIVE and UNVERIFIABLE are different
# failure classes under the established taxonomy (a failed probe never
# authorises an action: inside a cancel helper it is FATAL to that helper, and
# a sweep-level read is contained by janitor_contain_probe_fault):
#   0 — confirmed completed.
#   1 — probe SUCCEEDED and the run is verifiably still live (async lag or a
#       genuinely surviving run; the caller decides tolerate vs escalate).
#   2 — the readback probe itself FAILED on every attempt (auth/API/network):
#       the run state is UNKNOWN, so no caller may treat it as benign.
janitor_confirm_completed() {
  local run_id="$1" context="$2"
  local poll_secs="${CI_JANITOR_FORCE_CANCEL_POLL_SECONDS:-5}" attempt state confirm_err
  confirm_err="$(mktemp)"
  state=""
  for attempt in 1 2 3; do
    if state="$(gh api "repos/${REPO}/actions/runs/${run_id}" \
        --jq .status 2>"${confirm_err}")"; then
      if [[ "${state}" == "completed" ]]; then
        rm -f "${confirm_err}"
        return 0
      fi
    else
      state=""
    fi
    [[ "${attempt}" -lt 3 ]] && sleep "${poll_secs}"
  done
  _confirm_completed_verdict
}

# The verdict after the last readback: probe failed (2), still live (1) or malformed (2)
# Split out of janitor_confirm_completed for the size cap (#1489) and called in place, so it runs in
# janitor_confirm_completed's scope.
_confirm_completed_verdict() {
  if [[ -z "${state}" ]]; then
    echo "ci-janitor: completed-readback probe FAILED for run ${run_id} (${context}) on every attempt: $(tr '\n' ' ' < "${confirm_err}")" >&2
    rm -f "${confirm_err}"
    return 2
  fi
  case "${state}" in
    pending|queued|in_progress|requested|waiting)
      echo "ci-janitor: run ${run_id} (${context}) still '${state}' after ${attempt} readbacks"
      rm -f "${confirm_err}"
      return 1
      ;;
    *)
      printf 'ci-janitor: completed-readback returned malformed status %q for run %s (%s); cancel outcome is unverifiable\n' \
        "${state}" "${run_id}" "${context}" >&2
      rm -f "${confirm_err}"
      return 2
      ;;
  esac
}


# janitor_force_cancel_still_eligible <run_id> <context> — the caller's
# eligibility re-check, run immediately before a force-cancel. A sweep whose
# cancel is authorised only under decision-time preconditions names a command in
# JANITOR_FORCE_CANCEL_GUARD for the duration of that cancel (exit 0 still
# eligible, 1 no longer eligible with the reason on stdout, else a failed probe).
# The held path's readback poll lasts seconds, long enough for a queued free
# reap to absorb the plain cancel and then START; force-cancelling it would
# spend a preemption the K budget never authorised (hstack#2289
# 07941090d). 0 eligible; 1 no longer eligible (noop, the next tick
# recomputes); a failed probe is fatal, as everywhere else in this script.
janitor_force_cancel_still_eligible() {
  local run_id="$1" context="$2" why rc=0
  why="$("${JANITOR_FORCE_CANCEL_GUARD}")" || rc=$?
  case "${rc}" in
    0) return 0 ;;
    1)
      echo "skip: run ${run_id} (${context}) is no longer eligible, so it is NOT force-cancelled: ${why}"
      return 1
      ;;
    *)
      echo "ci-janitor: pre-force-cancel eligibility probe FAILED for run ${run_id} (${context}, exit ${rc}); refusing to force-cancel blind" >&2
      exit 1
      ;;
  esac
}

# janitor_force_cancel_run <run_id> <context> [refusal_policy] [run_facts] — the
# ESCALATION path for a run a plain cancel cannot kill: a concurrency-HELD
# (pending) run that absorbed the accepted POST as a silent no-op, or the 409
# 'has not yet queued' GitHub-side phantom. force-cancel bypasses
# concurrency-group and hook processing (same endpoint scripts/focus_review.py
# uses for held runs). Returns 0 ONLY on a CONFIRMED completed readback.
#
# Failure handling follows the SAME taxonomy janitor_cancel_run already
# enforces — no new policy (resolves #4982 by applying the established
# one):
#   * REFUSED + run meanwhile completed  -> benign race, return 1 (no-op).
#   * REFUSED + run still live:
#       - refusal_policy=phantom AND the force endpoint repeats the exact
#         "has not yet queued" refusal: tolerated-LOUD, return 1 — the shipped
#         precedent for genuinely immortal GitHub-side zombies. Auth, network,
#         rate-limit, and 5xx force failures remain fatal even after a plain
#         cancel identified the run as a phantom.
#       - refusal_policy=phantom AND sweep 1's run_facts show an old queued
#         run that no job started: return 4, the run is listed
#         (_force_cancel_listed).
#       - default (held/no-op caller): FATAL exit 1 — identical to
#         janitor_cancel_run's "every other still-live cancel failure stays
#         fatal": a permission/auth/API failure that leaves a superseded run
#         holding its slot is a host-maintenance failure and must red the tick.
#   * ACCEPTED but not read back completed after the poll: tolerated-LOUD
#     advisory, return 1 — GitHub committed to the cancel (processing is
#     async); the 180s tick re-verifies, and a false red on normal async lag
#     would be an outage of its own.
janitor_force_cancel_run() {
  local run_id="$1" context="$2" refusal_policy="${3:-fatal}" run_facts="${4:-}"
  local fc_err fc_state force_refusal
  if [[ -n "${DRY_RUN}" ]]; then
    echo "DRY-RUN: would force-cancel run ${run_id} (${context})"
    return 0
  fi
  if [[ -n "${JANITOR_FORCE_CANCEL_GUARD:-}" ]]; then
    janitor_force_cancel_still_eligible "${run_id}" "${context}" || return 1
  fi
  fc_err="$(mktemp)"
  local __r__force_cancel_refused=''
  _force_cancel_refused
  [[ -z "$__r__force_cancel_refused" ]] || return "$__r__force_cancel_refused"
  rm -f "${fc_err}"
  _force_cancel_confirm
}

# Read the accepted force-cancel back: reaped, still live (tolerated) or unknown (fatal)
# Split out of janitor_force_cancel_run for the size cap (#1489) and called in place, so it runs in
# janitor_force_cancel_run's scope.
_force_cancel_confirm() {
  # VERIFIED-LIVE vs UNVERIFIABLE: a readback that
  # PROVES the run still live is async lag — tolerated advisory, next tick
  # re-verifies. A readback that FAILED proves NOTHING; treating it as benign
  # would let an expired credential / API outage report a reaped run that was
  # never verified — probe failures are FATAL everywhere else in this script.
  janitor_confirm_completed "${run_id}" "${context}"
  case $? in
    0)
      echo "force-cancelled: run ${run_id} (${context}) confirmed completed"
      return 0
      ;;
    1)
      echo "tolerated: force-cancel ACCEPTED for run ${run_id} (${context}) and the run verifiably reads still-live (async processing) — NOT counted as reaped; next tick re-verifies"
      return 1
      ;;
    *)
      echo "ci-janitor: force-cancel ACCEPTED for run ${run_id} (${context}) but the completed-readback probe FAILED — the run state is UNKNOWN and the reap cannot be verified" >&2
      exit 1
      ;;
  esac
}


# GitHub refused the force-cancel: a completed run or a tolerated phantom is a no-op, anything else is fatal
# Split out of janitor_force_cancel_run for the size cap (#1489) and called in place, so it runs in
# janitor_force_cancel_run's scope.
_force_cancel_refused() {
  if ! gh api -X POST "repos/${REPO}/actions/runs/${run_id}/force-cancel" \
      >/dev/null 2>"${fc_err}"; then
    force_refusal="$(<"${fc_err}")"
    # Refused. Benign only if the run finished in the race window.
    if ! fc_state="$(gh api "repos/${REPO}/actions/runs/${run_id}" \
        --jq '"\(.status) \(.conclusion // "null")"' 2>>"${fc_err}")"; then
      echo "ci-janitor: force-cancel REFUSED for run ${run_id} (${context}) and the post-refusal status re-fetch ALSO failed: $(tr '\n' ' ' < "${fc_err}")" >&2
      rm -f "${fc_err}"
      exit 1
    fi
    if [[ "${fc_state%% *}" == "completed" ]]; then
      echo "no-op: run ${run_id} (${context}) already completed (status/conclusion: ${fc_state}) — concurrent janitor layer or the run itself beat this force-cancel"
      rm -f "${fc_err}"
      { __r__force_cancel_refused=1; return 0; }
    fi
    _force_cancel_listed
    [[ -z "${__r__force_cancel_refused}" ]] || return 0
    if [[ "${refusal_policy}" == "phantom" ]] \
        && grep -Eiq "${JANITOR_NOT_QUEUED_PATTERN}" <<<"${force_refusal}"; then
      echo "tolerated: force-cancel REFUSED for run ${run_id} (${context}), run stuck '${fc_state}': $(tr '\n' ' ' < "${fc_err}") — GitHub-side phantom class; NOT counted as reaped, next tick retries"
      rm -f "${fc_err}"
      { __r__force_cancel_refused=1; return 0; }
    fi
    echo "ci-janitor: force-cancel REFUSED for run ${run_id} (${context}) and the run is still '${fc_state}': $(tr '\n' ' ' < "${fc_err}") — a superseded run is holding its slot" >&2
    rm -f "${fc_err}"
    exit 1
  fi
  return 0
}

