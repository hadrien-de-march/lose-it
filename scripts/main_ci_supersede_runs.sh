#!/usr/bin/env bash
# main_ci_supersede_runs.sh — fetch the recent Main CI run list and stamp each
# row with a GROUND-TRUTH ``did_start`` flag, emitting the enriched
# ``{workflow_runs: [...]}`` JSON on stdout for scripts/main_ci_supersede.py.
#
# WHY: the K-bounded supersede canceller counts only runs that OCCUPIED A RUNNER
# (real preemptions) toward its chain — a queued run GitHub auto-cancels never
# pinned the stamp and must not count. GitHub stamps ``run_started_at ==
# created_at`` at creation and only advances it once a runner picks the run up,
# so a run whose start is STRICTLY AFTER creation provably ran, but an
# EQUAL-timestamp cancelled run is ambiguous: EITHER a queued auto-cancel (never
# ran) OR a zero-queue instant start that ran within the same second. A
# timestamp-only reader cannot separate them (#4650:
# misclassifying instant starts as never-started lets the K-bound never fire →
# stamp starvation). Only the per-run jobs API is authoritative, so this helper
# probes jobs for EXACTLY the ambiguous rows — a bounded set: equal-timestamp
# cancelled runs back to the last completion, PLUS the live pre-start rows
# (queued/pending/waiting/requested) whose free-reap-vs-K-bound decision needs a
# ground-truth did_start (hstack#1432 — a same-second instant start
# later gate-held in waiting/requested must be proven started or it is wrongly
# free-reaped past K) — and leaves the cheap, provably-ran rows to jq.
#
# A job a machine TOOK has a ``runner_id`` above 0. ``started_at`` alone proves
# nothing: GitHub stamps it on a job that is still queued, and leaves it on one
# that was cancelled before any machine took it (``runner_id`` null or 0).
#
# It also stamps each live dispatch run the decision may supersede with a
# compare-API ``ancestry`` proof (see the ANCESTRY block below), and adds the
# ``verdict_clock`` object the bound in time is decided on.
#
# Shared by BOTH callers (the push-triggered Main CI Supersede Cancel workflow
# and ci-janitor-sweeps.sh sweep 3) so their did_start signal can never diverge.
#
# Usage: main_ci_supersede_runs.sh <owner/repo> [default-branch]
#   Requires gh authenticated (GH_TOKEN). Fails LOUD (exit 1) on a run-list probe
#   error AND on a per-run jobs-probe error: an unresolvable ambiguous row must
#   never GUESS did_start. Defaulting it to true re-introduces the ~37-min K
#   block when a correlated jobs-API failure hits several equal-timestamp queued
#   auto-cancels at once (#4662); defaulting it to false would drop a real
#   instant-start preemption (#4650). Both callers re-invoke this helper
#   on their next cycle, so aborting defers the cancel one cycle when the API
#   recovers rather than guessing the K-consuming value.
set -euo pipefail

REPO="${1:-${REPO:-}}"
[[ -n "${REPO}" ]] || { echo "main_ci_supersede_runs: <owner/repo> (or \$REPO) is required" >&2; exit 64; }
DEFAULT_BRANCH="${2:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODULE="${SCRIPT_DIR}/main_ci_supersede.py"
[[ -f "${MODULE}" ]] || { echo "main_ci_supersede_runs: decision module missing at ${MODULE}" >&2; exit 1; }

err="$(mktemp)"
trap 'rm -f "${err}"' EXIT

# gh_api_slurp_jq <err_file> <jq_expr> <gh api arguments...>
# — `gh api <args> --paginate --slurp` with <jq_expr> applied by jq AFTERWARDS.
#
# The real gh CLI REFUSES `--slurp` together with `--jq` or `--template`
# ("the `--slurp` option is not supported with `--jq` or `--template`", gh
# 2.87.3) and exits non-zero before it sends a request. A `--paginate --slurp
# --jq` probe therefore never read anything: it failed on EVERY call, and the
# test harness never noticed because its gh stub accepted the flags. <jq_expr>
# sees the SLURPED shape, an array of pages, exactly as it did under `--jq`, and
# `jq -rc` prints what `--jq` printed: strings raw, arrays and objects compact.
# Both stages are checked explicitly; the API diagnostic lands in <err_file> and
# a jq diagnostic is appended after it.
gh_api_slurp_jq() {
  local err_file="$1" jq_expr="$2" pages
  shift 2
  if ! pages="$(gh api "$@" --paginate --slurp 2>"${err_file}")"; then
    return 1
  fi
  if ! jq -rc "${jq_expr}" <<< "${pages}" 2>>"${err_file}"; then
    return 1
  fi
}

