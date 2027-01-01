#!/usr/bin/env bash
# ci-janitor-sweeps.sh — the CI Janitor's four reaping sweeps (Batch 47).
#
# Extracted VERBATIM-in-semantics from .github/workflows/ci-janitor.yml's
# "Reap and retrigger" step so the SAME logic can run in two layers:
#
#   * the scheduled ci-janitor.yml workflow on the `light` runner pool, and
#   * the launchd host fallback (scripts/host-janitor-tick.sh) directly on the
#     CI host — because under pool saturation the scheduled janitor QUEUES
#     15-30+ min behind the very waste it exists to remove (priority
#     inversion, measured 2026-07-07: janitor queued 25 min while superseded
#     runs burned runner slots).
#
# Both layers can tick CONCURRENTLY. Every mutating action is therefore
# race-tolerant:
#
#   * a cancel that fails because the run ALREADY finished (the other layer —
#     or the run itself — beat us) is a logged no-op, detected by re-fetching
#     the run's status after the failed cancel. Any OTHER cancel failure is
#     LOUD and never counted as reaped: #4437 established that a failed cancel
#     counted as reaped claims a slot was freed while the run still burns it.
#     That rule covers ALL cancel sites. Each cancel and rerun runs under the
#     outcome ledger (janitor_guarded): its failure is classified, recorded in
#     a `ci-janitor: outcomes <sweep>` line, and reds the tick at the END, after
#     every sweep has run, instead of ending the tick on the spot. A failed
#     sweep-level READ (a run listing, the open-PR listing, the Main CI head or
#     decision, a sweep-4 per-run probe) is contained the same way
#     (janitor_contain_probe_fault): only what it covered is skipped.
#   * the direct run rerun re-checks the PR's state, head, run count, and
#     cancelled run attempt immediately before acting, so two layers don't
#     double-rerun. PR lifecycle mutation is forbidden: a genuinely runless
#     head is reported and left unchanged until a PR-equivalent dispatch path
#     exists.
#
# Sweeps (order preserved from the workflow):
#   0. ORPHANED pytest partitions of a declared-lane job that ended: processes
#      of THIS host that no runner is above any more and whose Actions run is
#      completed (scripts/reap_orphaned_ci_partitions.py).
#   1. SUPERSEDED/orphaned queued PR `CI` runs — cancel (wedged concurrency
#      groups; GitHub's cancel-in-progress misses these under backlog). An
#      orphan (branch deleted, or every PR closed) that is an explicit rerun
#      still moving gets a bounded grace instead (the post-merge recovery path).
#   2. Open PR heads with NO non-cancelled `CI` run — restart the newest
#      cancelled exact-head run by re-running ONE EXACT JOB whose dependents
#      cover every non-successful job (the cancel-storm race, QTP #4167; Batch
#      43: cancelled-only heads count as uncovered), SUBJECT to a
#      K-cancel-thrash circuit-breaker. Never `--failed`, never a whole-workflow
#      rerun (a retry reruns only the exact job); a run no single job restarts is
#      reported by name and left alone. A head with no historical run is reported fail-closed:
#      never close/reopen the PR and never push an empty commit to manufacture
#      a pull_request event.
#   3. SUPERSEDED Main CI runs — cancel superseded QUEUED push runs
#      unconditionally + superseded IN_PROGRESS push runs subject to a
#      K-bounded starvation circuit-breaker (scripts/main_ci_supersede.py,
#      shared with the Main CI Supersede Cancel push workflow; Batch 42, 2026-07-12).
#   4. HUNG in_progress runs past the dead-runner ceiling — cancel
#      (timeout-minutes needs a live runner process to fire; Batch 44).
#   4b. ZOMBIE runs — GitHub reports the run live while no job inside it can
#      ever move again (STRANDED: every job terminal; WEDGED: a job queued
#      behind cancelled siblings beside an idle matching runner, confirmed by
#      a second spaced observation). Decided by scripts/ci_janitor_zombie_run.py,
#      cancelled with the held-run escalation; sweep 2 reruns it next tick.
#   5. LEAKED runner SLOTS — a runner GitHub reports busy while GitHub itself
#      has no non-completed job assigned to it, sustained across ticks. Sweeps
#      1-4 reap RUNS; this one reaps the dispatch SLOT a finished job left
#      held (2026-07-27: every runner in the pool busy with zero assigned jobs
#      while real work queued). Detection only — the process-level remedy is
#      the host layer, see the sweep body.
#
# Inputs (env):
#   REPO            owner/name GitHub slug (required; the tick resolves it)
#   GH_TOKEN        token for gh (required). Sweeps 1-4 need actions:write only
#                   (run cancellation and direct reruns), which is what a
#                   workflow GITHUB_TOKEN carries. Sweep 5 ALSO reads the runner
#                   roster (GET repos/<REPO>/actions/runners), an endpoint gated
#                   on the Administration: read permission (fine-grained
#                   administration:read, classic scope repo) that actions:write
#                   does NOT include, so a token carrying only actions:write
#                   gets 403 there on EVERY tick. Either grant that permission
#                   to the token this tick runs with, or declare sweep 5 off
#                   through CI_JANITOR_SLOT_LEAK_DISABLED below. A 403 is never
#                   read as an opt-out: it reds the tick instead of reporting a
#                   pool nobody could look at as clean.
#   JANITOR_DRY_RUN when non-empty: every MUTATING call (cancel, rerun) is
#                   replaced by an echo of what WOULD happen;
#                   read-only probes still execute for real.
#   CI_JANITOR_ORPHAN_MIN_AGE_SECONDS  how old an orphaned partition must be
#                   before sweep 0 asks whose run it is (default 1800, floor 60).
#   CI_JANITOR_ORPHAN_REAPER_DISABLED  when non-empty, sweep 0 is NOT RUN
#                   (announced on stdout every tick, never silently).
#   CI_JANITOR_RETRIGGER_MAX_CANCELS   K for the sweep-2 cancel-thrash breaker
#                   (default 3; mirrors MAIN_CI_SUPERSEDE_MAX_CANCELS).
#   CI_JANITOR_SHARED_READ  `on` (the default) or `off`. On, sweep 2 answers "this
#                   head already has a non-cancelled CI run" for every open PR head
#                   from ONE listing of the CI workflow's pull_request runs per tick
#                   (scripts/ci_janitor_shared_read.py) and runs the per-head probe
#                   only for a head the listing cannot prove covered; both outcomes
#                   are named in the tick log. Cancels and reruns still come from the
#                   per-head probes. Off restores the probe for every head; any other
#                   value is said loudly and reads as off.
#   CI_JANITOR_SHARED_RUN_PAGES  pages of 100 runs the shared read may fetch per tick
#                   (default 1, cap 10; heads beyond the pages take the probe).
#   CI_JANITOR_RETRIGGER_COOLDOWN_MIN  back-off window before a thrashing head
#                   is retried once the pool drains (default 35).
#   CI_JANITOR_RERUN_ATTEMPT_GRACE_SECONDS  how old a run's current attempt must be
#                   before sweep 2 reruns the run (default 600). A run whose jobs
#                   still execute is held whatever its age.
#   CI_JANITOR_MAX_HEAD_ATTEMPTS  total janitor reruns ONE exact head may get
#                   before sweep 2 stops and says so in the PR thread
#                   (default 6). A new commit resets the budget.
#   CI_JANITOR_MAX_NO_DECISION_TICKS  consecutive ticks the review-block probe
#                   may return no decision for one head before the thread is
#                   told (default 10).
#   CI_JANITOR_STATE_DIR  where those per-exact-head counters live (default
#                   ${HOME}/.hstack/ci-janitor/<owner>-<repo>).
#   CI_JANITOR_REVIEW_JOB_NAME  the review job's name in the CI run (default
#                   `Agent PR Review`, the canonical template's). Only a FAILED
#                   job of this name can be a review block.
#   CI_JANITOR_THROTTLE_STATE_FILE  the host heartbeat's base-pool throttle
#                   export (ci-heartbeat.sh §10d; the host tick sets it). A
#                   fresh `paused` state defers sweep-2 reruns; an unset,
#                   missing or stale file changes nothing.
#   CI_JANITOR_THROTTLE_STATE_MAX_AGE_SECONDS  how old that export may be and
#                   still describe NOW (default 300 = five heartbeat ticks).
#   CI_JANITOR_REVIEW_BLOCK_RECHECK_SECONDS  how long a review-block `cancel`
#                   for one exact head is remembered before the (GraphQL)
#                   decision probe is asked again (default 1800).
#   A consumer's lane fail-fast may publish a durable `ci-lane-failure` commit
#                   status (and a `ci-lane-failure-ids` check run). Sweep 2
#                   refuses a rerun only when the SAME test failed on 2+
#                   separate attempts of the exact head; a repository that
#                   publishes none reads `none` and nothing changes for it.
#   CI_JANITOR_FUTILE_NOTICE_DISABLED  `1` stops the once-per-head PR notice a
#                   refusal posts (the refusal itself is unchanged).
#   CI_JANITOR_RERUN_SPARE_JOBS  space-separated workflow job keys whose
#                   SUCCEEDED result the sweep-2 exact-job rerun avoids
#                   re-running when a narrower job covers the run (default
#                   `agent-review`: a re-review on an unchanged head is verdict
#                   churn, #4987). Set it empty to spare nothing.
#   CI_JANITOR_WORKFLOW_PATH  optional test/operator override for the rendered
#                   consumer workflow used to derive every dead-runner stale
#                   line. By default sweep 4 uses each Actions run's own
#                   base-owned workflow path, so CI and Main CI retain distinct
#                   timeout maxima. When the override calls local reusable
#                   workflows, CI_JANITOR_WORKFLOW_REPO_ROOT identifies the
#                   checkout root used to resolve ./.github/workflows/*.yml.
#   CI_JANITOR_JOB_STALE_GRACE_SECONDS  safety margin above the largest
#                   explicit job timeout in that workflow (default 900 = 15m;
#                   every job must declare timeout-minutes so dead-runner
#                   recovery stays within the canonical one-hour bound; a
#                   job named in ci_janitor_long_jobs of .hstack.yaml may
#                   pass it, and an entry nobody needs reds the tick).
#   CI_JANITOR_SLOT_LEAK_SECONDS  how long the sweep-5 busy-with-no-assigned-job
#                   correlation must hold UNBROKEN before a leaked slot is
#                   handed to the host layer (default 900 = 15m; a slot reads
#                   unassigned for seconds around every job transition, so this
#                   window is deliberately generous).
#   CI_JANITOR_SLOT_STREAK_STALE_SECONDS  gap after which a sweep-5 streak is
#                   no longer CONSECUTIVE and restarts (default 600 = 10m,
#                   several host-tick periods; a missed tick or a daemon outage
#                   must never chain into a reclaim).
#   CI_JANITOR_SLOT_STATE_DIR  where sweep-5 keeps its per-runner streaks and
#                   the reclaim hand-off (default
#                   ${TMPDIR}/ci-janitor-slots-<owner>-<repo>). The host layer
#                   pins this explicitly so its own state can never be confused
#                   with a workflow-layer tick running on the same host.
#   CI_JANITOR_SLOT_STATE_LEGACY_DIR  a former location of that state (the
#                   host layer names its old TMPDIR path). When the state dir
#                   is absent and this one holds only sweep-5 own shape, it is
#                   moved over and stamped; anything else there is left alone.
#   CI_JANITOR_ZOMBIE_SETTLE_SECONDS  how long a STRANDED run (every job
#                   terminal) may stay open before sweep 4b reaps it (default
#                   300; GitHub closes a finished run asynchronously).
#   CI_JANITOR_ZOMBIE_WITNESS_SECONDS  how long the SAME job state must stand
#                   across two observations before a WEDGE is confirmed
#                   (default 900).
#   CI_JANITOR_WITNESS_DIR  where sweep 4b keeps each live run's previous
#                   observation (default ${TMPDIR}/ci-janitor-witness-<owner>-
#                   <repo>). Must be a real directory owned by the tick's user;
#                   losing it costs one confirmation window, never a wrong reap.
#   CI_JANITOR_SLOT_LEAK_DISABLED  when non-empty, sweep 5 is NOT RUN: the
#                   runner roster is never probed, so a leaked slot on this pool
#                   is INVISIBLE to the tick (announced on stdout every tick,
#                   never silently). The explicit opt-out for a consumer whose
#                   janitor token cannot be granted Administration: read;
#                   sweeps 1-4 keep running unchanged. Read by BOTH halves of the
#                   leak protocol: host-janitor-tick.sh honours the SAME variable
#                   and consumes no hand-off request while it is set, so the API
#                   half cannot announce that nothing ran while the process half
#                   restarts a listener on evidence nobody gathered.
#
# Output contract: the final line
#   ci-janitor: reaped=... retriggered=... breaker_skipped=... runless_skipped=... main_reaped=... hung_reaped=... slot_reclaimed=... slot_untrackable=... slot_unattributed_jobs=... zombie_reaped=... attempt_ceiling_reached=... no_decision_escalated=... deterministic_refused=... stale_base_escalated=... throttle_deferred=... rerun_grace=...
# doubles as the incident record (do not reformat it; new counters are APPENDED,
# never interleaved, so an existing log parser keeps matching).
set -euo pipefail

