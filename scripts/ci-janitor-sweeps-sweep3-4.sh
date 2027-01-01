# shellcheck shell=bash
# ci-janitor-sweeps.sh, part 12 of 15: sweep 3 (superseded Main CI runs) and sweep 4 (hung runs).
# Sourced by ci-janitor-sweeps.sh at this point of the run (split for the size cap, #1489); it runs in
# that shell: same variables, options and traps. Not executable on its own.

if [[ "${main_ci_workflow_present}" -eq 1 ]]; then
  main_sweep_readable=1
  default_branch=""
  main_sha=""
  if ! main_head_record="$(resolve_default_branch_head)"; then
    echo "ci-janitor: cannot resolve the repository default-branch head for sweep-3 in ${REPO} — no Main CI run is swept this tick" >&2
    janitor_contain_probe_fault main-ci "default-branch head probe" "$(cat "${probe_err}")"
    main_sweep_readable=0
  else
    IFS=$'\t' read -r default_branch main_sha <<< "${main_head_record}"
    if [[ -z "${default_branch}" || -z "${main_sha}" ]]; then
      printf 'ci-janitor: malformed default-branch head record for %s: [%s] — no Main CI run is swept this tick\n' \
        "${REPO}" "${main_head_record}" >&2
      janitor_contain_probe_fault main-ci "default-branch head record"
      main_sweep_readable=0
    fi
  fi
  # Recent Main CI runs with ground-truth did_start enrichment (shared helper —
  # same source of truth as the push canceller; the jobs probe disambiguates an
  # equal-timestamp cancelled run so a queued auto-cancel can't count toward K
  # and an instant-start preemption isn't missed). No --paginate: the K-bound
  # only looks back to the last COMPLETED run, always within the newest 40.
  if [[ "${main_sweep_readable}" -eq 1 ]] && \
      ! main_runs_json="$(bash "${SWEEPS_DIR}/main_ci_supersede_runs.sh" "${REPO}" "${default_branch}" 2>"${probe_err}")"; then
    echo "ci-janitor: Main CI run-list fetch/enrich FAILED for ${REPO}: $(tr '\n' ' ' < "${probe_err}") — no Main CI run is swept this tick" >&2
    janitor_contain_probe_fault main-ci "Main CI run-list fetch/enrich" "$(cat "${probe_err}")"
    main_sweep_readable=0
  fi
  # Decide (K-bounded). LOUD on failure: unlike the best-effort push canceller,
  # the janitor is the authoritative layer (#4437: a swallowed decision would
  # let a superseded run keep burning its slot while the tick reports success).
  # The module's per-run keep/cancel rationale streams to stderr. A failed
  # decision may have printed part of its output first, so that output is
  # DISCARDED: a partial verdict list must never reach the cancel loop.
  if [[ "${main_sweep_readable}" -eq 1 ]] && ! main_decisions="$(printf '%s' "${main_runs_json}" \
      | python3 "${SWEEPS_DIR}/main_ci_supersede.py" --main-sha "${main_sha}" --main-branch "${default_branch}" --include-status)"; then
    echo "ci-janitor: sweep-3 Main CI supersede decision FAILED for ${REPO} (see stderr above) — the oracle gave no verdict; no Main CI run is swept this tick" >&2
    janitor_contain_probe_fault main-ci "Main CI supersede decision"
    main_decisions=""
  fi
  while IFS=$'\t' read -r run_id expected_status expected_attempt expected_did_start reason superseder; do
    [[ -z "${run_id}" ]] && continue
    # The run list/decision may take long enough for another merge to advance
    # the default branch. Re-resolve name + tip immediately before every
    # mutation. A rename or changed tip makes the whole decision snapshot
    # stale; abort and recompute next tick.
    if ! live_main_head_record="$(resolve_default_branch_head)"; then
      echo "ci-janitor: pre-cancel default-branch revalidation FAILED for ${REPO}" >&2
      exit 1
    fi
    IFS=$'\t' read -r live_default_branch live_main_sha <<< "${live_main_head_record}"
    if [[ "${live_default_branch}" != "${default_branch}" || "${live_main_sha}" != "${main_sha}" ]]; then
      echo "ci-janitor: default branch changed from ${default_branch}@${main_sha} to ${live_default_branch}@${live_main_sha} after sweep-3 decision; refusing stale cancellations and retrying next tick" >&2
      exit 1
    fi
    # K distinguishes free queued cleanup from a started preemption. Re-read the
    # exact run at the mutation boundary: if it started after the decision
    # snapshot, the old queued rationale must never spend a cancellation beyond
    # K. The next tick recomputes the whole chain from ground truth.
    if ! live_run_record="$(gh api "repos/${REPO}/actions/runs/${run_id}" \
        --jq '[((.path // "") | split("@")[0]), .event, .status, .head_sha, (.run_attempt // 1)] | @tsv' 2>"${probe_err}")"; then
      echo "ci-janitor: pre-cancel exact-run revalidation FAILED for Main CI run ${run_id}: $(tr '\n' ' ' < "${probe_err}")" >&2
      exit 1
    fi
    IFS=$'\t' read -r live_run_path live_run_event live_run_status live_run_sha live_run_attempt <<< "${live_run_record}"
    # Identity is the base-owned workflow FILE (.path), not the mutable REST
    # .name: a Main CI workflow that sets run-name replaces .name with a custom
    # banner, so a name check would abort every cancellation here. Match the same
    # main-ci.yml path used for candidate selection.
    # A push candidate is superseded by the tip, so it must not BE the tip. A
    # dispatch candidate (OPERATOR RULING 2026-09-28) is superseded by a newer
    # run on a descendant SHA, which the decision proved; its head_sha is the
    # tip at dispatch time and may legitimately equal the live tip.
    superseded_identity=0
    if [[ "${live_run_path}" == ".github/workflows/main-ci.yml" && -n "${live_run_sha}" ]]; then
      case "${live_run_event}" in
        push) [[ "${live_run_sha}" == "${main_sha}" ]] || superseded_identity=1 ;;
        workflow_dispatch) superseded_identity=1 ;;
      esac
    fi
    if [[ "${superseded_identity}" -ne 1 ]]; then
      echo "ci-janitor: Main CI run ${run_id} no longer satisfies the superseded push/dispatch-run identity at the pre-cancel boundary (path=${live_run_path}, event=${live_run_event}, status=${live_run_status}, head=${live_run_sha}); refusing the stale cancellation and retrying next tick" >&2
      exit 1
    fi
    # GitHub reruns reuse the workflow-run ID. Bind the mutation to the same
    # attempt that consumed the decision-time K budget, or a concurrent rerun
    # could turn attempt N into N+1 and receive an unauthorised K+1 cancel.
    if [[ "${live_run_attempt}" != "${expected_attempt}" ]]; then
      echo "ci-janitor: Main CI run ${run_id} changed run_attempt from decision-time ${expected_attempt} to ${live_run_attempt} before cancellation; refusing the stale K-budget decision and retrying next tick" >&2
      exit 1
    fi
    # A run that completed naturally between decision and mutation already
    # released its runner slot. That is a benign stale decision, not a host
    # maintenance failure, but it invalidates the remaining K-budget snapshot.
    # Other transitions stay fatal: notably, queued -> in_progress changes a
    # free cleanup into a K-budgeted preemption.
    if [[ "${live_run_status}" == "completed" ]]; then
      echo "skip: Main CI run ${run_id} completed after the sweep-3 decision; abandoning the stale cancellation snapshot and retrying next tick"
      break
    fi
    if [[ "${live_run_status}" != "${expected_status}" ]]; then
      echo "ci-janitor: Main CI run ${run_id} changed status from decision-time ${expected_status} to ${live_run_status} before cancellation; refusing the stale K-budget decision and retrying next tick" >&2
      exit 1
    fi
    # did_start ground-truth revalidation (hstack#1432, operator
    # option A). A FREE-reap candidate — decision-time status a pre-start state
    # (queued/pending/waiting/requested) that had NOT occupied a runner, so
    # decision-time did_start=false — can have its gate approved, RUN a job, and
    # return to a SECOND pre-start gate (waiting/requested) before this readback. Its
    # status is unchanged and its attempt is unchanged, so every check above passes,
    # yet it now occupied a runner and is no longer free: cancelling it as free would
    # spend a cancellation OUTSIDE the K/K+2 starvation bound. An earlier form compared
    # run_started_at > created_at, but GitHub stamps BOTH to the SAME second on a
    # zero-queue instant start, so a run that started AND re-gated within that one
    # second reads run_started_at == created_at (not strictly greater) — the timestamp
    # test cleared it and the free reap was still wrongly cancelled. Re-probe the
    # per-run jobs API AUTHORITATIVELY instead (the SAME query
    # main_ci_supersede_runs.sh uses to disambiguate did_start): a run with >=1 job
    # a machine took (runner_id above 0) provably occupied a runner, with no same-second
    # blind spot. Refuse the stale free cancellation and let the next tick recompute
    # did_start under the K-bound, exactly as queued -> in_progress stays fatal above.
    # Only FREE reaps are gated: a K-bounded candidate already counts against K — a
    # started-then-gate-held run carries expected_did_start=true and an
    # in_progress-expected cancel carries a non-pre-start expected_status, so neither
    # reaches this branch (avoiding a jobs-API call on every K-bounded cancel). A
    # jobs-probe FAILURE is FATAL — did_start must never be GUESSED, symmetric with the
    # helper's fail-loud jobs probe; the next tick retries when the API recovers.
    if [[ "${expected_did_start}" == "false" ]]; then
      case "${expected_status}" in
        queued|pending|waiting|requested)
          if ! live_started_jobs="$(gh_api_slurp_jq "${probe_err}" \
              '[.[].jobs[] | select(.started_at != null and ((has("runner_id") | not) or (.runner_id // 0) > 0))] | length' \
              "repos/${REPO}/actions/runs/${run_id}/jobs?filter=all&per_page=100")"; then
            echo "ci-janitor: pre-cancel free-reap jobs re-probe FAILED for Main CI run ${run_id}: $(tr '\n' ' ' < "${probe_err}") — cannot resolve did_start; refusing the stale free cancellation and retrying next tick (did_start must never be guessed)" >&2
            exit 1
          fi
          if [[ "${live_started_jobs}" -gt 0 ]]; then
            echo "ci-janitor: Main CI run ${run_id} was a free-reap ${expected_status} candidate at the decision (did_start=false) but its jobs API now reports ${live_started_jobs} job(s) a machine took (it has occupied a runner since the decision); refusing the stale free cancellation and retrying next tick so the K-bound recomputes from ground truth" >&2
            exit 1
          fi
          ;;
      esac
    fi
    # A dispatch candidate (last column: its superseder) is valid only while
    # that superseder can still give the verdict discharging it. The SAME
    # helper the canceller workflow uses; any non-zero answer is a stale
    # snapshot here, refused like every other one above. A run that was cancelled
    # before is proven again there too, a push run with no superseder included.
    if [[ -n "${superseder}" || "${expected_did_start}" == "cancelled" ]]; then
      if ! sup_why="$(bash "${SWEEPS_DIR}/main_ci_supersede_still_valid.sh" "${REPO}" "${run_id}" \
          "${expected_status}" "${expected_attempt}" "${expected_did_start}" ${superseder:+"${superseder}"} \
          2>"${probe_err}")"; then
        echo "ci-janitor: Main CI run ${run_id} failed its revalidation (${sup_why:-$(tr '\n' ' ' < "${probe_err}")}); refusing the stale cancellation and retrying next tick" >&2
        exit 1
      fi
    fi
    echo "cancel: Main CI run ${run_id} — ${reason}"
    # #4437: count main_reaped ONLY after a confirmed cancel; a real cancel
    # failure exits red inside janitor_cancel_run with this context.
    # janitor_cancel_run handles DRY_RUN internally; the second predicate keeps
    # a simulated mutation out of the confirmed-mutation incident counters.
    #
    # ACCEPTED BOUND (operator decision 2026-07-20, option A -- hstack#1432): this
    # K-budget is computed per-process from the run list with no atomic
    # reservation, and main_ci_supersede.py has THREE independent callers, not
    # two: (1) the scheduled ci-janitor tick (this off-pool backstop) and (2) the
    # host-janitor launchd tick both run sweep-3 under the per-host lock, while
    # (3) the push-triggered "Main CI Supersede Cancel" workflow (the fast layer)
    # runs the same decision OUTSIDE that local lock -- the host tick is the
    # deliberate fallback for when the workflow layer is starved under pool
    # saturation. With chain = K-1 and superseded in_progress runs straddling the
    # protect-age boundary, each caller can independently read the same stale
    # cancel-count, compute budget = 1, and cancel a DIFFERENT run before another
    # caller async cancel is visible in the API. The two local lock-holders were
    # the earlier-accepted K+1; the independent push-triggered workflow adds at
    # most one more, so the worst-case overrun is K+2 instead of K. This overrun
    # is ACCEPTED: it is bounded (K+2, never unbounded), self-heals within one
    # tick (the extra cancels enter the chain next tick and the whole chain
    # recomputes from ground truth), and only ever cancels genuinely-superseded
    # runs (which SHOULD be cancelled). Serializing the callers (option B) would
    # remove the host-tick fallback resilience; a shared cross-process budget file
    # (option C) adds its own file-locking correctness surface to a fleet-wide
    # cancellation path. Neither cost is warranted for a bounded, self-healing
    # soft-rate-limit overrun. The next tick recomputes the whole chain from
    # ground truth, so the transient K+2 cannot accumulate.
    # main_ci_supersede.py emits pre-start candidates in EVERY gate-held state
    # (pending/waiting/requested), not just pending, and unlike sweep-1 (which fetches
    # only queued/in_progress/pending) sweep-3 can therefore cancel a waiting/requested
    # run. Those gate-held states ACCEPT a plain cancel POST and can silently no-op it
    # (#4805), so pass held="held" to force the readback+force-cancel path. queued
    # takes that path too (measured 2026-09-28): a plain cancel answered success
    # on ~30 QUEUED Main CI dispatch runs that stayed queued for hours, while
    # force-cancel settled each within ~20 s. in_progress honours a plain cancel
    # and stays on the readback-free fast path.
    main_held=""
    case "${live_run_status}" in
      queued|pending|waiting|requested) main_held="held" ;;
    esac
    # A run that was cancelled before has absorbed a plain cancel already: only
    # the force-cancel, after its own second look, frees the waiting line.
    [[ "${expected_did_start}" != "cancelled" ]] || main_held="held"
    # The held path polls between the plain cancel and its force-cancel; the
    # SAME revalidation the canceller workflow's helper runs then re-checks the
    # decision before the force-cancel (hstack#2289 07941090d).
    sweep3_still_eligible() {
      bash "${SWEEPS_DIR}/main_ci_supersede_still_valid.sh" "${REPO}" "${run_id}" \
        "${expected_status}" "${expected_attempt}" "${expected_did_start}" ${superseder:+"${superseder}"}
    }
    JANITOR_FORCE_CANCEL_GUARD=sweep3_still_eligible
    if janitor_reap main-ci "${run_id}" "sweep-3 ${reason}" "${main_held}" \
        && [[ -z "${DRY_RUN}" ]]; then
      main_reaped=$((main_reaped + 1))
      janitor_cancelled_ids+="${run_id} "
    fi
    JANITOR_FORCE_CANCEL_GUARD=""
  done <<< "${main_decisions}"
