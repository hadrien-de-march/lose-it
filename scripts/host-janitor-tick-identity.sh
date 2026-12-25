# shellcheck shell=bash
# host-janitor-tick.sh, part 2 of 8: the tick lifeline, run_bounded and the PID+start-time identity probe.
# Sourced by host-janitor-tick.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

start_lifeline_holder() {
  # The holder inherits descriptor 9 and simply keeps it: perl closes nothing
  # above stderr, and the descriptor goes when the process goes. The read end
  # is dropped for it, since it has no use for one. It creates the readiness
  # file first, because the pid bash reports is set at the fork and says
  # nothing about whether perl ran; then it polls its PARENT -- getppid()
  # changing is this shell dying, by any means, an observation that needs no
  # pid identity -- and the cut request.
  LIFELINE_CONTROL_DIR="$(mktemp -d)" || { echo "host-janitor-tick FAILED: mktemp -d failed while creating the lifeline holder control directory" >&2; return 1; }
  "${PERL_BIN}" -e '
    my ($parent, $dir) = @ARGV;
    open(my $fh, ">", "$dir/ready") or die "lifeline holder: cannot create $dir/ready: $!\n";
    close($fh) or die "lifeline holder: cannot close $dir/ready: $!\n";
    while (getppid() == $parent && !-e "$dir/cut") { select undef, undef, undef, 0.1; }
    unlink "$dir/ready", "$dir/cut";
    rmdir $dir;
    exit 0;
  ' "$$" "${LIFELINE_CONTROL_DIR}" 8<&- </dev/null >/dev/null &
  LIFELINE_HOLDER_PID=$!
  local deadline=$((SECONDS + TICK_LIFELINE_HOLDER_MAX_SECONDS))
  while [[ ! -e "${LIFELINE_CONTROL_DIR}/ready" ]]; do
    if ! kill -0 "${LIFELINE_HOLDER_PID}" 2>/dev/null || (( SECONDS >= deadline )); then
      echo "host-janitor-tick FAILED: the lifeline holder (pid ${LIFELINE_HOLDER_PID}) never reported ready in ${LIFELINE_CONTROL_DIR} within ${TICK_LIFELINE_HOLDER_MAX_SECONDS}s" >&2
      return 1
    fi
    sleep 0.1
  done
}
open_tick_lifeline

cut_tick_lifeline() {
  # THE CUT, on purpose: every bounded probe still running ends, and no bounded
  # probe can be started afterwards (its wrapper would read EOF at once and end
  # it). It asks the holder to go by creating the cut request, rather than by
  # signalling it: bash reaps a finished background job on its own, so even the
  # holder pid is a name once it has exited. Then it waits for the holder, which
  # is what makes the cut COMPLETE when this returns. Idempotent: a second call
  # finds no holder. rc=1, loudly, when the request could not be made or the
  # holder did not go; the caller then reports and still releases the lock.
  [[ -n "${LIFELINE_HOLDER_PID:-}" ]] || return 0
  local holder="${LIFELINE_HOLDER_PID}" deadline=$((SECONDS + TICK_LIFELINE_HOLDER_MAX_SECONDS))
  LIFELINE_HOLDER_PID=""
  if ! : > "${LIFELINE_CONTROL_DIR}/cut"; then
    echo "host-janitor-tick FAILED: could not write the lifeline cut request ${LIFELINE_CONTROL_DIR}/cut; bounded probes end only when this tick exits" >&2
    return 1
  fi
  while kill -0 "${holder}" 2>/dev/null; do
    if (( SECONDS >= deadline )); then
      echo "host-janitor-tick FAILED: the lifeline holder (pid ${holder}) was still alive ${TICK_LIFELINE_HOLDER_MAX_SECONDS}s after the cut request; it was NOT signalled" >&2
      return 1
    fi
    sleep 0.1
  done
  wait "${holder}" 2>/dev/null || true
}

drop_lifeline_write_end() {
  # Belt and braces. Since hstack#1701 this shell does not hold the write end --
  # the holder does -- so this closes a descriptor that is already closed, which
  # is a no-op and not an error. It stays where a command substitution runs a
  # bounded probe because a harness, or a future caller, may hand a shell the
  # write end directly, and "this process must not pin the lifeline" costs
  # nothing to state. It is NOT the cut: that is cut_tick_lifeline.
  exec 9>&-
}

