# shellcheck shell=bash
# host-janitor-tick.sh, part 8 of 8: the tick body: preflight checks, the heartbeat mutual guard and the janitor sweeps.
# Sourced by host-janitor-tick.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

# From this point the directory was created by this tick. Install cleanup
# BEFORE probing/writing owner metadata so every failure in that setup window
# removes the incomplete lock instead of stranding future ticks.
trap cleanup EXIT
# A terminating signal must run the SAME cleanup, then die of that signal, so
# launchd and the shell above see the tick stopped rather than merely exiting.
# Without these traps bash still runs the EXIT trap on a signal -- but only
# after the foreground command returns, which for a wedged probe is never.
for _tick_signal in TERM INT HUP; do
  trap "tick_terminated_by ${_tick_signal}" "${_tick_signal}"
done
unset _tick_signal
owner_write_err="$(mktemp)"
# The stamp and every later comparison against it come from ONE function, so
# they cannot disagree about whitespace: the command substitution strips the
# trailing newline here exactly as it does on the reader side.
if ! self_start="$(drop_lifeline_write_end; process_start_identity "$$" "${owner_write_err}")"; then
  owner_write_detail="$(tr '\n' ' ' < "${owner_write_err}")"
  rm -f "${owner_write_err}"
  fail "cannot establish this tick's process identity: ${owner_write_detail:-ps failed without stderr}"
fi
[[ -n "${self_start}" ]] || fail "cannot establish this tick's process identity: ps returned no identity"
rm -f "${owner_write_err}"
if ! printf '%s\n' "$$" > "${LOCK_DIR}/pid"; then
  # A partial metadata set (pid present, process-start absent) would be
  # misread by cleanup's remove_owned_lock as a FOREIGN lock — the non-empty
  # pid mismatches the still-unset OWN_LOCK_PID — and RESTORED instead of
  # removed, stranding the mutex until the 900s stale-steal. Remove both so a
  # setup-window write failure leaves NO metadata; the all-empty incomplete
  # lock is what remove_owned_lock's empty==empty path already cleans up.
  rm -f "${LOCK_DIR}/pid" "${LOCK_DIR}/process-start"
  fail "cannot record lock PID in ${LOCK_DIR}/pid"
fi
if ! printf '%s\n' "${self_start}" > "${LOCK_DIR}/process-start"; then
  rm -f "${LOCK_DIR}/pid" "${LOCK_DIR}/process-start"
  fail "cannot record lock process identity in ${LOCK_DIR}/process-start"
fi
# Record the identity THIS process just stamped onto its lock so cleanup()'s
# remove_owned_lock can prove the lock is still ours before deleting it. If a
# later tick steals this lock and a third tick re-creates ${LOCK_DIR} under its
# own pid/start, remove_owned_lock refuses rather than delete a lock another
# tick still holds (the K+2 three-cancellation hazard).
OWN_LOCK_PID="$$"
OWN_LOCK_START="${self_start}"