fi
janitor_outcome_summary main-ci

# ── 4. HUNG in_progress runs — dead-runner zombies (Batch 44) ──
# timeout-minutes is enforced BY THE RUNNER PROCESS. When a runner
# dies mid-job (host crash, listener kill, comms loss) the job sits
# `in_progress` FOREVER: GitHub's eviction is unreliable, no
# timeout fires, and the slot bookkeeping wedges (2026-07-07: an
# agent-review job ran 2h+ past its 40m cap on a killed temp
# runner, burning a slot for a PR that had already MERGED).
# A dead-runner zombie is identified at the JOB level, NEVER by run age.
# `timeout-minutes` is enforced by the runner PROCESS; a run whose youngest
# in_progress job is older than every job's own cap can only be a dead runner
# (a live runner would have fired the timeout). run_age is a cheap PRE-FILTER
# (a run younger than job_stale cannot yet hold a stale job) — it is NOT a
# grace window. The former 3h/5h run-age ceilings WERE such a grace window and
# they cost us: 2026-07-17 #4961 held 4 of 6 runners ~3h, yet the 3h gate
# blocked the reap for ~1h45m although every job was stuck at >2.5x its cap
# from minute 40. Fixed: run_age pre-filter == job_stale, so job-staleness
# drives the decision the moment a run could possibly host a stale job.
# Recovery for a still-open PR is sweep 2 on the NEXT tick: the newest
# cancelled exact-head run is rerun directly without mutating the PR or head.
hung_reaped=0
# " <run_id>=<stale seconds> " for every row sweep 4 derived a stale line for;
# sweep 4b reuses it as that run's WEDGE idle line.
zombie_stale_lines=" "
# 1 only when the in-progress listing below was READ. An empty `inprog` after a
# failed read is "unknown", never "nothing live": sweep 4b's witness pruning
# deletes every witness absent from the listing, so it is gated on this flag.
inprog_listing_read=1
now_epoch="$(date +%s)"
# shellcheck disable=SC2016  # $prs is a jq variable, not a shell variable.
if ! inprog="$(gh api "repos/${REPO}/actions/runs?status=in_progress&per_page=100" --paginate \
    --jq '.workflow_runs[] | select((((.path // "") | split("@")[0]) == ".github/workflows/ci.yml") or (((.path // "") | split("@")[0]) == ".github/workflows/main-ci.yml")) | [.id, .name, .path, .event, .head_sha, (.display_title // ""), (.run_started_at // .created_at), (.run_attempt // 1)] | @tsv' 2>"${probe_err}")"; then
  echo "ci-janitor: in-progress probe $(janitor_probe_outcome "$(cat "${probe_err}")") for ${REPO}: $(tr '\n' ' ' < "${probe_err}") — no hung or zombie run is evaluated this tick; sweep 5 still runs" >&2
  janitor_contain_probe_fault hung "in-progress run listing" "$(cat "${probe_err}")"
  inprog=""
  inprog_listing_read=0
