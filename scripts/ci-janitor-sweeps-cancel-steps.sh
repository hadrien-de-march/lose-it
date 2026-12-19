# shellcheck shell=bash
# ci-janitor-sweeps.sh part: the steps split out of janitor_cancel_run (size cap, #1489).
# Sourced by ci-janitor-sweeps.sh right after ci-janitor-sweeps-cancel.sh; it runs in that shell. Not executable on its own.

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
    rm -f "${cancel_err}"
    # refusal_policy=phantom: the force endpoint must independently repeat the
    # exact phantom refusal before it is tolerated. A 401/403/5xx remains fatal.
    # The held/no-op caller above keeps the fatal default.
    janitor_force_cancel_run "${run_id}" "${context}" phantom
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