# ── Guardian: re-bootstrap ci-heartbeat if IT is unloaded (mutual guard) ──────
# The heartbeat's §9 re-bootstraps THIS off-pool janitor when its launchd label
# is unloaded. This is the SYMMETRIC half: the janitor re-bootstraps the
# HEARTBEAT when its label is unloaded. Without it, a bootout'd or
# failed-to-load ci-heartbeat agent takes ALL of the heartbeat's §1-§11
# self-healing (including its §9 janitor guard) DARK, with nothing to revive it
# — the 2026-07-07 silent-through-reboot outage class (the heartbeat itself went
# un-remediating and only its logs survived). The two daemons run on independent
# launchd cadences (heartbeat 60s, janitor 180s), so whichever survives revives
# the other; only a simultaneous both-dead state waits for a login/RunAtLoad
# reload. Runs under the tick lock so two ticks never race the same bootstrap.
# Seams (<PREFIX>_HOST_JANITOR_* convention, PREFIX = repo.env_var_prefix via
# HOST_CI_ENV_PREFIX; read by indirect expansion, defaults preserve production
# behaviour): a stub launchctl / fake plist+installer let the tests exercise the
# guard without touching the real launchd domain or running the real installer.
_ov_launchctl="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_LAUNCHCTL"
LAUNCHCTL_BIN="${!_ov_launchctl:-launchctl}"
HEARTBEAT_LABEL="${HOST_CI_LABEL_PREFIX}ci-heartbeat"
_ov_hb_plist="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_HEARTBEAT_PLIST"
HEARTBEAT_PLIST="${!_ov_hb_plist:-${HOME}/Library/LaunchAgents/${HEARTBEAT_LABEL}.plist}"
_ov_hb_installer="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_HEARTBEAT_INSTALLER"
HEARTBEAT_INSTALLER="${!_ov_hb_installer:-${SCRIPT_DIR}/install-ci-heartbeat.sh}"
heartbeat_guard_failed=0
heartbeat_guard_failure_detail=""
heartbeat_probe_state="loaded"
if ! run_bounded "${PREFLIGHT_MAX_SECONDS}" "${LAUNCHCTL_BIN}" print "gui/${UID}/${HEARTBEAT_LABEL}"; then
  print_rc="${_bounded_rc}"
  print_err="${_bounded_err}"
  print_timed_out="${_bounded_timed_out}"
  print_bound_detail="${_bounded_bound_detail}"
  if [[ "${print_timed_out}" -eq 1 ]]; then
    echo "host-janitor-tick: ERROR — ${LAUNCHCTL_BIN} print gui/${UID}/${HEARTBEAT_LABEL} HUNG or exited without answering within the ${PREFLIGHT_MAX_SECONDS}s bound — ${print_bound_detail} (rc=${print_rc}). That is NOT evidence ${HEARTBEAT_LABEL} is unloaded, so this guard did NOT re-bootstrap it; check launchd responsiveness. launchctl output: ${print_err:-<none>}" >&2
    heartbeat_guard_failed=1
    heartbeat_guard_failure_detail="launchctl status probe for ${HEARTBEAT_LABEL} HUNG; heartbeat state is unknown"
  elif grep -Eqi 'could not find service|service .* not found|no such process' \
      <<<"${print_err}"; then
    heartbeat_probe_state="unloaded"
  else
    echo "host-janitor-tick: ERROR — launchctl status probe FAILED for ${HEARTBEAT_LABEL} (rc=${print_rc}): ${print_err:-no stderr}; refusing to classify the heartbeat as absent or unloaded" >&2
    heartbeat_guard_failed=1
    heartbeat_guard_failure_detail="launchctl status probe for ${HEARTBEAT_LABEL} failed; heartbeat state is unknown"
  fi
