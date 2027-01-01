# shellcheck shell=bash
# ci-janitor-sweeps.sh part: the steps split out of janitor_cancel_run (size cap, #1489).
# Sourced by ci-janitor-sweeps.sh right after ci-janitor-sweeps-cancel.sh; it runs in that shell. Not executable on its own.

# A refused cancel of a run that has ended is no failure, also in the seconds before GitHub closes the run
# Split out of janitor_cancel_run for the size cap (#1489) and called in place, so it runs in
# janitor_cancel_run's scope.
_cancel_run_over() {
  # GitHub closes a finished run some seconds after its last job. Until then it refuses a cancel as "not in
  # progress" while the run still reads in_progress. After exactly that refusal the run is read again, and when
  # it stays open its jobs are read: with every one of them over, no runner slot is burning.
  # A held="held" caller stops at the second reading. It cancels to free the run's CONCURRENCY slot, which a
  # finished run that GitHub leaves open still holds (sweep 4b, STRANDED), so there the refusal stays a failure.
  local over="" rc=0
  if [[ "${run_state%% *}" == "completed" ]]; then
    over="already completed (status/conclusion: ${run_state}) — concurrent janitor layer or the run itself beat this cancel"
  elif grep -qF 'Cannot cancel a workflow run that is not in progress' "${cancel_err}"; then
    janitor_confirm_completed "${run_id}" "${context}" || rc=$?
    if [[ "${rc}" -eq 0 ]]; then
      over="ended by itself: it reads completed seconds after GitHub refused the cancel"
    elif [[ "${rc}" -eq 1 && "${held}" != "held" ]] && janitor_every_job_over "${run_id}" "${cancel_err}"; then
      over="is over: every job of it has ended and GitHub refused the cancel as not in progress"
    fi
  fi
  [[ -n "${over}" ]] || return 0
  echo "no-op: run ${run_id} (${context}) ${over}"
  rm -f "${cancel_err}"
  { __r__cancel_run_over=1; return 0; }
}

# janitor_every_job_over <run_id> <refusal_file> — 0 when every job of the run's newest attempt has ended, read from
# every page. A live job, a run without jobs and an unreadable listing return 1, with what was read added to
# <refusal_file>, so the failure names it.
janitor_every_job_over() {
  local live jobs_err
  jobs_err="$(mktemp)"
  live="$(gh_api_slurp_jq "${jobs_err}" \
    '[.[].jobs[].status] | if length == 0 then "none listed" else map(select(. != "completed")) | length end' \
    "repos/${REPO}/actions/runs/$1/jobs?per_page=100")" || live="unreadable: $(tr '\n' ' ' < "${jobs_err}")"
  rm -f "${jobs_err}"
  [[ "${live}" != "0" ]] || return 0
  echo "live jobs of the run: ${live}" >> "$2"
  return 1
}

# A 409 'has not yet queued' phantom is escalated to a phantom-tolerant force-cancel
# Split out of janitor_cancel_run for the size cap (#1489) and called in place, so it runs in
# janitor_cancel_run's scope.
_cancel_phantom_escalate() {
  # GitHub-side phantom (observed: run 27150761294, queued 28+ days): cancel
  # returns HTTP 409 "Cannot cancel a workflow re-run that has not yet
  # queued" while the run stays 'queued' forever under plain cancel. The
  # runner-health watchdog tolerates the same class via
  # RUNNER_HEALTH_ZOMBIE_ALLOWLIST for the same reason: failing loud on it
  # every tick keeps the janitor red forever and trains the operator to
  # ignore real reds. ESCALATE to force-cancel (it bypasses the state machine
  # that 409s the plain cancel and can kill zombies support used to own);
  # if even that fails, tolerate LOUDLY (echoed every tick, never counted as
  # reaped). Every other still-live cancel failure stays fatal.
  if grep -Eiq "${JANITOR_NOT_QUEUED_PATTERN}" "${cancel_err}"; then
    echo "ci-janitor: run ${run_id} (${context}) 409'd the plain cancel ('has not yet queued' phantom, run stuck '${run_state}') — escalating to force-cancel"
    # Sweep 1's facts count only when this refusal was an HTTP 409 and the run read queued right after it.
    if [[ "${run_state}" != "queued null" ]] || ! grep -qF 'HTTP 409' "${cancel_err}"; then
      run_facts=""
    fi
    rm -f "${cancel_err}"
    # refusal_policy=phantom: the force endpoint must independently repeat the
    # exact phantom refusal before it is tolerated. A 401/403/5xx remains fatal.
    # The held/no-op caller above keeps the fatal default.
    janitor_force_cancel_run "${run_id}" "${context}" phantom "${run_facts:-}"
    { __r__cancel_phantom_escalate=$?; return 0; }
  fi
  return 0
}