# The process-table reader the reaper uses is pinned the same way. Resolving
# ``pgrep`` through PATH ran AFTER this tick prepended the directory that holds
# the overrideable GH_BIN, so a ``pgrep`` placed there could answer with an
# unrelated PID -- and terminate_tick_children would have trusted it and sent
# TERM/KILL to a process that was never this tick's child (agent-review HIGH on
# #1688). An explicit knob, validated before use; PATH cannot shadow it.
_ov_pgrep="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_PGREP_BIN"
PGREP_BIN="${!_ov_pgrep:-/usr/bin/pgrep}"
[[ -x "${PGREP_BIN}" ]] || fail \
  "${_ov_pgrep}=${PGREP_BIN} is not an executable pgrep; this tick's children could not be enumerated for reaping"

[[ "${PREFLIGHT_MAX_SECONDS}" =~ ^(0|[1-9][0-9]{0,5})$ ]] || fail \
  "${_ov_preflight_max_seconds}='${PREFLIGHT_MAX_SECONDS}' is not a non-negative decimal integer of at most 6 digits without leading zeros — perl would fail to arm the alarm, leaving pre-sweeps probes unbounded"
(( PREFLIGHT_MAX_SECONDS > 0 )) || fail \
  "${_ov_preflight_max_seconds}='${PREFLIGHT_MAX_SECONDS}' must be greater than 0 — alarm 0 cancels the alarm, leaving pre-sweeps probes unbounded"
# The same shape rules as the preflight bound, for the same reasons: perl's
# alarm needs a plain decimal (a leading zero would read as OCTAL in `(( ))`
# while perl reads it as DECIMAL), and alarm 0 cancels the alarm.
[[ "${SWEEPS_MAX_SECONDS}" =~ ^(0|[1-9][0-9]{0,5})$ ]] || fail \
  "${_ov_sweeps_max_seconds}='${SWEEPS_MAX_SECONDS}' is not a non-negative decimal integer of at most 6 digits without leading zeros — perl would fail to arm the alarm, leaving a hung sweep holding this tick's lock without bound"
(( SWEEPS_MAX_SECONDS > 0 )) || fail \
  "${_ov_sweeps_max_seconds}='${SWEEPS_MAX_SECONDS}' must be greater than 0 — alarm 0 cancels the alarm, leaving a hung sweep holding this tick's lock without bound"
# The reaper bound, by the same rules, plus room for its own self-stop budget:
# at or below the margin it would be handed --max-seconds <= 0 and reap nothing
# on every tick while the bound still read as armed.
[[ "${REAPER_MAX_SECONDS}" =~ ^(0|[1-9][0-9]{0,5})$ ]] || fail \
  "${_ov_reaper_max_seconds}='${REAPER_MAX_SECONDS}' is not a non-negative decimal integer of at most 6 digits without leading zeros — perl would fail to arm the alarm, leaving a hanging docker reaper holding this tick's lock without bound"
(( REAPER_MAX_SECONDS > 0 )) || fail \
  "${_ov_reaper_max_seconds}='${REAPER_MAX_SECONDS}' must be greater than 0 — alarm 0 CANCELS the alarm, leaving a hanging docker reaper holding this tick's lock without bound"
(( REAPER_MAX_SECONDS > REAPER_SELF_STOP_MARGIN_SECONDS )) || fail \
  "${_ov_reaper_max_seconds}='${REAPER_MAX_SECONDS}' must be greater than REAPER_SELF_STOP_MARGIN_SECONDS=${REAPER_SELF_STOP_MARGIN_SECONDS} — the reaper is told to stop itself that long before the bound, so a smaller bound leaves it no budget to reap anything"
# The repack's bound and pace, by the same shape rules.
[[ "${REPACK_MAX_SECONDS}" =~ ^[1-9][0-9]{0,5}$ ]] || fail \
  "${_ov_repack_max_seconds}='${REPACK_MAX_SECONDS}' is not a positive decimal integer of at most 6 digits without leading zeros — the checkout repack would run unbounded"
[[ "${REPACK_EVERY_SECONDS}" =~ ^[1-9][0-9]{0,5}$ ]] || fail \
  "${_ov_repack_every_seconds}='${REPACK_EVERY_SECONDS}' is not a positive decimal integer of at most 6 digits without leading zeros — the checkout repack would run on every tick"
[[ "${POOL_MAX_SECONDS}" =~ ^[1-9][0-9]{0,5}$ ]] || fail \
  "${_ov_pool_max_seconds}='${POOL_MAX_SECONDS}' is not a positive decimal integer of at most 6 digits without leading zeros — the pool reclaim would run unbounded"
(( POOL_MAX_SECONDS > POOL_SELF_STOP_MARGIN_SECONDS )) || fail \
  "${_ov_pool_max_seconds}='${POOL_MAX_SECONDS}' must be greater than POOL_SELF_STOP_MARGIN_SECONDS=${POOL_SELF_STOP_MARGIN_SECONDS} — the pool reclaim is told to stop itself that long before the bound"