# The history pages share the scaler's conditional cache. Jobs/ancestry probes
# keep their existing transport; every history page is still read on every tick.
main_ci_history_jq() {
  local err_file="$1" jq_expr="$2" pages
  shift 2
  if ! pages="$(python3 "${SCRIPT_DIR}/main_ci_cached_pages.py" "$@" 2>"${err_file}")"; then
    return 1
  fi
  jq -rc "${jq_expr}" <<< "${pages}" 2>>"${err_file}"
}

if [[ -z "${DEFAULT_BRANCH}" ]]; then
  if ! DEFAULT_BRANCH="$(gh api "repos/${REPO}" --jq '.default_branch | select(type=="string" and length>0)' 2>"${err}")" || \
      [[ -z "${DEFAULT_BRANCH}" ]]; then
    echo "main_ci_supersede_runs: default-branch probe FAILED for ${REPO}: $(tr '\n' ' ' < "${err}")" >&2
    exit 1
  fi
fi
export DEFAULT_BRANCH

# Base fetch. did_start = provably-ran (run_started_at strictly after created_at)
# — true for the cheap unambiguous case, false otherwise (incl. every ambiguous
# equal-timestamp row, which the probe below may flip to true).
#
# EXHAUSTIVE: GitHub caps a workflow-runs query that includes a ``branch``
# filter at 1,000 results. That cap is unsafe here: rerunning an older row keeps
# its old creation position while advancing ``updated_at``, so a relevant
# cancellation can sit below the capped window and make the K count too small.
# Fetch the unfiltered workflow history (which is not subject to the filtered
# 1,000-row cap), paginate it completely, and select the default branch in jq.
#
# GitHub paginates workflow-run rows by their original creation
# position, but a rerun keeps that position while ``updated_at`` advances. A
# terminal boundary on page 1 therefore does NOT prove page 2 irrelevant: an
# older-created row may have been rerun and cancelled after that boundary. Read
# every retained page first, then sort the complete history by last-attempt
# activity. Anything less can omit a K-consuming cancellation and let the
# decision module cancel past its starvation bound.
if ! all_rows="$(main_ci_history_jq "${err}" \
    '[.[].workflow_runs[] | select(.head_branch == env.DEFAULT_BRANCH) | {
            id, run_attempt: (.run_attempt // 1), head_sha, head_branch, event, status,
            conclusion, created_at, updated_at, run_started_at, display_title,
            did_start: (.run_started_at != null and .run_started_at > .created_at)
          }] | sort_by(
            .updated_at,
            (.status == "completed" and (.conclusion == "cancelled" or .conclusion == null)),
            .id
          ) | reverse' \
    "repos/${REPO}/actions/workflows/main-ci.yml/runs?per_page=100")"; then
  echo "main_ci_supersede_runs: exhaustive Main CI run-list probe FAILED for ${REPO}: $(tr '\n' ' ' < "${err}")" >&2
  exit 1
fi
# THE VERDICT CLOCK (main_ci_verdict_clock.py) is measured on the WHOLE history,
# before the trim below: the newest completed run may be of the other waiting
# line, and it would hide since when this one waits.
if ! verdict_clock="$(jq -c '{workflow_runs: .}' <<<"${all_rows}" \
    | python3 "${SCRIPT_DIR}/main_ci_verdict_clock_read.py" "${REPO}" "${DEFAULT_BRANCH}" 2>"${err}")"; then
  echo "main_ci_supersede_runs: the verdict clock could not be measured for ${REPO}: $(tr '\n' ' ' < "${err}")" >&2
  exit 1
fi
boundary_found=0
if [[ "$(jq '[.[] | select(.status == "completed" and .conclusion != null and .conclusion != "cancelled")] | length' <<<"${all_rows}")" -gt 0 ]]; then
  boundary_found=1
fi
# Completed rows older than the first terminal non-cancelled run are outside the
# cancel chain by definition. Retain EVERY live row even when its last update is
# older than that boundary: sweep 3 still needs those queued/in-progress rows as
# cancellation candidates. Drop only older completed history before asking for
# ambiguous jobs probes, avoiding irrelevant failure-prone API calls without
# hiding a superseded live run.
if [[ "${boundary_found}" -eq 1 ]]; then
  boundary_index="$(jq 'map(.status == "completed" and .conclusion != null and .conclusion != "cancelled") | index(true)' <<<"${all_rows}")"
  all_rows="$(jq --argjson boundary "${boundary_index}" \
    '.[:($boundary + 1)] + [.[$boundary + 1:][] | select(.status != "completed")]' \
    <<<"${all_rows}")"
fi
runs_json="$(jq -c '{workflow_runs: .}' <<<"${all_rows}")"

# Which rows need a jobs probe (ambiguous equal-timestamp cancelled runs)?
if ! ambiguous_ids="$(printf '%s' "${runs_json}" | python3 "${MODULE}" --ambiguous-ids --main-branch "${DEFAULT_BRANCH}" 2>"${err}")"; then
  echo "main_ci_supersede_runs: --ambiguous-ids failed for ${REPO}: $(tr '\n' ' ' < "${err}")" >&2
  exit 1
