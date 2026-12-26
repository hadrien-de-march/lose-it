# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 11 of 15: sweep 2: open PR heads with no CI pull_request run.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

# janitor_commit_date <sha> — print the commit's date: kept from an earlier tick, else read from GitHub (its
#   diagnostic on stderr, its status returned). A commit's date never changes, so a head without a run costs this
#   read once, not once per tick. A kept file that does not hold a date is named, and GitHub is read again. A dry
#   run keeps nothing.
janitor_commit_date() {
  local sha="$1" kept file date_re='^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'
  file="${JANITOR_STATE_DIR}/commitdate-${sha}"
  if [[ -f "${file}" && ! -L "${file}" ]]; then
    if read -r kept < "${file}" && [[ "${kept}" =~ ${date_re} ]]; then
      printf '%s' "${kept}"
      return 0
    fi
    printf 'ci-janitor: the kept commit date %s is unreadable or holds no date — reading GitHub again\n' "${file}" >&2
  fi
  kept="$(gh api "repos/${REPO}/commits/${sha}" --jq '.commit.committer.date')" || return 1
  if [[ -z "${DRY_RUN:-}" && "${sha}" =~ ^[0-9a-f]{40}$ && "${kept}" =~ ${date_re} ]]; then
    { mkdir -p "${JANITOR_STATE_DIR}" && printf '%s\n' "${kept}" > "${file}.tmp.$$" && mv -f "${file}.tmp.$$" "${file}"; } \
      || printf 'ci-janitor: could not keep the commit date %s — the next tick reads it again\n' "${file}" >&2
  fi
  printf '%s' "${kept}"
}