: "${REPO:?ci-janitor-sweeps: REPO (owner/name) must be set}"
: "${GH_TOKEN:?ci-janitor-sweeps: GH_TOKEN must be set}"
DRY_RUN="${JANITOR_DRY_RUN:-}"

# Resolve our own dir so sweep 3 can invoke the sibling decision module
# (scripts/main_ci_supersede.py) regardless of the caller's cwd — both the
# scheduled workflow and the launchd host tick run us as `bash <path>`.
SWEEPS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ -n "${DRY_RUN}" ]]; then
  echo "ci-janitor: DRY RUN — mutating calls are echoed, not executed; probes are live"
fi

# Hard runtime boundary: this process is allowed to cancel/rerun Actions, not
# mutate pull-request lifecycle state. Keep this wrapper even though the
# scheduled workflow also has pull-requests:read; the host fallback uses an
# operator token whose broader repository permissions cannot be narrowed by a
# workflow permission block. Any future accidental close/reopen spelling must
# fail before it reaches the real gh binary.
gh() {
  local arg api_path joined=" " api_seen=0 api_method="GET" pr_endpoint=0 api_body=0
  local comment_endpoint=0
  local expect_method=0 graphql_seen=0
  for arg in "$@"; do
    local __r__gh_scan_arg=''
    _gh_scan_arg
    [[ -z "$__r__gh_scan_arg" ]] || return "$__r__gh_scan_arg"
  done
  local __r__gh_refuse_forbidden_call=''
  _gh_refuse_forbidden_call "$@"
  [[ -z "$__r__gh_refuse_forbidden_call" ]] || return "$__r__gh_refuse_forbidden_call"
  if [[ -z "${JANITOR_GH_DIAG_DIR:-}" ]]; then
    _gh_listing_transport "$@"
    return
  fi
  # Under janitor_guarded: keep what GitHub itself said on each FAILED call, one
  # record per call and apart from the helper's own prose (see janitor_guarded).
  # The diagnostic still reaches stderr unchanged.
  local gh_rc=0 gh_err
  gh_err="$(mktemp "${JANITOR_GH_DIAG_DIR}/call.XXXXXX")"
  _gh_listing_transport "$@" 2>"${gh_err}" || gh_rc=$?
  cat "${gh_err}" >&2
  if [[ "${gh_rc}" -eq 0 ]]; then
    rm -f "${gh_err}"
  fi
  return "${gh_rc}"
}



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