fi

# Probe jobs for each ambiguous run; collect the ids that actually RAN so we can
# flip their did_start to true. Any run with >=1 job a machine took occupied a
# runner.
ran_ids=()
while IFS= read -r run_id; do
  [[ -z "${run_id}" ]] && continue
  if started_jobs="$(gh_api_slurp_jq "${err}" \
      '[.[].jobs[] | select(.started_at != null and ((has("runner_id") | not) or (.runner_id // 0) > 0))] | length' \
      "repos/${REPO}/actions/runs/${run_id}/jobs?filter=all&per_page=100")"; then
    if [[ "${started_jobs}" -gt 0 ]]; then
      ran_ids+=("${run_id}")
    fi
  else
    # Fail LOUD (exit 1) rather than GUESS did_start on a jobs-probe error
    # (#4662). Defaulting an unresolvable ambiguous row to did_start=true means a
    # correlated jobs-API failure across several equal-timestamp queued
    # auto-cancels counts them ALL toward K, protects the superseded in-progress
    # run, and re-introduces the ~37-min block this module exists to remove.
    # Both callers (the push workflow and ci-janitor sweep 3) re-invoke this
    # helper on their next cycle, so aborting here defers the cancel by one cycle
    # when the API recovers — it never guesses the K-consuming value. Symmetric
    # with the run-list probe above, which also fails loud.
    echo "main_ci_supersede_runs: jobs probe FAILED for run ${run_id} ($(tr '\n' ' ' < "${err}")) — cannot resolve did_start; failing loud so the caller retries next cycle (did_start must never be guessed)" >&2
    exit 1
  fi
done <<< "${ambiguous_ids}"

if [[ "${#ran_ids[@]}" -gt 0 ]]; then
  # Flip did_start=true for the ambiguous rows that provably ran.
  ran_json="$(printf '%s\n' "${ran_ids[@]}" | jq -R 'tonumber' | jq -s '.')"
  runs_json="$(printf '%s' "${runs_json}" \
    | jq -c --argjson ran "${ran_json}" \
        '.workflow_runs |= map(if (.id as $x | $ran | index($x)) != null then .did_start = true else . end)')"
fi

# ANCESTRY (OPERATOR RULING 2026-09-28, main_ci_dispatch_supersede.py): a live
# dispatch run may be cancelled only when its verified SHA is PROVEN a strict
# ancestor of the newest live verification run's. The module names exactly the
# pairs it needs; the compare API answers "ahead" with behind_by 0 only for a
# strict ancestor. A FAILED compare does not abort the helper: it is stamped as
# an error, which the decision reads as "unknown" and KEEPS that one run with
# the reason logged. Never cancelling on unknown ancestry is the safe direction,
# and the push-run decisions must not wait on an unrelated probe.
if ! pairs="$(printf '%s' "${runs_json}" | python3 "${MODULE}" --ancestry-pairs --main-branch "${DEFAULT_BRANCH}" 2>"${err}")"; then
  echo "main_ci_supersede_runs: --ancestry-pairs failed for ${REPO}: $(tr '\n' ' ' < "${err}")" >&2
  exit 1
fi
ancestry_rows="[]"
while IFS=$'\t' read -r run_id base_sha head_sha; do
  [[ -z "${run_id}" ]] && continue
  if answer="$(gh api "repos/${REPO}/compare/${base_sha}...${head_sha}" \
      --jq '[.status, (.behind_by | tostring)] | @tsv' 2>"${err}")"; then
    IFS=$'\t' read -r cmp_status cmp_behind <<< "${answer}"
    strict=false
    if [[ "${cmp_status}" == "ahead" && "${cmp_behind}" == "0" ]]; then
      strict=true
    fi
    row="$(jq -nc --argjson id "${run_id}" --arg of "${head_sha}" --argjson strict "${strict}" \
      '{id: $id, ancestry: {of: $of, strict: $strict}}')"
  else
    reason="compare ${base_sha:0:9}...${head_sha:0:9} failed: $(tr '\n' ' ' < "${err}")"
    echo "main_ci_supersede_runs: ${reason} — keeping dispatch run ${run_id} (ancestry unknown)" >&2
    row="$(jq -nc --argjson id "${run_id}" --arg of "${head_sha}" --arg error "${reason}" \
      '{id: $id, ancestry: {of: $of, error: $error}}')"
  fi
  ancestry_rows="$(jq -c --argjson row "${row}" '. + [$row]' <<< "${ancestry_rows}")"
done <<< "${pairs}"

printf '%s' "${runs_json}" \
  | jq --argjson rows "${ancestry_rows}" --argjson clock "${verdict_clock}" \
      '.workflow_runs |= map(. as $r | ($rows | map(select(.id == $r.id)) | first) as $hit
                                | if $hit then .ancestry = $hit.ancestry else . end)
       | .verdict_clock = $clock'