# Heads the shared run listing proves covered skip the head-run probe below (hstack#4342).
janitor_shared_read_pass "${prs}"
while IFS=' ' read -r pr_num pr_sha pr_branch pr_head_repo pr_updated_at; do
  [[ -z "${pr_num}" ]] && continue
  # The probe below would count >= 1 for a proven head and this sweep has nothing to do for it.
  janitor_shared_pr_is_covered "${pr_num}" && continue
  # Batch 43: CANCELLED runs do not count as coverage — a head whose
  # only CI run was cancelled (operator drain, cancel storm, janitor
  # sweep) will NEVER get a verdict without a retrigger, exactly like
  # a runless head (2026-07-07: a 15-run drain left PRs #4404/#4412
  # verdict-less for hours because this count treated their cancelled
  # runs as "has a run"). queued/in_progress runs have conclusion
  # null and still count.
  if ! n="$(count_non_cancelled_exact_head_ci_runs "${pr_sha}" "${pr_num}" "${pr_branch}" "${pr_head_repo}" 2>"${probe_err}")"; then
    printf 'ci-janitor: head-run probe failed for PR #%s — skipping (coverage indeterminate); gh diagnostic: %s\n' \
      "${pr_num}" "$(tr '\n' ' ' < "${probe_err}")" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    continue
  fi
  if [[ ! "${n}" =~ ^[0-9]+$ ]]; then
    printf 'ci-janitor: malformed head-run count for PR #%s: %q — skipping (coverage indeterminate)\n' \
      "${pr_num}" "${n}" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    continue
  fi
  if [[ "${n}" -eq 0 ]]; then
    # Age gate: a just-pushed/reopened head legitimately has no run for a few
    # seconds. Commit time alone is unsafe because an old SHA can become the
    # current PR head again; use the fresher of commit time and PR updated_at.
    if ! commit_at="$(janitor_commit_date "${pr_sha}" 2>"${probe_err}")"; then
      printf 'ci-janitor: head commit timestamp probe failed for PR #%s — skipping (not retriggering blind); gh diagnostic: %s\n' \
        "${pr_num}" "$(tr '\n' ' ' < "${probe_err}")" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    [[ ! -s "${probe_err}" ]] || cat "${probe_err}" >&2  # a date read all the same: its kept file is damaged or was refused
    if [[ -z "${commit_at}" ]]; then
      echo "ci-janitor: head commit timestamp probe returned an empty timestamp for PR #${pr_num} — skipping (not retriggering blind)" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    # Capture each parser's stderr so a BSD/GNU date parse, locale, or tool
    # failure surfaces its CAUSE in the loud problem rather than only the raw
    # value. probe_err is truncated per call, so read each diagnostic before the
    # next call overwrites it.
    commit_epoch="$(utc_epoch_of "${commit_at}" 2>"${probe_err}" || echo "")"
    commit_epoch_err="$(tr '\n' ' ' < "${probe_err}")"
    pr_updated_epoch="$(utc_epoch_of "${pr_updated_at}" 2>"${probe_err}" || echo "")"
    pr_updated_epoch_err="$(tr '\n' ' ' < "${probe_err}")"
    if [[ -z "${commit_epoch}" || -z "${pr_updated_epoch}" ]]; then
      printf 'ci-janitor: unparseable head/PR activity timestamp for PR #%s: %q (date parser stderr: commit=[%s] pr_updated_at=[%s]) — skipping (not retriggering blind)\n' \
        "${pr_num}" "commit=${commit_at} pr_updated_at=${pr_updated_at}" \
        "${commit_epoch_err}" "${pr_updated_epoch_err}" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    fresh_epoch="${commit_epoch}"
    [[ "${pr_updated_epoch}" -gt "${fresh_epoch}" ]] && fresh_epoch="${pr_updated_epoch}"
    now_epoch="$(date +%s)"
    age=$(( now_epoch - fresh_epoch ))
    if [[ "${age}" -lt 0 ]]; then
      # age < 0 means fresh_epoch is in the FUTURE, which is only possible when
      # the AUTHOR-controlled commit date is future-dated: the SERVER-controlled
      # pr_updated_epoch can never exceed now. A future commit date must NOT
      # collapse the run-arrival grace — falling through with no grace would rerun
      # an old cancelled run on a just-reopened/reused head BEFORE its new PR
      # event lands, churning duplicate cancellations. Discard the untrustworthy
      # commit epoch and recompute the age against the SERVER-controlled
      # pr_updated_epoch ALONE, then apply the SAME 300s arrival grace below. (The
      # immediate state/head/run-count recheck further down remains the mutation
      # boundary; this preserves the arrival grace the recheck does not re-derive.)
      age=$(( now_epoch - pr_updated_epoch ))
      echo "PR #${pr_num}: future-dated commit date discarded (untrustworthy author epoch); runless age recomputed to ${age}s against server pr_updated_at, 300s arrival grace preserved"
    fi
    if [[ "${age}" -lt 300 ]]; then
      echo "skip PR #${pr_num}: runless head/PR activity is only ${age}s old (event may still land)"
      continue
    fi
    # Two-layer race guard: re-check state, head, and run count IMMEDIATELY
    # before acting — the other janitor layer may have rerun this head between
    # our probe above and now.
    if ! recheck="$(gh api "repos/${REPO}/pulls/${pr_num}" \
        --jq '"\(.state) \(.head.sha) \(.updated_at)"' 2>"${probe_err}")"; then
      printf 'ci-janitor: pre-retrigger re-check failed for PR #%s — skipping (not retriggering blind); gh diagnostic: %s\n' \
        "${pr_num}" "$(tr '\n' ' ' < "${probe_err}")" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    if [[ "${recheck}" != "open ${pr_sha} ${pr_updated_at}" ]]; then
      echo "no-op: PR #${pr_num} is no longer (open, ${pr_sha:0:9}, updated ${pr_updated_at}) but (${recheck}) — concurrent janitor layer or PR activity beat this retrigger"
      continue
    fi
    if ! n2="$(count_non_cancelled_exact_head_ci_runs "${pr_sha}" "${pr_num}" "${pr_branch}" "${pr_head_repo}" 2>"${probe_err}")"; then
      printf 'ci-janitor: pre-retrigger run-count re-check failed for PR #%s — skipping (not retriggering blind); gh diagnostic: %s\n' \
        "${pr_num}" "$(tr '\n' ' ' < "${probe_err}")" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    if [[ ! "${n2}" =~ ^[0-9]+$ ]]; then
      printf 'ci-janitor: malformed pre-retrigger run count for PR #%s: %q — skipping (coverage indeterminate)\n' \
        "${pr_num}" "${n2}" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    if [[ "${n2}" != "0" ]]; then
      echo "no-op: PR #${pr_num} head ${pr_sha:0:9} now shows ${n2} CI run(s) — concurrent janitor layer already retriggered it"
      continue
    fi
    # In-flight guard (2026-07-10, the PR #4507 doom loop): the head_sha run
    # index above is EVENTUALLY CONSISTENT and was observed lagging 29+ min —
    # it reported a head runless while that head's CI run had been IN PROGRESS
    # for half an hour. The old close/reopen retrigger fired a fresh run whose
    # ``pr-ci-pull_request-N`` concurrency group CANCELLED the live run — and
    # the now-cancelled-only head looked runless to the NEXT tick too, killing
    # every long CI run on the PR serially (two days of heavy-lane cancellations).
    # The BRANCH-scoped listing is a separate index that did not exhibit the
    # lag; ANY queued/in_progress CI run on the PR's branch means this head is
    # NOT abandoned — skip, never churn a PR with live CI.
    if ! inflight="$(count_inflight_branch_ci_runs "${pr_branch}" "${pr_num}" "${pr_sha}" "${pr_head_repo}" 2>"${probe_err}")"; then
      printf 'ci-janitor: in-flight branch probe failed for PR #%s (branch %s) — skipping (not retriggering blind); gh diagnostic: %s\n' \
        "${pr_num}" "${pr_branch}" "$(tr '\n' ' ' < "${probe_err}")" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    if [[ ! "${inflight}" =~ ^[0-9]+$ ]]; then
      printf 'ci-janitor: malformed in-flight branch count for PR #%s (branch %s): %q — skipping (coverage indeterminate)\n' \
        "${pr_num}" "${pr_branch}" "${inflight}" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    if [[ "${inflight}" -gt 0 ]]; then
      echo "skip PR #${pr_num}: ${inflight} live CI run(s) on branch ${pr_branch} — head_sha index lag, not a runless head"
      continue
    fi
    # Cancel-thrash circuit-breaker (2026-07-14, the #4715 pool DoS): a head is
    # runless because its only CI runs were CANCELLED. When those cancels come
    # from LOAD STARVATION (runs losing runner communication on a saturated
    # pool) rather than this janitor's own concurrency, retriggering just feeds
    # another doomed run into the same overloaded pool — the fresh run dies the
    # same way, the head is runless again, and the next tick retriggers again.
    # #4715 burned 9 consecutive cancelled CI runs (00:51->04:25) this way; the
    # operator had to UI-merge it with NO green CI, so the coverage-map staleness
    # guard never ran and the regression leaked to Main CI (#4722). The in-flight
    # guard above only catches a currently-live run, not this load-cancel loop.
    # Mirror main_ci_supersede's K-cancel starvation breaker: once a runless head
    # has >= K cancelled CI attempts whose newest is still fresh (< COOLDOWN), back
    # off instead of retriggering. Because we stop FEEDING runs, no new cancel is
    # added; once the newest cancel ages past COOLDOWN, ONE retry is re-enabled —
    # so under SUSTAINED load the head is THROTTLED to at most ~1 retrigger per
    # COOLDOWN (not fully silent), collapsing the every-tick doomed-run flood to a
    # trickle, and a merely load-starved head self-heals once load subsides.
    # COOLDOWN must exceed the head_sha run index's eventual-consistency lag
    # (observed 29 min, see the in-flight guard above): that index reports newest
    # cancels LATE, so max(.updated_at) can read OLDER than reality and overstate
    # newest_age — a COOLDOWN below the lag would let the breaker under-trip during
    # active thrash. Default 35 min clears the 29-min lag with margin. A failed
    # probe skips (never retrigger blind).
    max_cancels="$(positive_int_or_default \
      CI_JANITOR_RETRIGGER_MAX_CANCELS \
      "${CI_JANITOR_RETRIGGER_MAX_CANCELS:-3}" 3)"
    cooldown_min="$(positive_int_or_default \
      CI_JANITOR_RETRIGGER_COOLDOWN_MIN \
      "${CI_JANITOR_RETRIGGER_COOLDOWN_MIN:-35}" 35)"
    cooldown_seconds="$(minutes_to_seconds_or_default \
      CI_JANITOR_RETRIGGER_COOLDOWN_MIN "${cooldown_min}" 35)"
    if ! cancel_json="$(gh api "repos/${REPO}/actions/runs?head_sha=${pr_sha}&event=pull_request&per_page=100" \
        --paginate --slurp 2>"${probe_err}")"; then
      printf 'ci-janitor: cancel-thrash probe failed for PR #%s — skipping (not retriggering blind); gh diagnostic: %s\n' \
        "${pr_num}" "$(tr '\n' ' ' < "${probe_err}")" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    if ! cancel_probe="$(printf '%s' "${cancel_json}" \
        | summarize_cancelled_pr_runs "${pr_branch}" "${pr_num}" "${pr_sha}" "${pr_head_repo}" \
          2>"${probe_err}")"; then
      printf 'ci-janitor: cancel-thrash JSON parse failed for PR #%s — skipping (not retriggering blind); jq diagnostic: %s\n' \
        "${pr_num}" "$(tr '\n' ' ' < "${probe_err}")" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    IFS='|' read -r cancel_count newest_cancel rerun_id rerun_attempt attempt_history <<< "${cancel_probe}"
    if [[ ! "${cancel_count}" =~ ^[0-9]+$ ]]; then
      printf 'ci-janitor: malformed cancelled-run count for PR #%s: %q — skipping (not rerunning blind)\n' \
        "${pr_num}" "${cancel_count}" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    if [[ "${attempt_history}" == "opaque" ]]; then
      # GitHub reuses one workflow-run row across reruns. A cancelled row with
      # run_attempt>1 exposes only the latest conclusion, so prior attempts may
      # also be started cancellations. Treat the K budget as spent until the
      # newest cancellation passes cooldown; counting the row as one can feed a
      # fourth doomed attempt into a saturated pool.
      cancel_count="${max_cancels}"
    elif [[ "${attempt_history}" != "complete" ]]; then
      printf 'ci-janitor: malformed cancelled-run attempt-history state for PR #%s: %q — skipping (not rerunning blind)\n' \
        "${pr_num}" "${attempt_history}" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    if [[ "${cancel_count}" -ge "${max_cancels}" && -n "${newest_cancel}" ]]; then
      # Fail safe: an unparseable timestamp skips THIS HEAD. Falling through to
      # A direct rerun would retry blind on the exact probe ambiguity the
      # breaker exists to contain.
      newest_epoch="$(utc_epoch_of "${newest_cancel}" 2>"${probe_err}" || echo "")"
      if [[ -z "${newest_epoch}" ]]; then
        printf 'ci-janitor: unparseable newest cancelled timestamp for PR #%s: %q (date parser stderr: %s) — skipping head (not retriggering blind)\n' \
          "${pr_num}" "${newest_cancel}" "$(tr '\n' ' ' < "${probe_err}")" >&2
        breaker_skipped=$((breaker_skipped + 1))
        probe_indeterminate=$((probe_indeterminate + 1))
        continue
      fi
      newest_age=$(( $(date +%s) - newest_epoch ))
      if [[ "${newest_age}" -lt "${cooldown_seconds}" ]]; then
        echo "circuit-breaker: PR #${pr_num} head ${pr_sha:0:9} has ${cancel_count} cancelled CI attempt(s) >= K=${max_cancels} (newest ${newest_age}s ago < ${cooldown_min}min) — cancel-thrash, backing off (not feeding the saturated pool); retries once the pool drains" >&2
        # The breaker is where this head's loop ENDS, silently. Ask, once per
        # back-off, whether it is un-rerunnable rather than merely throttled.
        janitor_stale_base_escalation "${pr_num}" "${pr_sha}" "${rerun_id}" "${cancel_count}"
        breaker_skipped=$((breaker_skipped + 1))
        continue
      fi
    fi
    if [[ "${cancel_count}" -eq 0 || -z "${rerun_id}" || -z "${rerun_attempt}" ]]; then
      echo "ci-janitor: PR #${pr_num} head ${pr_sha:0:9} is genuinely runless (>5min): no existing CI run can be rerun; PR state/head mutation and janitor-initiated workflow_dispatch are forbidden — operator diagnosis required" >&2
      coverage_runless=$((coverage_runless + 1))
      continue
    fi
    if [[ ! "${rerun_id}" =~ ^[0-9]+$ || ! "${rerun_attempt}" =~ ^[1-9][0-9]*$ ]]; then
      printf 'ci-janitor: malformed cancelled-run identity for PR #%s: run=%q attempt=%q — skipping (not rerunning blind)\n' \
        "${pr_num}" "${rerun_id}" "${rerun_attempt}" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      continue
    fi
    # The cause-aware gates, immediately before the only mutating call here, so
    # no path reaches a rerun without passing them. The review gate may also
    # name a DEFERRABLE review whose verdict the rerun must keep.
    if ! janitor_review_gate "${pr_num}" "${pr_sha}" "${rerun_id}"; then
      continue
    fi
    if ! janitor_determinism_gate "${pr_num}" "${pr_sha}" "${rerun_id}"; then
      continue
    fi
    if ! janitor_throttle_gate "${pr_num}" "${pr_sha}" "${rerun_id}"; then
      continue
    fi
    if ! janitor_ceiling_gate "${pr_num}" "${pr_sha}" "${rerun_id}"; then
      continue
    fi
    echo "rerun: PR #${pr_num} head ${pr_sha:0:9} has no non-cancelled CI verdict (>5min) — direct rerun of cancelled run ${rerun_id} attempt ${rerun_attempt}; PR state/head unchanged"
    rerun_rc=0
    # Under janitor_guarded: the helper's fatal `exit 1` now ends the helper, is
    # classified and recorded, and the sweep moves on to the next head.
    janitor_guarded rerun "rerun of cancelled run ${rerun_id} (PR #${pr_num} head ${pr_sha:0:9})" mandatory \
      janitor_rerun_cancelled_run "${rerun_id}" "${rerun_attempt}" "${pr_sha}" \
      "${pr_num}" "${pr_branch}" "${pr_head_repo}" "${pr_updated_at}" \
      "sweep-2 PR #${pr_num} head ${pr_sha:0:9}" || rerun_rc=$?
    case "${rerun_rc}" in
      0)
        # Count only an attempt the janitor actually ISSUED: counting the
        # decision would let a refused or raced rerun spend the budget.
        if [[ -z "${DRY_RUN}" ]]; then
          janitor_record rerun rerun
          retriggered=$((retriggered + 1))
          janitor_head_counter attempt "${pr_sha}" bump >/dev/null
        else
          janitor_record rerun noop
        fi ;;
      1) janitor_record rerun noop ;;
      # No single exact job restarts this run: it was reported by name and left
      # alone. That is a head the janitor cannot recover — the PR-coverage
      # advisory (exit 3), not a host fault.
      2)
        janitor_record rerun noop
        coverage_runless=$((coverage_runless + 1)) ;;
      # Already classified and recorded by janitor_guarded.
      "${JANITOR_GUARD_SKIPPED}"|"${JANITOR_GUARD_FAILED}") ;;
      *)
        printf 'ci-janitor: FATAL: janitor_rerun_cancelled_run returned the unknown code %s for run %s (PR #%s)\n' \
          "${rerun_rc}" "${rerun_id}" "${pr_num}" >&2
        exit 1 ;;
    esac
  fi