# Each bounded call can take the bound PLUS the wrapper's reap cap (a killed
# child stuck in kernel I/O is given up after TICK_REAP_CAP_SECONDS), so the
# budget counts both.
(( (PREFLIGHT_MAX_SECONDS + TICK_REAP_CAP_SECONDS) * PREFLIGHT_MAX_CALLS < LOCK_STALE_SECONDS )) || fail \
  "${_ov_preflight_max_seconds}=${PREFLIGHT_MAX_SECONDS} is too large: (${PREFLIGHT_MAX_SECONDS}+${TICK_REAP_CAP_SECONDS})x${PREFLIGHT_MAX_CALLS}=$(( (PREFLIGHT_MAX_SECONDS + TICK_REAP_CAP_SECONDS) * PREFLIGHT_MAX_CALLS ))s is not under LOCK_STALE_SECONDS=${LOCK_STALE_SECONDS}; a second tick could steal this tick's LIVE lock. Use at most $(( (LOCK_STALE_SECONDS - 1) / PREFLIGHT_MAX_CALLS - TICK_REAP_CAP_SECONDS ))s"

_bounded_rc=0
_bounded_err=""
_bounded_timed_out=0
_bounded_bound_detail=""
run_bounded() { # run_bounded <seconds> <cmd...>; preserves rc, timeout state, and output
  local seconds="$1" err_file timeout_marker
  shift
  err_file="$(mktemp)" || fail "mktemp failed while bounding: $*"
  timeout_marker="$(mktemp)" || fail "mktemp failed while bounding: $*"
  _bounded_rc=0
  _bounded_timed_out=0
  _bounded_bound_detail=""
  with_timeout "${seconds}" "${timeout_marker}" "$@" >"${err_file}" 2>&1 || _bounded_rc=$?
  # Status first, marker second: see probe_ended_by_bound.
  if probe_ended_by_bound "${_bounded_rc}" "${timeout_marker}"; then
    _bounded_timed_out=1
    _bounded_bound_detail="$(bound_outcome_detail "${_bounded_rc}" "${timeout_marker}")"
  fi
  if ! _bounded_err="$(tr '\n' ' ' < "${err_file}")"; then
    rm -f "${err_file}" "${timeout_marker}"
    fail "could not capture bounded command diagnostics: $*"
  fi
  rm -f "${err_file}" "${timeout_marker}"
  return "${_bounded_rc}"
}

# "No such process" is a POSITIVE statement, minted by this probe program where
# ps's own exit status and output are both visible -- never an inference the
# caller draws from a silent status 1 of the whole bounded chain. A perl
# override pointing at /usr/bin/false passes the executable check and produces
# exactly that silent 1, and an inferred "absent" then stole a LIVE lock and
# ran two janitor sweeps at once (agent-review HIGH on #1688). The caller
# classifies on stdout alone: an identity line, the sentinel, or (anything
# else) "could not determine", which fails closed and keeps the lock.
# Apostrophe-free on purpose: process_start_identity is called inside $( ).
IDENTITY_ABSENT_SENTINEL="NO-SUCH-PROCESS"
IFS= read -r -d '' IDENTITY_PROBE_PROGRAM <<'PROBE' || true
out="$(LC_ALL=C /bin/ps -p "$1" -o lstart= | /usr/bin/awk "{\$1=\$1; print}")"
rc=$?
if [ "$rc" -eq 0 ] && [ -n "$out" ]; then
  printf "%s\n" "$out"
  exit 0
fi
if [ "$rc" -eq 1 ] && [ -z "$out" ]; then
  printf "%s\n" "NO-SUCH-PROCESS"
  exit 0
fi
printf "ps exited %s for pid %s with stdout [%s]\n" "$rc" "$1" "$out" >&2
[ "$rc" -ne 0 ] || rc=3
exit "$rc"
PROBE
[[ -n "${IDENTITY_PROBE_PROGRAM}" ]] || fail \
  "the identity probe program is empty — no lock holder could be identified"