fi
if [[ "${heartbeat_probe_state}" == "unloaded" ]]; then
  if [[ ! -e "${HEARTBEAT_PLIST}" && ! -L "${HEARTBEAT_PLIST}" && \
        ! -e "${HEARTBEAT_INSTALLER}" && ! -L "${HEARTBEAT_INSTALLER}" ]]; then
    # The heartbeat layer is simply NOT INSTALLED for this consumer (no plist,
    # no installer). A dangling symlink is still an installed-but-broken
    # artifact and must take the recovery/fail-closed path below. Absence of
    # the optional layer is not an outage — a red
    # tick every 180s here would train operators to ignore real reds. Surfaced
    # every tick so the gap can never hide, but the tick stays healthy.
    echo "host-janitor-tick: heartbeat stack not installed for ${HEARTBEAT_LABEL} (no plist at ${HEARTBEAT_PLIST}, no installer at ${HEARTBEAT_INSTALLER}) — mutual-guard skipped; install the ci-heartbeat layer to enable it"
  else
    # Preserve each recovery attempt's own error output: when BOTH the
    # bootstrap and the installer fallback fail, the final ERROR line alone
    # cannot say WHY (launchctl refusal vs installer defect) — the outage
    # diagnosis needs the underlying stderr in this log.
    bootstrap_rc="not-run"
    bootstrap_err="plist ${HEARTBEAT_PLIST} does not exist, so bootstrap was not attempted"
    bootstrap_timed_out=0
    bootstrap_ok=0
    if [[ -f "${HEARTBEAT_PLIST}" ]]; then
      run_bounded "${PREFLIGHT_MAX_SECONDS}" "${LAUNCHCTL_BIN}" bootstrap "gui/${UID}" "${HEARTBEAT_PLIST}" \
        && bootstrap_ok=1
      bootstrap_rc="${_bounded_rc}"
      bootstrap_err="${_bounded_err}"
      bootstrap_timed_out="${_bounded_timed_out}"
    fi
    if [[ "${bootstrap_ok}" -eq 1 ]]; then
      echo "host-janitor-tick: REMEDIATED — re-bootstrapped ${HEARTBEAT_LABEL} with bootstrap rc=${bootstrap_rc}, timed_out=${bootstrap_timed_out} (${bootstrap_err:-<no output>}) (CI heartbeat was NOT loaded; its §1-§11 self-healing was dark)"
    else
      installer_rc="not-run"
      installer_err="${HEARTBEAT_INSTALLER} is not executable, so installer was not attempted"
      installer_timed_out=0
      installer_ok=0
      if [[ -x "${HEARTBEAT_INSTALLER}" ]]; then
        run_bounded "${PREFLIGHT_MAX_SECONDS}" bash "${HEARTBEAT_INSTALLER}" && installer_ok=1
        installer_rc="${_bounded_rc}"
        installer_err="${_bounded_err}"
        installer_timed_out="${_bounded_timed_out}"
      fi
      if [[ "${installer_ok}" -eq 1 ]]; then
        echo "host-janitor-tick: REMEDIATED — ran ${HEARTBEAT_INSTALLER} after bootstrap rc=${bootstrap_rc}, timed_out=${bootstrap_timed_out} (${bootstrap_err:-<no stderr>}); installer rc=${installer_rc}, timed_out=${installer_timed_out} (${installer_err:-<no output>}) (${HEARTBEAT_LABEL} plist was missing or bootstrap failed)"
      else
        echo "host-janitor-tick: ERROR — ${HEARTBEAT_LABEL} is unloaded and re-bootstrap FAILED: bootstrap rc=${bootstrap_rc}, timed_out=${bootstrap_timed_out} (${bootstrap_err:-<no output>}), installer rc=${installer_rc}, timed_out=${installer_timed_out} (${installer_err:-<no output>}); timed_out=1 means the command HUNG and was killed at the ${PREFLIGHT_MAX_SECONDS}s bound. ALL ci-heartbeat §1-§11 self-healing is DARK — run ${HEARTBEAT_INSTALLER}" >&2
        heartbeat_guard_failed=1
        heartbeat_guard_failure_detail="${HEARTBEAT_LABEL} is unloaded and could NOT be re-bootstrapped — all ci-heartbeat §1-§11 self-healing is DARK; run ${HEARTBEAT_INSTALLER}"
      fi
    fi
  fi
fi

# ── resolve sweep inputs, fail loud on every missing piece ────────────────
# Keep these gates AFTER the independent heartbeat guardian. A broken gh
# installation, missing sweeps checkout, or expired token must not prevent the
# surviving janitor daemon from reviving an unloaded heartbeat daemon.
[[ -x "${GH_BIN}" ]] || fail "gh not found/executable at ${GH_BIN} (brew install gh)"
[[ -f "${SWEEPS_SCRIPT}" ]] || fail "sweeps script missing at ${SWEEPS_SCRIPT} — this tick script must live in the repo's scripts/ directory"

