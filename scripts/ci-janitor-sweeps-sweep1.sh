# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 10 of 15: sweep 1: superseded live and gate-held CI runs.
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

while IFS=' ' read -r run_id run_sha run_branch run_status run_head_repo \
    run_attempt run_attempt_started run_prs run_title; do
  [[ -z "${run_id}" ]] && continue
  held=""
  # Snapshot-derived held classifier. sweep-1's enumeration now fetches the full
  # gate-held set (waiting/requested as well as pending — see the status loop
  # above), so run_status here can legitimately be any of pending/waiting/
  # requested; each is a gate-held row that ACCEPTS but silently no-ops a plain
  # cancel POST, so it must carry held="held". The predicate is identical to
  # janitor_refresh_held's fresh-readback classifier and sweep-3's main_held so
  # every held-classification site in this script covers the SAME gate-held set.
  # janitor_refresh_held re-derives held from ground truth immediately before the
  # cancel, catching a queued/in_progress snapshot row that has since moved into a
  # gate.
  [[ "${run_status}" =~ ^(pending|waiting|requested)$ ]] && held="held"
  if [[ ! "${run_sha}" =~ ^[0-9a-fA-F]{40}$ || -z "${run_branch}" ]]; then
    printf 'ci-janitor: sweep-1 run %s (%s) has malformed head SHA %q or branch %q — refusing to probe or cancel\n' \
      "${run_id}" "${run_status}" "${run_sha}" "${run_branch}" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    continue
  fi
  # Probe the branch in the run's actual head repository. Fork PRs can share
  # common ref names (for example, "main"), so a base-repo branch probe would
  # inspect the wrong identity and a categorical fork skip would leak
  # superseded runs forever. An absent/malformed repository slug is
  # indeterminate and must never authorize cancellation.
  if [[ "${run_head_repo}" == "MISSING" || \
        ! "${run_head_repo}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
    printf 'ci-janitor: sweep-1 run %s (%s) has malformed or missing head repository %q — refusing to probe or cancel\n' \
      "${run_id}" "${run_status}" "${run_head_repo}" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    continue
  fi
  run_branch_repo="${run_head_repo}"
  # Branch probe. A target HTTP 404 PLUS a successful read of the same endpoint
  # for the known-existing default branch proves the branch is gone (deleted
  # after merge → the run is orphaned; cancel). A bare 404 can be private-resource
  # auth masking and is indeterminate. Any OTHER probe failure —
  # auth, rate limit, network — proves NOTHING about the branch, and treating
  # it as absence would cancel healthy queued/pending/IN-PROGRESS runs on a
  # transient error. Those skip the row LOUDLY and count probe_indeterminate: a
  # reaping decision was skipped, so the tick must go red via the exit-code
  # contract, not silently no-op.
  if ! run_branch_uri="$(urlencode_path_component "${run_branch}")"; then
    printf 'ci-janitor: sweep-1 could not URL-encode branch %q for run %s — refusing to probe or cancel\n' \
      "${run_branch}" "${run_id}" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    continue
  fi
  if ! cur_sha="$(gh api "repos/${run_branch_repo}/branches/${run_branch_uri}" --jq .commit.sha 2>"${probe_err}")"; then
    if grep -q "HTTP 404" "${probe_err}"; then
      if verify_branch_api_access "${run_branch_repo}"; then
        if ! janitor_sweep1_orphan_gate "branch ${run_head_repo}:${run_branch} deleted" branch_deleted; then
          continue
        fi
        echo "cancel: run ${run_id} (branch ${run_head_repo}:${run_branch} no longer exists — HTTP 404, branch-API access independently verified; ${orphan_reap_reason})"
        # Final pre-cancel guard, both halves atomically-close to the cancel:
        # (1) re-read the BRANCH to confirm it is still absent / not back at
        # run_sha — a branch RE-CREATED at run_sha since the 404 makes this run
        # CURRENT again, so skip the cancel; (2) re-derive held from ground truth
        # so a queued->pending transition since the snapshot takes the
        # readback-confirmed cancel path, not counted reaped off a stale held=""
        # while the held run silently no-ops the POST.
        if ! janitor_reconfirm_branch_stale || ! janitor_reconfirm_attempt; then
          continue
        fi
        # A branch made again at another commit is not gone: the run is still superseded, but carries no facts.
        run_facts=""
        branch_state="made again at another commit"
        if [[ -n "${branch_still_gone}" ]]; then
          run_facts="branch_deleted|${run_status}|${run_attempt}|${run_attempt_started}"
          branch_state="deleted"
        fi
        janitor_refresh_held
        if janitor_reap superseded "${run_id}" "sweep-1 orphaned ${run_status} CI run, branch ${run_head_repo}:${run_branch} ${branch_state}, ${orphan_reap_reason}" "${held}" \
            "${run_facts}" \
            && [[ -z "${DRY_RUN}" ]]; then
          reaped=$((reaped + 1))
          janitor_cancelled_ids+="${run_id} "
        fi
      else
        printf 'ci-janitor: sweep-1 branch probe returned HTTP 404 for run %s (branch %s:%s), but access to the same repository endpoint could not be proven on its known-existing default branch — private-resource auth failures may also be 404, so the run is NOT cancelled\n' \
          "${run_id}" "${run_head_repo}" "${run_branch}" >&2
        probe_indeterminate=$((probe_indeterminate + 1))
      fi
    else
      printf 'ci-janitor: sweep-1 branch probe FAILED for run %s (branch %s:%s, %s) — NOT a proven 404, so the run is NOT cancelled (a transient auth/rate-limit/network error must never read as branch-deleted); gh diagnostic: %s\n' \
        "${run_id}" "${run_head_repo}" "${run_branch}" "${run_status}" "$(tr '\n' ' ' < "${probe_err}")" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
    fi
    continue
  fi
  if [[ ! "${cur_sha}" =~ ^[0-9a-fA-F]{40}$ ]]; then
    printf 'ci-janitor: sweep-1 branch probe returned malformed commit SHA %q for run %s (branch %s:%s, %s) — branch state is indeterminate, so the run is NOT cancelled\n' \
      "${cur_sha}" "${run_id}" "${run_head_repo}" "${run_branch}" "${run_status}" >&2
    probe_indeterminate=$((probe_indeterminate + 1))
    continue
  fi
  if [[ "${cur_sha}" != "${run_sha}" ]]; then
    echo "cancel: run ${run_id} (${run_head_repo}:${run_branch} ${run_status} head moved ${run_sha:0:9} -> ${cur_sha:0:9})"
    # Final pre-cancel guard, both halves atomically-close to the cancel:
    # (1) re-read the BRANCH to confirm the head has not moved BACK to run_sha — a
    # branch force-pushed back to run_sha since the moved-head check makes this
    # run CURRENT again, so skip the cancel; (2) re-derive held from ground truth
    # so a queued->pending transition since the snapshot takes the
    # readback-confirmed cancel path, not counted reaped off a stale held=""
    # while the held run silently no-ops the POST.
    if ! janitor_reconfirm_branch_stale; then
      continue
    fi
    janitor_refresh_held
    if janitor_reap superseded "${run_id}" "sweep-1 superseded ${run_status} CI run, ${run_head_repo}:${run_branch} head moved ${run_sha:0:9} -> ${cur_sha:0:9}" "${held}" \
        && [[ -z "${DRY_RUN}" ]]; then
      reaped=$((reaped + 1))
      janitor_cancelled_ids+="${run_id} "
    fi
    continue
  fi
  # The head is CURRENT and the branch exists: is the PR still OPEN? The state
  # is read LIVE from `pulls/<n>` for every PR the run belongs to, and read
  # AGAIN right before the cancel so a PR reopened in between is never reaped.
  closed_state="$(janitor_closed_prs_of_run "${run_prs}")"
  case "${closed_state}" in
    "none|"*|"open|"*) ;;
    "closed|"*)
      if janitor_sweep1_orphan_gate "every PR it belongs to is CLOSED (#${closed_state#closed|})" prs_closed; then
        recheck_state="$(janitor_closed_prs_of_run "${run_prs}")"
        if [[ "${recheck_state}" == "indeterminate|"* ]]; then
          printf 'ci-janitor: sweep-1 pre-cancel PR-state re-probe FAILED for run %s (%s:%s, %s): %s — NOT cancelling; an unreadable PR state must never read as closed\n' \
            "${run_id}" "${run_head_repo}" "${run_branch}" "${run_status}" "${recheck_state#indeterminate|}" >&2
          probe_indeterminate=$((probe_indeterminate + 1))
          continue
        fi
        if [[ "${recheck_state}" != "${closed_state}" ]]; then
          echo "skip: sweep-1 run ${run_id} (${run_status}) — its PRs no longer read ${closed_state} at cancel time (now ${recheck_state}); NOT cancelling"
          continue
        fi
        if ! janitor_reconfirm_attempt; then
          continue
        fi
        echo "cancel: run ${run_id} (${run_head_repo}:${run_branch} ${run_status}) — every PR it belongs to is CLOSED (#${closed_state#closed|}); ${orphan_reap_reason}; off-pool backstop for medium-defer-watchdog.yml"
        janitor_refresh_held
        if janitor_reap superseded "${run_id}" "sweep-1 ${run_status} CI run, PR #${closed_state#closed|} closed, ${orphan_reap_reason}" "${held}" \
            && [[ -z "${DRY_RUN}" ]]; then
          reaped=$((reaped + 1))
          janitor_cancelled_ids+="${run_id} "
        fi
      fi
      ;;
    "indeterminate|"*)
      printf 'ci-janitor: sweep-1 PR-state probe FAILED for run %s (%s:%s, %s): %s — NOT cancelling; an unreadable PR state must never read as closed\n' \
        "${run_id}" "${run_head_repo}" "${run_branch}" "${run_status}" "${closed_state#indeterminate|}" >&2
      probe_indeterminate=$((probe_indeterminate + 1))
      ;;
    *)
      printf 'ci-janitor: FATAL: janitor_closed_prs_of_run returned the unknown token %q for run %s\n' \
        "${closed_state}" "${run_id}" >&2
      exit 1
      ;;
  esac