done <<< "${prs}"
janitor_outcome_summary rerun

# ── 3. Superseded Main CI runs (queued + K-bounded in_progress) ───────
# Main CI's concurrency group is cancel-in-progress:false — deliberately, to
# avoid the 2026-07-08 stamp-starvation incident: the last-tested stamp advances
# ONLY on a COMPLETED green FULL run, so blanket-cancelling in-progress full runs
# on every newer push pins it forever. But leaving a superseded in-progress run
# to hold its self-hosted shards makes the NEWEST merge queue behind the prior
# merge's whole ~37-min run (operator-observed 25-min wait, 2026-07-12: #4612
# still running when #4622 landed).
#
# Decoupled via scripts/main_ci_supersede.py (SHARED with the push-triggered
# "Main CI Supersede Cancel" workflow — the fast layer; this janitor tick is the
# off-pool BACKSTOP for when the light pool is saturated). The module reaps:
#   * superseded QUEUED push runs unconditionally (hold no shards, never
#     advanced the stamp), and
#   * superseded IN_PROGRESS push runs subject to a starvation circuit-breaker:
#     at most MAIN_CI_SUPERSEDE_MAX_CANCELS (K, default 3) cancels since the last
#     COMPLETED Main CI run, after which the next superseded run is PROTECTED so
#     it finishes and advances the stamp; a near-done run (older than
#     MAIN_CI_SUPERSEDE_PROTECT_AGE_MIN) is also protected.
# SCHEDULE-event runs (the nightly <=24h backstop full run, the routine stamp
# advancer) are NEVER cancelled — the module drops them before deciding. A
# DISPATCH run is cancelled only when its verified SHA is a PROVEN strict
# ancestor of the newest live verification run's (OPERATOR RULING 2026-09-28:
# the descendant's green verdict discharges what the ancestor's waived merge
# owed); the newest run and any run of unknown ancestry are kept. Sweep 4
# still reaps genuinely hung in-progress rows after the dead-runner ceiling.
main_reaped=0
# Canonical-consumer tolerance: sweep-3 exists for repos with a Main CI
# workflow (main-ci.yml). A consumer WITHOUT one must skip the sweep LOUDLY
# rather than fail every tick — but ONLY on a PROVEN HTTP 404 for the workflow
# file itself; any other probe failure (auth, rate limit, network) proves
# nothing (same 404-vs-transient discipline as sweep-1's branch probe).
#
# Every READ below that fails skips sweep 3 for this tick and is contained by
# janitor_contain_probe_fault: recorded, counted in probe_indeterminate (the
# tick still reds at the END), and sweeps 4, 4b and 5 still run. After a failed
# read only an EMPTY main_decisions reaches the cancel loop.
main_ci_workflow_present=1
main_decisions=""
if ! gh api "repos/${REPO}/actions/workflows/main-ci.yml" >/dev/null 2>"${probe_err}"; then
  main_ci_workflow_present=0
  if grep -q "HTTP 404" "${probe_err}"; then
    # A 404 on the specific-workflow endpoint proves ABSENCE only when the token
    # demonstrably has Actions access to this repo: GitHub masks an Actions
    # AUTHORIZATION failure as a 404, so a token lacking Actions scope would
    # otherwise skip sweep-3 GREEN while superseded Main CI runs keep burning
    # slots. Independently prove Actions access via the repo Actions workflow-LIST
    # endpoint, which MUST succeed (200, possibly-empty list) for any authorized
    # token. Only a 404 WITH that proof is genuine absence; if the access probe
    # itself fails, the workflow 404 is INDETERMINATE — red, never the
    # false-green absence skip (same 404-vs-auth discipline as sweep-1's
    # verify_branch_api_access).
    if gh api "repos/${REPO}/actions/workflows" >/dev/null 2>"${probe_err}"; then
      echo "skip: sweep-3 — no main-ci.yml workflow in ${REPO} (HTTP 404, Actions access independently verified); superseded-Main-CI reaping not applicable to this repo"
    else
      echo "ci-janitor: main-ci.yml workflow probe returned HTTP 404 for ${REPO}, but Actions access for this token could NOT be independently proven (an Actions authorization failure is also masked as 404) — refusing the false-green no-main-ci.yml skip: $(tr '\n' ' ' < "${probe_err}")" >&2
      janitor_contain_probe_fault main-ci "Actions-access proof behind the main-ci.yml 404" "$(cat "${probe_err}")"
    fi
  else
    echo "ci-janitor: main-ci.yml workflow probe FAILED for ${REPO} (NOT a proven 404): $(tr '\n' ' ' < "${probe_err}") — no Main CI run is swept this tick" >&2
    janitor_contain_probe_fault main-ci "main-ci.yml workflow probe" "$(cat "${probe_err}")"
  fi
fi