identity_probe_verdict() { # <pid> <probe stdout> <err_file>; echoes the identity, or returns ABSENT / 1
  # Only the sentinel, with nothing on stderr, is "dead". The sentinel beside a
  # complaint is a probe that did not answer cleanly, and an empty stdout with
  # status 0 is one that answered nothing: both fail closed.
  local pid="$1" probe_out="$2" err_file="$3"
  if [[ "${probe_out}" == "${IDENTITY_ABSENT_SENTINEL}" ]]; then
    if [[ -s "${err_file}" ]]; then
      echo "ps said no such process for pid ${pid} but also complained; refusing to read that as dead" >>"${err_file}"
      return 1
    fi
    echo "ps reported no such process for pid ${pid}" >>"${err_file}"
    return "${IDENTITY_ABSENT_STATUS}"
  fi
  if [[ -z "${probe_out}" ]]; then
    echo "ps exited 0 without an identity for pid ${pid}" >>"${err_file}"
    return 1
  fi
  printf '%s\n' "${probe_out}"
}

process_start_identity() {
  # PID alone is not ownership: the kernel can recycle it after a crashed tick.
  # ``lstart`` is available on both BSD/macOS and GNU ps and stays stable for
  # the lifetime of one process, giving the lock a PID + start-time identity.
  # Pin both tools and the locale so the serialized identity cannot change when
  # launchd, an interactive shell, or a test runner supplies a different PATH
  # or locale for the writer and the later stale-lock probe.
  #
  # This is the ONLY place these bytes are produced. The writer used to run its
  # own copy of the same ps/awk pipeline through run_bounded, whose capture
  # folds newlines into spaces -- so the stamped identity carried a TRAILING
  # SPACE that the reader (a command substitution, which strips the newline)
  # never reproduces. Every comparison of a live 900s-old lock against its own
  # stamp then read as PID reuse, and the tick stole a LIVE lock, running two
  # janitor sweeps at once (agent-review HIGH on #1688). One producer, one
  # normalization, no second spelling to drift.
  #
  # Bounded for the same reason every other pre-sweeps probe is: a ps that
  # never returns -- an unresponsive process table, a permission-denied holder
  # -- wedges launchd's one-instance slot indefinitely. That includes the
  # stale-lock call sites, which ran ps unbounded before (agent-review HIGH on
  # #1688). They run BEFORE this tick holds the lock, so they do not enter the
  # PREFLIGHT_MAX_CALLS lock-lifetime budget; that bound is about the launchd
  # slot, not the mutex.
  # ONE exit, and it cannot report failure silently. The stale-lock caller reads
  # an empty ${err_file} beside a failed probe as "ps found no process", i.e. as
  # PROOF THE RECORDED HOLDER IS DEAD, and steals the lock -- so a probe that
  # fails without saying why is not a failed probe, it is a false death
  # certificate for a live tick, and the tick then sweeps concurrently with the
  # holder (agent-review HIGH on #1688, twice).
  #
  # Naming the known causes one by one did not close it: the bounded pipeline
  # can also end on a SIGNAL (SIGTERM -> 143) with nothing on stderr at all, and
  # no list of known causes covers the next one. So the guarantee is structural
  # instead -- every path falls through to the same tail, which refuses to
  # return non-zero with an empty diagnostic. There is exactly ONE return here,
  # and the test enforces that there stays exactly one.
  # rc is MINTED here, from a closed set -- 0 (identity on stdout),
  # IDENTITY_ABSENT_STATUS (only identity_probe_verdict mints it), or 1 (could
  # not determine). The wrapper's raw status lives in raw_rc, is logged, and
  # never becomes this function's return: a perl override that exits 97 would
  # otherwise have reached the stale-lock callers AS the absent status and
  # stolen a live lock (agent-review HIGH on #1688).
  local pid="$1" err_file="$2" out_file="" marker="" rc=0 raw_rc=0 probe_out=""
  out_file="$(mktemp)" || { echo "could not create the output temp file for the identity probe of pid ${pid}" >>"${err_file}"; rc=1; }
  if [[ "${rc}" -eq 0 ]]; then
    marker="$(mktemp)" || { echo "could not create the timeout marker for the identity probe of pid ${pid}" >>"${err_file}"; rc=1; }
  fi
  _identity_probe_run
  if [[ "${rc}" -ne 0 && ! -s "${err_file}" ]]; then
    echo "identity probe for pid ${pid} failed (wrapper status ${raw_rc}) and produced no diagnostic" >>"${err_file}"
  fi
  [[ -z "${out_file}" ]] || rm -f "${out_file}"
  [[ -z "${marker}" ]] || rm -f "${marker}"
  return "${rc}"
}