# GitHub accepted the plain cancel; a held run must be read back and escalated to force-cancel when it
# absorbed it
# Split out of janitor_cancel_run for the size cap (#1489) and called in place, so it runs in
# janitor_cancel_run's scope.
_cancel_accepted() {
  if gh api -X POST "repos/${REPO}/actions/runs/${run_id}/cancel" \
      >/dev/null 2>"${cancel_err}"; then
    rm -f "${cancel_err}"
    if [[ "${held}" != "held" ]]; then
      # A live queued/in_progress run honours an accepted plain cancel; keep
      # the fast path readback-free.
      { __r__cancel_accepted=0; return 0; }
    fi
    janitor_confirm_completed "${run_id}" "${context}"
    case $? in
      0)
        { __r__cancel_accepted=0; return 0; }
        ;;
      1)
        echo "ci-janitor: held run ${run_id} (${context}) absorbed an ACCEPTED plain cancel as a silent no-op — escalating to force-cancel"
        janitor_force_cancel_run "${run_id}" "${context}"
        { __r__cancel_accepted=$?; return 0; }
        ;;
      *)
        # UNVERIFIABLE: the readback probe failed, so the cancel outcome is
        # UNKNOWN — escalating a force-cancel blind would act on state we
        # cannot read, and reporting benign would hide a possibly-unreaped
        # run. Probe failures are fatal (established taxonomy).
        echo "ci-janitor: held run ${run_id} (${context}) ACCEPTED the plain cancel but the completed-readback probe FAILED — cancel outcome UNKNOWN; refusing to act blind" >&2
        exit 1
        ;;
    esac
  fi
  return 0
}

#: A run whose cancel GitHub refuses is listed under its own cause only once it has waited longer than this (24 h).
JANITOR_REFUSED_CANCEL_MIN_AGE_SECONDS=86400

# janitor_refused_cancel_fits <run_state> <force_refusal> <run_facts>
# — 0 when a run whose cancel and force-cancel GitHub refused has the shape of github_refuses_cancel. <run_facts> is
#   sweep 1's `branch_deleted|<listed status>|<attempt>|<attempt start>`, empty unless the branch was gone at the last
#   look and the run read queued after the plain cancel. Every condition must hold: `queued` in the listing and after
#   the force-cancel, attempt 1, older than the minimum age, and the force-cancel refused with HTTP 409 in other words
#   than "has not been queued yet" (the phantom tolerance judges those). An unreadable age returns 1.
janitor_refused_cancel_fits() {
  local run_state="$1" force_refusal="$2" proof status attempt started started_epoch
  IFS='|' read -r proof status attempt started <<< "$3"
  [[ "${proof}" == "branch_deleted" && "${status}" == "queued" && "${attempt}" == "1" ]] || return 1
  [[ "${run_state}" == "queued null" && "${force_refusal}" == *"HTTP 409"* ]] || return 1
  ! grep -Eiq "${JANITOR_NOT_QUEUED_PATTERN}" <<< "${force_refusal}" || return 1
  started_epoch="$(utc_epoch_of "${started}")" || return 1
  [[ $(( $(date +%s) - started_epoch )) -gt "${JANITOR_REFUSED_CANCEL_MIN_AGE_SECONDS}" ]]
}

# janitor_run_never_started <run_id> <context>
# — 0 when no listed job of the run has started or ended, read from every page. A job that did, and an unreadable
#   listing, return 1 with what was read on stderr.
janitor_run_never_started() {
  local moved jobs_err
  jobs_err="$(mktemp)"
  moved="$(gh_api_slurp_jq "${jobs_err}" \
    '[.[].jobs[] | select(.status == "in_progress" or .status == "completed")] | length' \
    "repos/${REPO}/actions/runs/$1/jobs?per_page=100")" || moved="unreadable: $(tr '\n' ' ' < "${jobs_err}")"
  rm -f "${jobs_err}"
  [[ "${moved}" != "0" ]] || return 0
  echo "ci-janitor: run $1 ($2) is not listed as github_refuses_cancel: its jobs that started or ended: ${moved}" >&2
  return 1
}

# A refused force-cancel of an old queued run on a deleted branch: list the run instead of failing the tick
# Split out of _force_cancel_refused for the size cap (#1489) and called in place, so it runs in
# _force_cancel_refused's scope.
_force_cancel_listed() {
  [[ "${refusal_policy}" == "phantom" && -n "${run_facts}" ]] || return 0
  janitor_refused_cancel_fits "${fc_state}" "${force_refusal}" "${run_facts}" || return 0
  janitor_run_never_started "${run_id}" "${context}" || return 0
  echo "not cancellable: run ${run_id} (${context}), queued since ${run_facts##*|}: GitHub refused cancel and force-cancel ($(tr '\n' ' ' < "${fc_err}"))"
  rm -f "${fc_err}"
  __r__force_cancel_refused=4
}