done <<< "${sweep1_rows}"
janitor_outcome_summary superseded

# ── 2. Open PR heads with NO CI pull_request run ─────────────
# REST, not `gh pr list` (GraphQL) — same rows, and the host layer shares the
# operator's tight GraphQL budget.
max_head_attempts="$(positive_int_or_default CI_JANITOR_MAX_HEAD_ATTEMPTS \
  "${CI_JANITOR_MAX_HEAD_ATTEMPTS:-${JANITOR_MAX_HEAD_ATTEMPTS_DEFAULT}}" "${JANITOR_MAX_HEAD_ATTEMPTS_DEFAULT}")"
max_no_decision="$(positive_int_or_default CI_JANITOR_MAX_NO_DECISION_TICKS \
  "${CI_JANITOR_MAX_NO_DECISION_TICKS:-${JANITOR_MAX_NO_DECISION_TICKS_DEFAULT}}" "${JANITOR_MAX_NO_DECISION_TICKS_DEFAULT}")"
attempt_ceiling_reached=0
no_decision_escalated=0
deterministic_refused=0
stale_base_escalated=0
throttle_deferred=0
JANITOR_RERUN_KEEP=""
# A HOST-wide fact: read once per tick, not once per head.
throttle_state="$(janitor_pool_throttled)"
case "${throttle_state%%|*}" in
  paused) echo "ci-janitor: the base pool is deliberately DRAINED (${throttle_state#paused|}) — sweep 2 defers every rerun this tick" >&2 ;;
  clear) ;;
  *) echo "ci-janitor: base-pool throttle state unavailable — ${throttle_state#unknown|}; reruns are never deferred on missing information" ;;
esac
# One conditional page, every page only when it is full (janitor_list_lines, 2026-12-09).
if ! prs="$(janitor_list_lines "repos/${REPO}/pulls?state=open&per_page=100" \
    '.[] | "\(.number) \(.head.sha) \(.head.ref) \(.head.repo.full_name) \(.updated_at)"' 2>"${probe_err}")"; then
  echo "ci-janitor: open-PR probe FAILED for ${REPO}: $(tr '\n' ' ' < "${probe_err}") — no head is rerun this tick; the later sweeps still run" >&2
  janitor_contain_probe_fault rerun "open-PR listing" "$(cat "${probe_err}")"
  # Nothing is pruned on an unread listing: pruning drops the counters of every
  # head NOT in it, so an empty one would reset every head's attempt budget.
  prs=""
elif [[ -z "${DRY_RUN}" ]]; then
  janitor_prune_counters "${prs}"
fi