# Run the bounded ps/awk identity probe for pid and fold its outcome into rc and the diagnostic file
# Split out of process_start_identity for the size cap (#1489) and called in place, so it runs in
# process_start_identity's scope.
_identity_probe_run() {
  if [[ "${rc}" -eq 0 ]]; then
    with_timeout "${PREFLIGHT_MAX_SECONDS}" "${marker}" /bin/bash -o pipefail -c \
      "${IDENTITY_PROBE_PROGRAM}" _ "${pid}" >"${out_file}" 2>"${err_file}" || raw_rc=$?
    # Status first, marker second: see probe_ended_by_bound.
    if probe_ended_by_bound "${raw_rc}" "${marker}"; then
      echo "ps/awk did not answer within the ${PREFLIGHT_MAX_SECONDS}s bound: $(bound_outcome_detail "${raw_rc}" "${marker}")" >>"${err_file}"
    fi
    if [[ "${raw_rc}" -ne 0 ]]; then
      echo "identity probe wrapper for pid ${pid} exited ${raw_rc}; not an answer" >>"${err_file}"
      rc=1
    fi
    # A failed read is NOT a successful probe: partial identity bytes decide
    # lock ownership (agent-review MEDIUM on #1688).
    # "No such process" is never inferred here from a silent status: the probe
    # program states it on stdout (IDENTITY_PROBE_PROGRAM), and the verdict is
    # drawn from that stdout alone. A silent status 1 of the whole chain -- a
    # perl override that is /usr/bin/false, a probe killed before it could speak
    # -- is "could not determine" and fails closed (agent-review HIGH on #1688).
    if [[ "${rc}" -eq 0 ]] && ! probe_out="$(cat "${out_file}")"; then
      echo "could not read the identity probe output for pid ${pid} from ${out_file}" >>"${err_file}"
      rc=1
    fi
    if [[ "${rc}" -eq 0 ]]; then
      identity_probe_verdict "${pid}" "${probe_out}" "${err_file}" || rc=$?
    fi
  fi
}


read_dir_epoch() {
  # Echo a directory's mtime as a Unix epoch, trying BSD stat then GNU stat so
  # the same reader works on macOS and Linux test hosts. A directory inode's
  # mtime is preserved across rename(2) (rename does not touch the moved entry's
  # own contents), so it is a stable identity anchor for a lock dir moved out of
  # ${LOCK_DIR} during an atomic steal. Returns non-zero if neither stat reads.
  local target="$1" epoch bsd_err gnu_err bsd_detail gnu_detail
  bsd_err="$(mktemp)"
  gnu_err="$(mktemp)"
  if ! epoch="$(stat -f %m "${target}" 2>"${bsd_err}")"; then
    # Keep the BSD cause in its OWN sink; a shared sink truncated here would
    # lose it if GNU stat also fails, leaving the caller with only a generic
    # re-stat failure. Mirror utc_epoch_of's dual-error reporting instead.
    if ! epoch="$(stat -c %Y "${target}" 2>"${gnu_err}")"; then
      bsd_detail="$(tr '\n' ' ' < "${bsd_err}")"
      gnu_detail="$(tr '\n' ' ' < "${gnu_err}")"
      rm -f "${bsd_err}" "${gnu_err}"
      echo "host-janitor-tick: cannot re-stat ${target} (BSD stat -f %m: ${bsd_detail:-no stderr}; GNU stat -c %Y: ${gnu_detail:-no stderr})" >&2
      return 1
    fi
  fi
  rm -f "${bsd_err}" "${gnu_err}"
  printf '%s\n' "${epoch}"
}

validate_lock_target() {
  # A lock override is test/operator input, not authority to delete an
  # arbitrary path. It must be one immediate ``*.lock`` child of TMPDIR, and
  # it may never be a symlink. This makes stale-lock cleanup structurally
  # incapable of targeting a home directory or repository.
  local lock_root lock_parent lock_name
  lock_root="$(cd "${TMPDIR:-/tmp}" && pwd -P)" \
    || { echo "host-janitor-tick: cannot resolve temp root ${TMPDIR:-/tmp} (cd/pwd diagnostic above)" >&2; return 1; }
  lock_parent="$(cd "$(dirname "${LOCK_DIR}")" && pwd -P)" \
    || { echo "host-janitor-tick: cannot resolve lock parent for ${LOCK_DIR} (cd/pwd diagnostic above)" >&2; return 1; }
  lock_name="$(basename "${LOCK_DIR}")"
  if [[ "${lock_parent}" != "${lock_root}" || ! "${lock_name}" =~ ^[A-Za-z0-9_.-]+\.lock$ ]]; then
    echo "host-janitor-tick: unsafe lock target ${LOCK_DIR} — expected one immediate *.lock child of temp root ${lock_root}" >&2
    return 1
  fi
  if [[ -L "${LOCK_DIR}" ]]; then
    echo "host-janitor-tick: unsafe lock target ${LOCK_DIR} is a symlink" >&2
    return 1
  fi
}