# The credential NEVER TOUCHES DISK. It used to be captured into a temp file
# that only the EXIT and signal traps removed, so any death those traps cannot
# service -- SIGKILL, an OOM kill, a panic -- left a reusable token in a
# world-readable temp directory under a predictable name, available to every
# other job running as this user on the shared host. Registering the file for
# trap cleanup mitigated the ordinary exits and could not, by construction,
# mitigate the one that matters (agent-review HIGH on #1688).
#
# A command substitution keeps it in this shell only, which removes the failure
# mode rather than narrowing it -- and with it the entire secret-file cleanup
# mechanism, whose only registration this was. The token still reaches the
# child processes the same way it always did, through the exported variable.
gh_token_err="$(mktemp)" || fail "mktemp failed while resolving gh token"
gh_timeout_marker="$(mktemp)" || fail "mktemp failed while resolving gh token"
gh_token_rc=0
gh_timed_out=0
gh_token_out="$(drop_lifeline_write_end; with_timeout "${PREFLIGHT_MAX_SECONDS}" "${gh_timeout_marker}" "${GH_BIN}" auth token --user "${GH_ACCOUNT}" 2>"${gh_token_err}")" || gh_token_rc=$?
# Status first, marker second: see probe_ended_by_bound.
probe_ended_by_bound "${gh_token_rc}" "${gh_timeout_marker}" && gh_timed_out=1
gh_bound_detail="$(bound_outcome_detail "${gh_token_rc}" "${gh_timeout_marker}")"
rm -f "${gh_timeout_marker}"
if [[ "${gh_token_rc}" -ne 0 ]]; then
  gh_token_detail="$(tr '\n' ' ' < "${gh_token_err}")"
  rm -f "${gh_token_err}"
  if [[ "${gh_timed_out}" -eq 1 ]]; then
    fail "gh auth token --user ${GH_ACCOUNT} HUNG or exited without answering within the ${PREFLIGHT_MAX_SECONDS}s bound — ${gh_bound_detail} (rc=${gh_token_rc}); check network/keychain responsiveness. gh stderr: ${gh_token_detail:-<none>}"
  fi
  fail "could not resolve gh token for --user ${GH_ACCOUNT} (rc=${gh_token_rc}): ${gh_token_detail:-<no stderr>} — run gh auth status; the active gh account flips — the --user pin must stay"
fi
GH_TOKEN="$(printf '%s' "${gh_token_out}" | tr -d '\r\n')"
gh_token_out=""
gh_token_detail="$(tr '\n' ' ' < "${gh_token_err}")"
rm -f "${gh_token_err}"
[[ -n "${GH_TOKEN}" ]] || fail "gh auth token --user ${GH_ACCOUNT} returned an empty token; gh stderr: ${gh_token_detail:-<none>}"
[[ -z "${gh_token_detail}" ]] || echo "host-janitor-tick: WARNING — gh auth token --user ${GH_ACCOUNT} returned a token with stderr: ${gh_token_detail}" >&2

export GH_TOKEN
export REPO="${HOST_CI_REPO}"
export CI_JANITOR_SLOT_STATE_DIR="${SLOT_STATE_DIR}"
export CI_JANITOR_SLOT_STATE_LEGACY_DIR="${SLOT_STATE_LEGACY_DIR}"
# The heartbeat's base-pool throttle export (ci-heartbeat.sh §10d), derived with
# the SAME expression the heartbeat uses for its state dir, so sweep 2 defers
# reruns into a pool the heartbeat is draining on purpose. A caller's explicit
# value wins. An unresolvable pool root leaves it unset — which changes nothing
# in sweep 2 — and is SAID, but never reddens the tick: this is an advisory
# input, and a host not exercising its pool root this tick must not go red over
# it (the same rule as the lazy leaked-slot resolution below).
if [[ -z "${CI_JANITOR_THROTTLE_STATE_FILE:-}" ]]; then
  _hb_root_err="$(mktemp)"
  if resolve_runner_pool_root 2>"${_hb_root_err}"; then
    _ov_hb_state="${HOST_CI_ENV_PREFIX}_CI_HEARTBEAT_STATE_DIR"
    export CI_JANITOR_THROTTLE_STATE_FILE="${!_ov_hb_state:-${RUNNERS_ROOT}/${HOST_CI_SLUG}-ci-heartbeat}/base-throttle-state"
  else
    echo "host-janitor-tick: the heartbeat's throttle export is unavailable to sweep 2 this tick (the runner-pool root did not resolve: $(tr '\n' ' ' < "${_hb_root_err}")); reruns are never deferred on missing information"
  fi
  rm -f "${_hb_root_err}"