fi
# Every per-run READ below that fails skips THAT run only (this run is not
# evaluated this tick; the next one is) through janitor_contain_probe_fault, so
# it is recorded and reds the tick at the END instead of ending it here. A run
# skipped before its stale line is derived is skipped by sweep 4b too.
while IFS=$'\t' read -r run_id run_name run_workflow_path run_event run_head_sha \
    run_display_title run_started run_attempt; do
  [[ -z "${run_id}" ]] && continue
  # A run already cancelled by sweep-1/sweep-3 this tick can still surface here
  # in_progress (GitHub's async cancel is eventually-consistent). Re-cancelling it
  # would double-count hung_reaped or turn the benign already-cancelled race into
  # a fatal cancel failure — skip it (recorded at each earlier confirmed cancel).
  case "${janitor_cancelled_ids}" in
    *" ${run_id} "*)
      echo "skip: sweep-4 run ${run_id} already cancelled earlier this tick (sweep-1/sweep-3); not re-cancelling"
      continue
      ;;
  esac
  if ! started_epoch="$(utc_epoch_of "${run_started}")" || [[ -z "${started_epoch}" ]]; then
    # A malformed/missing start timestamp must never SILENTLY exempt an
    # in-progress run from the dead-runner sweep — that data fault could leave
    # a hung run unreaped forever while every tick reports success. It is
    # named with the raw value and reds the tick, so the fault gets fixed.
    echo "ci-janitor: sweep-4 cannot parse run_started_at '${run_started}' for in-progress run ${run_id} (${run_name}) — refusing to silently skip a possibly-hung run: not evaluated this tick, and the tick reds at the end" >&2
    janitor_contain_probe_fault hung "run_started_at of run ${run_id}"
    continue
  fi
  age=$(( now_epoch - started_epoch ))
  # Derive from THIS run's event-associated workflow revision, not today's
  # checkout and not a single CI-wide value:
  # Main CI may legitimately have a larger max timeout than PR CI. Applying the
  # smaller workflow's line fleet-wide would reap a healthy long Main CI job.
  if ! run_workflow_revisions="$(resolve_run_workflow_revisions "${run_id}" "${run_event}" \
      "${run_head_sha}" "${run_display_title}")"; then
    echo "ci-janitor: sweep-4 cannot authenticate the event workflow revisions for ${run_name} run ${run_id} — not evaluated this tick" >&2
    janitor_contain_probe_fault hung "workflow revisions of run ${run_id}"
    continue
  fi
  if ! job_stale="$(derive_run_job_stale_seconds "${run_workflow_path}" "${run_workflow_revisions}")"; then
    echo "ci-janitor: sweep-4 cannot derive the dead-runner threshold for ${run_name} run ${run_id} from ${run_workflow_path}@${run_workflow_revisions// /+} — not evaluated this tick" >&2
    janitor_contain_probe_fault hung "dead-runner threshold of run ${run_id}"
    continue
  fi
  zombie_stale_lines+="${run_id}=${job_stale} "
  echo "ci-janitor: sweep-4 ${run_name} run ${run_id} stale line ${job_stale}s (${run_workflow_path}@${run_workflow_revisions// /+} conservative max timeout-minutes + configured safety margin)"
  ceiling="${job_stale}"   # run-age pre-filter == job_stale (efficiency only, NOT grace)
  if [[ "${age}" -gt "${ceiling}" ]]; then
    # Run AGE alone is NOT proof of a zombie: it includes QUEUE time, and under
    # pool saturation a healthy run legitimately spends a long time queued
    # between jobs (2026-07-07: PR #4426's run crossed the old 3h ceiling with
    # its unit shards alive for only 25 min — an age-only sweep would have
    # cancelled the operator's priority PR mid-test). So confirm at the JOB
    # level: a dead-runner zombie REQUIRES at least one job stuck in_progress
    # past job_stale (its runner-enforced timeout could not fire). Evict only
    # when in_progress jobs exist AND none is younger than job_stale.
    if ! job_ages="$(gh_api_slurp_jq "${probe_err}" \
        '[.[].jobs[] | select(.status=="in_progress") | (now - (.started_at|fromdateiso8601))] | "\(length) \(min // 0 | floor)"' \
        "repos/${REPO}/actions/runs/${run_id}/jobs?per_page=100")"; then
      echo "ci-janitor: sweep-4 job-aliveness probe FAILED for run ${run_id}: $(tr '\n' ' ' < "${probe_err}") — this run is NOT evaluated this tick; the next run is" >&2
      janitor_contain_probe_fault hung "job-aliveness probe for run ${run_id}" "$(cat "${probe_err}")"
      continue
    fi
    job_count="${job_ages%% *}"; youngest_age="${job_ages##* }"
    # ZERO in_progress jobs is NOT a zombie: the run is between jobs with work
    # QUEUED (waiting for a runner under saturation) or is already finishing —
    # there is no stuck job whose runner died, so never cancel it (#4967: an
    # early job completing with dependents still queued returned "0 0" and the
    # old fall-through cancelled healthy CI at 75m).
    if [[ "${job_count}" -eq 0 ]]; then
      echo "alive: ${run_name} run ${run_id} is ${age}s old but has NO in_progress job (between jobs / queued under saturation) — not a dead-runner zombie. Skipping."
      continue
    fi
    if [[ "${youngest_age}" -lt "${job_stale}" ]]; then
      echo "alive: ${run_name} run ${run_id} is ${age}s old but its youngest in_progress job started ${youngest_age}s ago (< ${job_stale}s stale line) — long queue wait, not a dead-runner zombie. Skipping."
      continue
    fi
    # Revalidate the attempt identity immediately before the cancel. The
    # in-progress snapshot, the workflow-revision probe, and the job-aliveness
    # probe above all read state from earlier instants. If the stale attempt
    # completed and GitHub started a RERUN under the SAME run id in that window,
    # the reused row is now a HEALTHY new attempt (its jobs are young) —
    # cancelling it would kill a good run. Only cancel while the target is still
    # the exact stale attempt we judged hung. A re-read failure never cancels:
    # the run is skipped and the fault reds the tick at the end.
    if ! current_attempt_state="$(gh api "repos/${REPO}/actions/runs/${run_id}" \
        --jq '"\(.run_attempt) \(.status)"' 2>"${probe_err}")"; then
      echo "ci-janitor: sweep-4 attempt revalidation probe FAILED for ${run_name} run ${run_id}: $(tr '\n' ' ' < "${probe_err}") — NOT cancelling" >&2
      janitor_contain_probe_fault hung "attempt revalidation of run ${run_id}" "$(cat "${probe_err}")"
      continue
    fi
    current_attempt="${current_attempt_state%% *}"
    current_status="${current_attempt_state##* }"
    if [[ "${current_attempt}" != "${run_attempt}" || "${current_status}" != "in_progress" ]]; then
      echo "skip: sweep-4 run ${run_id} (${run_name}) changed since it was judged hung (attempt ${run_attempt}->${current_attempt:-<absent>}, status now ${current_status:-<absent>}) — a rerun may have started under the reused id; NOT cancelling the healthy attempt"
      continue
    fi
    # Revalidate the JOB-level state too, atomically-close to the cancel. The
    # run-level attempt/status re-read above does NOT observe a QUEUED job that
    # STARTED since the job-aliveness probe: a newly-started job leaves
    # run_attempt unchanged and status still in_progress, yet means a LIVE runner
    # just picked up work, so the run is no longer a dead-runner zombie.
    # Cancelling it on the obsolete job-age snapshot would kill a newly-healthy
    # run. Re-snapshot the in_progress job ages and re-apply the EXACT zombie
    # predicate on FRESH data (>=1 in_progress job AND none younger than
    # job_stale); abort the cancel if a runner has since come alive or the stuck
    # job cleared. A re-read failure never cancels: the run is skipped and the
    # fault reds the tick at the end.
    if ! recheck_job_ages="$(gh_api_slurp_jq "${probe_err}" \
        '[.[].jobs[] | select(.status=="in_progress") | (now - (.started_at|fromdateiso8601))] | "\(length) \(min // 0 | floor)"' \
        "repos/${REPO}/actions/runs/${run_id}/jobs?per_page=100")"; then
      echo "ci-janitor: sweep-4 pre-cancel job-aliveness revalidation FAILED for ${run_name} run ${run_id}: $(tr '\n' ' ' < "${probe_err}") — NOT cancelling" >&2
      janitor_contain_probe_fault hung "pre-cancel job-aliveness revalidation of run ${run_id}" "$(cat "${probe_err}")"
      continue
    fi
    recheck_job_count="${recheck_job_ages%% *}"; recheck_youngest_age="${recheck_job_ages##* }"
    if [[ "${recheck_job_count}" -eq 0 || "${recheck_youngest_age}" -lt "${job_stale}" ]]; then
      echo "skip: sweep-4 run ${run_id} (${run_name}) is no longer a dead-runner zombie at cancel time (job-aliveness re-snapshot: ${recheck_job_count} in_progress job(s), youngest ${recheck_youngest_age}s vs ${job_stale}s stale line; the earlier snapshot had ${job_count} job(s) youngest ${youngest_age}s) — a queued job started or the stuck job cleared, so a live runner is now working; NOT cancelling the healthy run"
      continue
    fi
    echo "cancel: HUNG ${run_name} run ${run_id} in_progress for ${age}s; ${job_count} in_progress job(s), youngest ${youngest_age}s >= ${job_stale}s stale line — dead-runner zombie (job timeouts cannot fire without a live runner)"
    if janitor_reap hung "${run_id}" "sweep-4 hung ${run_name} run, youngest in_progress job ${youngest_age}s >= ${job_stale}s stale line, all jobs stale" \
        && [[ -z "${DRY_RUN}" ]]; then
      hung_reaped=$((hung_reaped + 1))
      janitor_cancelled_ids+="${run_id} "
    fi
  fi
done <<< "${inprog}"