# The rest of the janitor lives in sibling parts (size cap, #1489), sourced below in their original order,
# so every definition and every sweep runs exactly as before, in this shell. Every part is checked before
# any runs: a missing one stops the tick (exit 1) instead of running some sweeps and silently not others.
for _sweeps_part in gh-guard run-probes cancel cancel-steps ledger count-race rerun rerun-checks stale-budget long-jobs slot-state slot-marker review-gate sweep0 lane-gates sweep1 shared-read sweep2 sweep3-4 sweep4b slot-adopt sweep5 sweep5-handoff; do
  if [[ ! -f "${SWEEPS_DIR}/ci-janitor-sweeps-${_sweeps_part}.sh" ]]; then
    printf 'ci-janitor-sweeps: required part %s is missing; refusing to run partially\n' \
      "${SWEEPS_DIR}/ci-janitor-sweeps-${_sweeps_part}.sh" >&2
    exit 1
  fi
done
unset _sweeps_part
# shellcheck source=ci-janitor-sweeps-gh-guard.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-gh-guard.sh"
# shellcheck source=ci-janitor-sweeps-run-probes.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-run-probes.sh"
# shellcheck source=ci-janitor-sweeps-cancel.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-cancel.sh"
# shellcheck source=ci-janitor-sweeps-cancel-steps.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-cancel-steps.sh"
# shellcheck source=ci-janitor-sweeps-ledger.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-ledger.sh"
# shellcheck source=ci-janitor-sweeps-count-race.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-count-race.sh"
# shellcheck source=ci-janitor-sweeps-rerun.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-rerun.sh"
# shellcheck source=ci-janitor-sweeps-rerun-checks.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-rerun-checks.sh"
# shellcheck source=ci-janitor-sweeps-stale-budget.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-stale-budget.sh"
# shellcheck source=ci-janitor-sweeps-long-jobs.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-long-jobs.sh"
# shellcheck source=ci-janitor-sweeps-slot-state.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-slot-state.sh"
# shellcheck source=ci-janitor-sweeps-slot-marker.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-slot-marker.sh"
# shellcheck source=ci-janitor-sweeps-review-gate.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-review-gate.sh"
# shellcheck source=ci-janitor-sweeps-sweep0.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-sweep0.sh"
# shellcheck source=ci-janitor-sweeps-lane-gates.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-lane-gates.sh"
# shellcheck source=ci-janitor-sweeps-sweep1.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-sweep1.sh"
# shellcheck source=ci-janitor-sweeps-shared-read.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-shared-read.sh"
# shellcheck source=ci-janitor-sweeps-sweep2.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-sweep2.sh"
# shellcheck source=ci-janitor-sweeps-sweep3-4.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-sweep3-4.sh"
# shellcheck source=ci-janitor-sweeps-sweep4b.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-sweep4b.sh"
# shellcheck source=ci-janitor-sweeps-slot-adopt.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-slot-adopt.sh"
# shellcheck source=ci-janitor-sweeps-sweep5.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-sweep5.sh"
# shellcheck source=ci-janitor-sweeps-sweep5-handoff.sh
source "${SWEEPS_DIR}/ci-janitor-sweeps-sweep5-handoff.sh"