fi

# Run the sweeps and classify their exit per the ci-janitor-sweeps.sh contract.
# `set +e` is scoped tightly to this one invocation and re-armed immediately so
# the tick's own fail-loud behaviour is not weakened afterward.
set +e
# The sweeps run under the same with_timeout wrapper as every bounded probe:
# their own process group, SWEEPS_MAX_SECONDS of wall clock, then TERM and KILL
# to the whole group. Neither end of the probe lifeline goes into them, exactly
# as before the bound existed: the whole gh/runner tree under them would
# otherwise hold it, and a lifeline cut could not reach a wrapper until that
# tree had exited (see open_tick_lifeline). The wrapper therefore sees no
# lifeline and is bounded by its alarm alone. SWEEPS_PATH (the gh directory
# first) goes to the sweeps alone; see where it is built for why the tick itself
# never resolves a tool through that directory.
sweeps_timeout_marker="$(mktemp)" || fail "mktemp failed for the sweeps timeout marker"
PATH="${SWEEPS_PATH}" with_timeout "${SWEEPS_MAX_SECONDS}" "${sweeps_timeout_marker}" bash "${SWEEPS_SCRIPT}" 8<&- 9>&-
sweeps_status=$?
set -e
# Status first, marker second: see probe_ended_by_bound. Any sweep outcome is
# void once the bound fired, whatever the status says.
if probe_ended_by_bound "${sweeps_status}" "${sweeps_timeout_marker}"; then
  sweeps_bound_detail="$(bound_outcome_detail "${sweeps_status}" "${sweeps_timeout_marker}")"
  rm -f "${sweeps_timeout_marker}"
  fail "host maintenance sweeps did not finish within ${_ov_sweeps_max_seconds}=${SWEEPS_MAX_SECONDS}s (${sweeps_bound_detail}) — their whole process group was killed so this tick releases its lock; a hung gh or runner call is the usual cause, see the last lines above"
fi
rm -f "${sweeps_timeout_marker}"

# ── Reap compose stacks whose owning run is over ──────────────────────────
# Runs on every tick whose sweeps came back, and BEFORE their exit is
# classified: a failed sweep says nothing about whether a finished run left a
# Postgres running, and the classification's fail path exits. Non-fatal by
# design, like the donor: a stack this could not remove is waste, not a burning
# runner slot, and the next tick retries it, so reddening the tick here would
# train operators to ignore the reds that DO mean a slot is burning. It is
# still loud: the reaper's stderr and its exit or bound evidence land in this
# log. Like the sweeps it gets neither end of the probe lifeline, and it runs
# after this tick's holder identity is published, so (as for the sweeps) its
# bound restores liveness and is not part of the pre-sweeps lock budget.
run_stack_reaper() {
  local marker detail status=0
  local -a reaper_args=(--max-seconds "$(( REAPER_MAX_SECONDS - REAPER_SELF_STOP_MARGIN_SECONDS ))")
  if [[ -n "${DRY_RUN}" ]]; then
    reaper_args+=(--dry-run)
  fi
  if [[ ! -f "${STACK_REAPER}" ]]; then
    echo "host-janitor-tick: WARNING — orphaned-stack reaper missing at ${STACK_REAPER} (${_ov_stack_reaper}); compose stacks leaked by SIGKILLed CI jobs will NOT be reaped on this host" >&2
    return 0
  fi
  marker="$(mktemp)" || fail "mktemp failed for the orphaned-stack reaper timeout marker"
  PATH="${SWEEPS_PATH}" with_timeout "${REAPER_MAX_SECONDS}" "${marker}" \
    bash "${STACK_REAPER}" "${reaper_args[@]}" 8<&- 9>&- || status=$?
  if probe_ended_by_bound "${status}" "${marker}"; then
    detail="$(bound_outcome_detail "${status}" "${marker}")"
    echo "host-janitor-tick: WARNING — orphaned-stack reaper did not finish within ${_ov_reaper_max_seconds}=${REAPER_MAX_SECONDS}s (${detail}); its whole process group was killed and the next tick resumes the pass" >&2
  elif (( status != 0 )); then
    echo "host-janitor-tick: WARNING — orphaned-stack reaper exited ${status}; some leaked compose resources may remain and the next tick retries them (see its lines above)" >&2
  fi
  rm -f "${marker}"
}
run_stack_reaper
run_checkout_repack
run_pool_reclaim

