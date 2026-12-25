# shellcheck shell=bash
# host-janitor-tick.sh, part 5 of 8: slot ownership verdicts, the leaked-slot reclaim, the checkout repack and the pool reclaim.
# Sourced by host-janitor-tick.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

slot_ownership_verdict() {
  # Classify the two scans into the caller contract, and echo the runner
  # directory BASENAME only for the one outcome that can be handed over. The
  # ORDER of the tests is the whole of the safety argument:
  #   3 = more than one directory on this host claims this exact registration,
  #       counting the nested ones. Which listener to restart is then unknowable,
  #       so all of them are named and none is touched. Tested FIRST: a
  #       resolvable direct child among several claimants is precisely the case
  #       that must not be resolved.
  #   2 = part of the pool could not be read, so ownership is UNDETERMINED rather
  #       than disproved. A non-match across a PARTIAL scan is not evidence of a
  #       non-match, and by the same token a lone match across one is not proof
  #       it is the ONLY one, so this outranks a single hit.
  #   0 = exactly one claimant and it is addressable.
  #   4 = the sole claimant is NESTED below the direct children, where the remedy
  #       cannot reach it. The registration IS on this host, so reporting it as a
  #       foreign runner would send the operator to another machine while the
  #       leak sat here, untouched and un-named.
  #   1 = this host registers no such runner, at any depth. A legitimate outcome
  #       for a multi-host pool, never an assumption that the hand-off is bogus.
  local wanted_name="$1" wanted_id="$2" unreadable="$3" direct="$4" nested="$5"
  local direct_count nested_count claimants
  direct_count="$(slot_count_lines "${direct}")"
  nested_count="$(slot_count_lines "${nested}")"
  if [[ $(( direct_count + nested_count )) -gt 1 ]]; then
    # Both accumulators lost their trailing newline to command substitution, so
    # the separator is supplied here: concatenating them raw would glue the last
    # basename onto the first nested path and name a directory that exists
    # nowhere. tr -s collapses the run left by an empty accumulator.
    claimants="$(printf '%s\n%s\n' "${direct}" "${nested}" | tr '\n' ' ' | tr -s ' ')"
    claimants="${claimants# }"
    echo "host-janitor-tick: $(( direct_count + nested_count )) runner directories under ${RUNNERS_ROOT} claim runner ${wanted_name} (id ${wanted_id}): ${claimants% } — the hand-off names ONE registration, so restarting whichever the scan reached first could stop a DIFFERENT runner than the one that leaked; refusing until the duplicate registration is removed" >&2
    return 3
  fi
  if [[ "${unreadable}" -eq 1 ]]; then
    return 2
  fi
  if [[ "${direct_count}" -eq 1 ]]; then
    printf '%s\n' "${direct}"
    return 0
  fi
  if [[ "${nested_count}" -eq 1 ]]; then
    echo "host-janitor-tick: runner ${wanted_name} (id ${wanted_id}) IS registered on this host, but at $(printf '%s' "${nested}" | tr -d '\n') — nested below the direct children of ${RUNNERS_ROOT}, which is the only level runner-maintain can address, so the drain-gated restart cannot reach it and this host cannot free the slot until the runner is installed as a direct child" >&2
    return 4
  fi
  return 1
}

slot_runner_dir_for_identity() {
  # Map ONE GitHub runner registration — name AND id together — to the runner
  # directory that owns it, by reading each candidate identity from its own
  # .runner config (written with a UTF-8 BOM, hence utf-8-sig). Echoes the
  # directory BASENAME, which is what runner-maintain.sh takes; the return codes
  # are documented on slot_ownership_verdict.
  #
  # BOTH scans always run: the direct-child one is the whole of what can be
  # handed over, the nested one is the rest of what this host OWNS, and the two
  # must not be conflated in either direction — a nested registration that
  # produced no direct-child match was once reported as another host problem,
  # and a nested duplicate of a direct child would otherwise be invisible while
  # its sibling was restarted.
  local wanted_name="$1" wanted_id="$2" direct nested unreadable=0 scan_rc=0
  direct="$(slot_direct_child_matches "${wanted_name}" "${wanted_id}")" || scan_rc=$?
  if [[ "${scan_rc}" -ne 0 ]]; then
    unreadable=1
  fi
  scan_rc=0
  nested="$(slot_nested_matches "${wanted_name}" "${wanted_id}")" || scan_rc=$?
  if [[ "${scan_rc}" -ne 0 ]]; then
    unreadable=1
  fi
  slot_ownership_verdict "${wanted_name}" "${wanted_id}" "${unreadable}" "${direct}" "${nested}"
}