if (( sweeps_status == 0 )); then
  tick_ok_suffix=""
  coverage_advisory=0
elif (( sweeps_status == SWEEPS_COVERAGE_ADVISORY_EXIT )); then
  # Benign PR-coverage advisory: all host self-healing sweeps completed and every
  # probe succeeded (see the ci-janitor 'FAILED CLOSED (PR-coverage advisory...)'
  # line above). Surface it, but keep the HOST tick healthy so a lingering
  # runless PR does not train operators to ignore the reds that mean a burning slot.
  coverage_advisory=1
  tick_ok_suffix=" (with PR-coverage advisory)"
else
  # Any other non-zero (1 = host-maintenance failure, 97 = gh() PR-mutation
  # guard, or an unexpected code) is a genuine failure: a runner slot may still
  # be burning. Preserve the exact code in the log for post-mortem, then fail loud.
  fail "host maintenance sweeps FAILED (exit ${sweeps_status}) — a runner slot may still be burning; see errors above"
fi

# ── Reclaim the leaked runner slots sweep 5 handed to this layer ─────────
# Sweep 5 (the API layer) can only OBSERVE: no GitHub endpoint frees a slot, and
# an Actions token has no authority over a runner process. This layer runs on
# the CI host itself, so it owns the process-level half — and only this half.
# Reached only after the sweeps completed (exit 0 or the benign coverage
# advisory), so a mid-tick sweep failure can never leave a half-written request
# being acted upon, and each request file is dropped once handled so a request
# is honoured at most once. Under JANITOR_DRY_RUN the diagnosis still runs and
# still reports, but neither mutation happens: no listener is restarted and no
# request is dropped.
#
# A request is NOT guaranteed to have been written by the sweep this tick just
# ran, and that is deliberate rather than staleness. Sweep 5 drops a hand-off
# only once it has PROVEN the episode ended (it observed that runner healthy
# again) or once the request passed its own age cap; a request nothing consumed
# is therefore still here, because it is the only record of a confirmed leak and
# discarding it on absence of evidence is a silent under-reclaim. Acting on it is
# correct because the two halves tell the SAME story: every entry this loop can
# see was keep-or-drop decided against fresh roster evidence by the sweep run
# above, which is the only path that reaches this point — a sweep that failed,
# was declared off, or ran dry never gets here. This layer therefore applies no
# expiry of its own; a second copy of that bound here would be a second policy,
# free to disagree with the one the sweep just applied on the same file.
#
# That keep-or-drop decision is also why this layer needs no reporting of its own
# for the two ways the lifecycle can fail. A request whose age the sweep could
# not measure, or one it EXPIRED unconsumed at the cap, raises the sweep-5
# hand-off failure state, and the sweep leaves non-zero on it — so the classifier
# above has already failed this tick LOUD and this loop is never reached on such
# a tick. Re-deriving either condition here would be that same second policy in
# another form, and it would additionally have to guess the cap it was told not
# to carry.
#
# The epoch of the observation that opened or last re-confirmed a request travels IN
# it (requested_epoch) and is quoted with the rest of its evidence below.
#
# The opt-out is honoured HERE as well as in the sweeps, and it gates the whole
# consumer loop rather than the restart alone: with the knob set this layer must
# not READ a request, not resolve the pool root, not restart any listener and not
# remove or otherwise mutate any entry under the hand-off directory. Any leftover
# request is by definition from an episode the API layer has stopped observing, so
# acting on it would restart a runner on evidence nobody gathered this tick, and
# dropping it would destroy the only record of a leak while the operator was told
# no sweep-5 state was touched. Both halves therefore tell the same story.
slot_reclaim_failed=0
slot_reclaim_detail=""
slot_pool_root_ready=0
if [[ -n "${SLOT_LEAK_DISABLED}" ]]; then
  echo "host-janitor-tick: leaked-slot reclaim NOT RUN: CI_JANITOR_SLOT_LEAK_DISABLED is set, so sweep 5 never probed the runner roster and this layer consumed nothing — the hand-off directory ${SLOT_RECLAIM_DIR} was not read, no listener was restarted, and no request was dropped or otherwise modified; a leaked runner slot on this pool is INVISIBLE to this tick and any request still sitting there is from an episode nobody is observing"
else
  for slot_request in "${SLOT_RECLAIM_DIR}"/*; do
    [[ -f "${slot_request}" ]] || continue
    if [[ "${slot_pool_root_ready}" -eq 0 ]]; then
      # Resolve the pool root lazily and exactly once: a host with no leaked slot
      # this tick must not be reddened by a pool-root misconfiguration it is not
      # currently exercising.
      if ! resolve_runner_pool_root; then
        slot_reclaim_failed=1
        slot_reclaim_detail="a leaked runner slot was reported for $(basename "${slot_request}") but the runner-pool root could NOT be resolved (see the host_ci_config diagnostics above), so no runner directory can be matched and the slot stays held"
        break
      fi
      slot_pool_root_ready=1
    fi
    if ! reclaim_leaked_slot "${slot_request}"; then
      slot_reclaim_failed=1
      slot_reclaim_detail="the leaked slot on runner $(basename "${slot_request}") could NOT be reclaimed (see the error above) — the pool advertises capacity it cannot deliver and real work will keep queueing against it"
    fi
    # A dry run reclaimed nothing, so the hand-off must SURVIVE: dropping it would
    # consume a request no layer ever acted on, and the next real tick would find
    # the leaked slot unreported until sweep 5 re-accumulated the whole window.
    if [[ -n "${DRY_RUN}" ]]; then
      continue
    fi
    if ! rm -f "${slot_request}"; then
      slot_reclaim_failed=1
      slot_reclaim_detail="could not drop the handled reclaim request ${slot_request} — leaving it would replay the same reclaim every tick"
    fi
  done
fi

# A ci-heartbeat that is dead AND unrevivable is a host-maintenance emergency
# (all §1-§11 self-healing dark) — fail the tick LOUD even when the sweeps were
# clean, so launchd records the unhealthy tick. A SUCCESSFUL re-bootstrap above
# is a remediation, not a failure, and leaves the tick healthy. Checked BEFORE
# the tick-OK line so a failed guard can never leave a contradictory health
# record ('tick OK' followed by a failing exit).
if (( heartbeat_guard_failed )); then
  fail "${heartbeat_guard_failure_detail}"
fi
# A leaked slot this host could not free is the same class of emergency as a
# burning run: the pool keeps advertising a slot no job can ever land on. Sweep
# 5 clears the runner streak after each hand-off, so an unfixable leak reddens
# the tick once per leak window rather than every 180s — loud without becoming
# the background noise that trains operators to ignore reds.
if (( slot_reclaim_failed )); then
  fail "${slot_reclaim_detail}"
fi
# Raised last, so every gate above has run: a pool this host serves but cannot repair.
if [[ -n "${pool_reclaim_failure}" ]]; then
  fail "${pool_reclaim_failure}"
fi
if (( coverage_advisory )); then
  echo "host-janitor-tick: PR COVERAGE DIAGNOSIS REQUIRED — an open PR head is genuinely runless (see the ci-janitor advisory above); host self-healing sweeps and heartbeat recovery completed successfully, so this host tick is HEALTHY" >&2
fi
echo "=== tick OK${tick_ok_suffix} $(date -u +%Y-%m-%dT%H:%M:%SZ) ==="