slot_request_runner_id() {
  # Echo the runner id the hand-off names. The request is the ONLY statement of
  # WHICH registration leaked: the runner NAME it is filed under is reusable, so
  # a restart chosen from the name alone can stop a registration that never
  # leaked. A missing or malformed id line is therefore a refusal, never a
  # fallback to name-only matching.
  local request_file="$1" line value id_re='^[0-9]{1,19}$'
  while IFS= read -r line; do
    case "${line}" in
      runner_id=*)
        value="${line#runner_id=}"
        if [[ ! "${value}" =~ ${id_re} ]]; then
          echo "host-janitor-tick: reclaim request ${request_file} carries runner_id $(printf '%s' "${value}" | tr -d '[:cntrl:]' | cut -c1-40), which is not a positive decimal runner id" >&2
          return 1
        fi
        printf '%s\n' "${value}"
        return 0
        ;;
    esac
  done < "${request_file}"
  echo "host-janitor-tick: reclaim request ${request_file} carries no runner_id line — the hand-off does not say WHICH registration leaked, so no runner directory can be matched to it" >&2
  return 1
}

slot_reclaim_request_evidence() {
  # Echo the whole hand-off as ONE line, to be quoted in every message about it,
  # after refusing a request whose FILENAME is not a safe single path component:
  # that name IS the runner name, it is passed to runner-maintain and used to key
  # every diagnostic, so a separator or control character in it must stop the
  # reclaim rather than be quietly carried along.
  local request_file="$1" runner_name
  runner_name="$(basename "${request_file}")"
  case "${runner_name}" in
    "" | .* | -* | */* | *[[:cntrl:]]*)
      echo "host-janitor-tick: refusing reclaim request ${request_file}: its runner name is not a safe single path component" >&2
      return 1
      ;;
  esac
  if ! tr '\n' ' ' < "${request_file}"; then
    echo "host-janitor-tick: cannot read the reclaim request ${request_file} — refusing to restart a listener on the strength of a hand-off whose own evidence this tick could not read" >&2
    return 1
  fi
}

slot_report_lookup_refusal() {
  # Turn one slot_runner_dir_for_identity result into the caller vocabulary.
  # Returns 0 ONLY for rc 0, the single outcome that resolved a unique
  # addressable owner; every other code names why the slot STAYS HELD and
  # returns 1, so no branch here can be read as a licence to restart a listener.
  local lookup_rc="$1" runner_name="$2" runner_id="$3" evidence="$4"
  case "${lookup_rc}" in
    0)
      return 0
      ;;
    3)
      echo "host-janitor-tick: leaked slot reported on runner ${runner_name} (id ${runner_id}) (${evidence}) but SEVERAL runner directories under ${RUNNERS_ROOT} claim that exact registration (named above), so which listener to restart is AMBIGUOUS — refusing to guess; the slot stays held" >&2
      ;;
    2)
      echo "host-janitor-tick: leaked slot reported on runner ${runner_name} (id ${runner_id}) (${evidence}) but at least one runner directory under ${RUNNERS_ROOT} has an UNREADABLE .runner config (named above), so whether this host owns that runner is UNDETERMINED — refusing to conclude either way; the slot stays held" >&2
      ;;
    4)
      echo "host-janitor-tick: leaked slot reported on runner ${runner_name} (id ${runner_id}) (${evidence}) and this host DOES register it, but nested below the direct children of ${RUNNERS_ROOT} (named above) where the drain-gated restart cannot address it — the slot stays held until that runner is installed as a direct child; reporting a foreign runner here would hide a leak this host actually owns" >&2
      ;;
    *)
      echo "host-janitor-tick: leaked slot reported on runner ${runner_name} (id ${runner_id}) (${evidence}) but NO runner directory under ${RUNNERS_ROOT} registers that exact name and id (at any depth) — this host does not own that runner, so it cannot restart it; the slot stays held for whichever host does" >&2
      ;;
  esac
  return 1
}

reclaim_leaked_slot() {
  # Act on ONE sweep-5 reclaim request. The remedy is delegated to the canonical
  # runner-maintain.sh, which DRAINS FIRST: with --timeout 0 it refuses outright
  # rather than wait on or signal a live Runner.Worker, so a runner that is
  # genuinely executing a job is untouchable here no matter what the API flags
  # said. A refusal therefore reads as "the slot is still held", never as a
  # licence to escalate.
  local request_file="$1" runner_name runner_id runner_dir detail evidence lookup_rc=0
  runner_name="$(basename "${request_file}")"
  if ! evidence="$(slot_reclaim_request_evidence "${request_file}")"; then
    return 1
  fi
  # The hand-off identifies a REGISTRATION, not a name. Resolving the id before
  # any directory is considered is what keeps a reused name from selecting the
  # wrong listener; without it the scan order decides.
  if ! runner_id="$(slot_request_runner_id "${request_file}")"; then
    echo "host-janitor-tick: refusing the reclaim request for runner ${runner_name} (${evidence}) — its runner id is unusable (named above), and a listener chosen on the NAME alone can stop a registration that never leaked" >&2
    return 1
  fi
  runner_dir="$(slot_runner_dir_for_identity "${runner_name}" "${runner_id}")" || lookup_rc=$?
  if ! slot_report_lookup_refusal "${lookup_rc}" "${runner_name}" "${runner_id}" "${evidence}"; then
    return 1
  fi
  # Last stop before the only mutation this function performs. Everything above
  # is read-only diagnosis and runs for real in a dry run, exactly as the sweeps'
  # probes do; the listener restart itself does not.
  if [[ -n "${DRY_RUN}" ]]; then
    echo "DRY RUN: would reclaim the leaked slot on runner ${runner_name} by restarting the listener of ${runner_dir} through the drain-gated ${RUNNER_MAINTAIN} kickstart, then drop the request ${request_file} (${evidence})"
    return 0
  fi
  # Neither end of the probe lifeline goes into the restart, exactly as with the
  # sweeps: runner-maintain drains and verifies for up to 20s and is the other
  # program this tick starts that could hand the write end to something long-
  # lived, which would then hold back EOF from every wrapper (open_tick_lifeline).
  if detail="$(PATH="${SWEEPS_PATH}" "${RUNNER_MAINTAIN}" "${runner_dir}" kickstart --timeout 0 --verify-timeout 20 2>&1 8<&- 9>&-)"; then
    echo "host-janitor-tick: RECLAIMED the leaked slot on runner ${runner_name} (${runner_dir}) — restarted its listener after the janitor proved GitHub held no job assigned to it (${evidence})"
    return 0
  fi
  echo "host-janitor-tick: could NOT reclaim the leaked slot on runner ${runner_name} (${runner_dir}): $(printf '%s' "${detail}" | tr '\n' ' ') — runner-maintain drains first and refuses while a Runner.Worker is alive, so live work was never touched; the slot is STILL held (${evidence})" >&2
  return 1
}

wait_for_pids_to_exit() { # <pids>; echoes the ones still alive after the grace
  # Polls with the ``kill`` BUILTIN over a FIXED list. Re-running ``pgrep -P $$``
  # in a loop was wrong in a way only the timing showed: the loop's own ``sleep``
  # is itself a child of this shell, so the scan always found one and the grace
  # was burned in full on every exit.
  local pids="$1" pid still deadline
  deadline=$(( SECONDS + TICK_CHILD_EXIT_GRACE_SECONDS ))
  while (( SECONDS < deadline )); do
    still=""
    for pid in ${pids}; do
      kill -0 "${pid}" 2>/dev/null && still="${still} ${pid}"
    done
    [[ -n "${still// /}" ]] || { printf '%s' ""; return 0; }
    sleep 0.2
  done
  printf '%s' "${still}"
}

repack_due() {
  # An unreadable stamp is said and counts as due: one extra pass costs seconds,
  # and a stamp nobody can read must not end the repacks for good.
  local last
  [[ -f "${REPACK_STAMP}" ]] || return 0
  last="$(tr -d '[:space:]' < "${REPACK_STAMP}")" || last=""
  if [[ ! "${last}" =~ ^[1-9][0-9]{0,11}$ ]]; then
    echo "host-janitor-tick: WARNING — checkout repack stamp ${REPACK_STAMP} holds no time (observed: '${last}'), so a pass is due" >&2
    return 0
  fi
  (( $(date +%s) - last >= REPACK_EVERY_SECONDS ))
}

run_checkout_repack() {
  # Non-fatal, like the stack reaper: a bloated checkout is waste, not a burning
  # slot, and the next pass retries it. Under the same wrapper as the sweeps, with
  # neither end of the probe lifeline. A pass the bound killed writes no stamp, so
  # the next tick goes on from the checkouts it did not reach.
  local marker detail status=0
  local -a repack_args=()
  repack_due || return 0
  if [[ ! -f "${CHECKOUT_REPACK}" ]]; then
    echo "host-janitor-tick: WARNING — checkout repack missing at ${CHECKOUT_REPACK} (${_ov_checkout_repack}); runner checkouts' .git will NOT be repacked on this host" >&2
    return 0
  fi
  [[ -n "${DRY_RUN}" ]] || repack_args+=(--apply)
  [[ -z "${REPACK_CEILING_PACKS}" ]] || repack_args+=(--ceiling-packs "${REPACK_CEILING_PACKS}")
  [[ -z "${REPACK_CEILING_GB}" ]] || repack_args+=(--ceiling-gb "${REPACK_CEILING_GB}")
  marker="$(mktemp)" || fail "mktemp failed for the checkout repack timeout marker"
  PATH="${SWEEPS_PATH}" with_timeout "${REPACK_MAX_SECONDS}" "${marker}" \
    bash "${CHECKOUT_REPACK}" ${repack_args[@]+"${repack_args[@]}"} 8<&- 9>&- || status=$?
  if probe_ended_by_bound "${status}" "${marker}"; then
    detail="$(bound_outcome_detail "${status}" "${marker}")"
    rm -f "${marker}"
    echo "host-janitor-tick: WARNING — checkout repack did not finish within ${_ov_repack_max_seconds}=${REPACK_MAX_SECONDS}s (${detail}); its whole process group was killed and the next tick goes on" >&2
    return 0
  fi
  rm -f "${marker}"
  (( status == 0 )) || echo "host-janitor-tick: WARNING — checkout repack exited ${status}; see its lines above, it runs again in ${REPACK_EVERY_SECONDS}s" >&2
  [[ -z "${DRY_RUN}" ]] || return 0
  date +%s > "${REPACK_STAMP}" || echo "host-janitor-tick: WARNING — could not write ${REPACK_STAMP}, so the next tick repacks again" >&2
}

pool_reclaim_failure=""
pool_is_reclaimable() {
  # Status 1: nothing to run. Only broken WIRING sets pool_reclaim_failure, kept for the end of the tick: it leaves this
  # repair dark until somebody fixes the path.
  if [[ ! -f "${POOL_CONFIG}" ]]; then
    if [[ -z "${HSTACK_COMPUTE_CONFIG:-}" ]]; then
      echo "host-janitor-tick: no compute pool on this host (no ${POOL_CONFIG}), so no admission to reclaim"
      return 1
    fi
    pool_reclaim_failure="HSTACK_COMPUTE_CONFIG names ${POOL_CONFIG}, which does not exist, so the pool's abandoned admissions are NOT reclaimed on this host"
  elif [[ ! -x "${HOST_COMPUTE_BIN}" ]]; then
    pool_reclaim_failure="host-compute is missing or not executable at ${HOST_COMPUTE_BIN} (HSTACK_COMPUTE_BIN) although ${POOL_CONFIG} exists, so the pool's abandoned admissions are NOT reclaimed on this host"
  fi
  if [[ -n "${pool_reclaim_failure}" ]]; then
    echo "host-janitor-tick: ERROR — ${pool_reclaim_failure}" >&2
    return 1
  fi
}

run_pool_reclaim() {
  # host-compute owns every rule: it asks the completion hook only for an admission whose custody is provably gone, and
  # names each reading that is missing. Its JSON report is dropped because each orphan also gets a line on stderr.
  # A retained admission, a busy pool or an older runtime is said and tried again at the next tick.
  local marker detail status=0
  local -a pool_args=(reclaim-orphans --config "${POOL_CONFIG}")
  pool_is_reclaimable || return 0
  [[ -n "${DRY_RUN}" ]] || pool_args+=(--apply --max-seconds "$(( POOL_MAX_SECONDS - POOL_SELF_STOP_MARGIN_SECONDS ))")
  marker="$(mktemp)" || fail "mktemp failed for the pool reclaim timeout marker"
  with_timeout "${POOL_MAX_SECONDS}" "${marker}" "${HOST_COMPUTE_BIN}" "${pool_args[@]}" >/dev/null 8<&- 9>&- || status=$?
  if probe_ended_by_bound "${status}" "${marker}"; then
    detail="$(bound_outcome_detail "${status}" "${marker}")"
    echo "host-janitor-tick: WARNING — the pool reclaim did not finish within ${_ov_pool_max_seconds}=${POOL_MAX_SECONDS}s (${detail}); what it sealed stays sealed and the next tick goes on" >&2
  elif (( status == 2 )); then
    echo "host-janitor-tick: WARNING — ${HOST_COMPUTE_BIN} refused 'reclaim-orphans' (exit 2, usage above): the installed runtime predates it. Install a current one with 'hstack compute-pool install-runtime'; until then only a queued job frees an abandoned admission" >&2
  elif (( status != 0 && status != 3 )); then
    echo "host-janitor-tick: WARNING — the pool reclaim exited ${status} and judged nothing (its cause is above); the next tick retries it" >&2
  fi
  rm -f "${marker}"
}
