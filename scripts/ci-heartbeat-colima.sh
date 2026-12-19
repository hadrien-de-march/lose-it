# shellcheck shell=bash
# ci-heartbeat.sh, part 4 of 10: section 8: colima and lima wedge detection.
# Sourced by ci-heartbeat.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

# Re-enumerate the CURRENT wedged-cleanup kill targets — the 'colima start'
# wrappers AND the '/limactl ' pids — and return the proven-stale set to kill BY
# PID (round-10 finding 5). The old wedged branch reused an EARLIER lima_pids/age
# snapshot and then `pkill -f 'colima start'` matched by ARGV, so a fresh boot
# launched since the snapshot was murdered. rc 0: stdout = the space-separated
# proven-stale pid set (possibly empty); rc 1: stdout = a human reason (fatal
# enumeration, unprovable age, or a target younger than the boot grace) — the
# caller MUST refuse the kill. Bash-3.2 safe.
_wedge_stale_targets() { # -> rc0: proven-stale pids ; rc1: reason
  local _targets="" _why
  # Anchor on an ACTUAL colima EXECUTABLE running the `start` subcommand, NOT a
  # bare 'colima start' substring (round-11 finding 2). A substring match admits
  # any process whose args merely CONTAIN that text — e.g. `tail -F
  # /tmp/colima start.log` — to the kill set; age proves staleness, not
  # executable identity. `^([^[:space:]]*/)?colima` requires the command line to
  # BEGIN with an optional path then the colima binary basename; `[[:space:]]+start`
  # then the start subcommand as its own token.
  capture_cmd pgrep -f '^([^[:space:]]*/)?colima[[:space:]]+start([[:space:]]|$)'
  if [[ "$CAP_RC" -gt 1 ]]; then
    printf "re-enumeration of 'colima start' wrappers FAILED (pgrep rc=%s: %s)" "$CAP_RC" "$(printf '%s' "$CAP_ERR" | tr '\n' ' ')"
    return 1
  fi
  [[ "$CAP_RC" -eq 0 ]] && _targets="$CAP_OUT"
  capture_cmd pgrep -f '^([^[:space:]]*/)?limactl[[:space:]]'
  if [[ "$CAP_RC" -gt 1 ]]; then
    printf "re-enumeration of '/limactl ' pids FAILED (pgrep rc=%s: %s)" "$CAP_RC" "$(printf '%s' "$CAP_ERR" | tr '\n' ' ')"
    return 1
  fi
  [[ "$CAP_RC" -eq 0 ]] && _targets="$_targets $CAP_OUT"
  _targets="$(printf '%s' "$_targets" | tr -s '[:space:]' ' ' | sed 's/^ //; s/ $//')"
  # shellcheck disable=SC2086
  if ! _why="$(_pids_all_older_than "$COLIMA_BOOT_GRACE_SECS" $_targets)"; then
    printf '%s' "$_why"
    return 1
  fi
  printf '%s' "$_targets"
  return 0
}
# Launch `colima start` in the background and ACKNOWLEDGE it actually started
# (round-10 finding 7). The bare `( nohup colima start & )` idiom returns 0 even
# when the exec or its log redirection fails immediately, so a self-heal branch
# would stamp a 10-min cooldown and record a remediation over a start that never
# ran (suppressing retries). Verify (a) the log opens for append AND (b) the
# child is still alive after a short grace — an immediate exec/redirect failure
# dies within ~1s while a real boot stays up ~45s. rc 0 = acknowledged (the
# caller may stamp the cooldown + record the remediation); rc 1 + a human reason
# on stdout = NOT acknowledged, so the caller must surface it and NOT stamp
# success (retries stay enabled). Bash-3.2 safe.
# Why the launched `colima start` (pid $1, log $2) is no longer in the job table:
# printed, always rc 1. Split out of _ack_colima_start.
_colima_exit_diagnostic() {
  # Not running. `ps` is consulted only to make the diagnostic specific — it
  # never decides the outcome, so its own failure modes cannot cause a false
  # acknowledgement.
  # `ps -p` returns rc 0 when SOME process holds the pid now (which, after the
  # job table said "not running", means the pid was recycled), rc 1 when none
  # does (the ordinary confirmed exit), and rc>1/127 when ps itself could not
  # run. The OUTCOME is the same for all three — the job left the table, so the
  # boot is not running — but the three must not print the same thing: reporting
  # a FAILED probe as "exited within 2s" discards CAP_RC/CAP_ERR and sends the
  # reader hunting a launch failure that never happened (#1509 review MEDIUM).
  capture_cmd ps -ww -p "$1" -o command=
  if [[ "$CAP_RC" -eq 0 ]]; then
    printf "background 'colima start' did not stay alive (pid=%s left this shell's job table and now belongs to '%s' — our launch exited and the pid was reused; see %s)" "$1" "$(printf '%s' "$CAP_OUT" | tr '\n' ' ')" "$2"
    return 1
  fi
  if [[ "$CAP_RC" -ne 1 ]]; then
    printf "background 'colima start' did not stay alive (pid=%s left this shell's job table, so the boot is NOT running; what holds the pid now is unknown because the ps probe FAILED rc=%s: %s; see %s)" "$1" "$CAP_RC" "$(printf '%s' "${CAP_ERR:-<no stderr>}" | tr '\n' ' ')" "$2"
    return 1
  fi
  printf "background 'colima start' did not stay alive (pid=%s exited within 2s — immediate launch/redirect failure; see %s)" "$1" "$2"
  return 1
}

# rc0 when the autostart log $1 can be appended to; rc1 with the refusal on
# stdout otherwise. Split out of _ack_colima_start.
_colima_log_appendable() {
  local _open_err
  if ! _open_err="$( { : >> "$1"; } 2>&1 )"; then
    printf 'cannot open %s for append: %s — refusing to launch' "$1" "${_open_err:-<no stderr>}"
    return 1
  fi
}

# The refusal when the job-table probe for pid $1 failed (rc $2, log $3).
# Split out of _ack_colima_start.
_colima_jobs_indeterminate() {
  printf "background 'colima start' liveness INDETERMINATE (pid=%s; the shell job-table probe FAILED rc=%s — its cause was appended to the log) — cannot tell a live boot from an exited one, so the cooldown stays UNSTAMPED and the next tick retries; see %s" "$1" "$2" "$3"
}

_ack_colima_start() { # -> rc0 (acknowledged, no output) ; rc1 (reason on stdout)
  local _log="$HB_DIR/.colima-autostart.log" _pid _running="" _jobs_rc _jobsf _jobline
  _colima_log_appendable "$_log" || return 1
  # Capture the launched pid DIRECTLY from $! (round-14 MEDIUM 1). The old
  # `( nohup colima start & echo $! > "$_pidf" )` routed the pid through a file
  # and IGNORED a failed write: a stale read-only pidf left by an earlier boot —
  # pointing at ANY live process whose argv merely contains "colima" — then made
  # a failed launch read as acknowledged (false remediation + a 10-min cooldown
  # that suppresses the next retry). $! is the pid of the process we JUST
  # backgrounded: it cannot be stale and needs no pid-file write that can fail.
  nohup colima start >> "$_log" 2>&1 &
  _pid=$!
  sleep 2
  # Ask the SHELL whether the job we started is still running, rather than asking
  # the OS about a pid. `jobs -pr` lists the pids of this shell's own RUNNING
  # jobs, so a match is proof of both liveness AND identity: the table can only
  # contain children this shell created, and an exited job leaves it even though
  # its pid may already belong to someone else.
  #
  # Every pid-attribute test tried before this one had a race. Matching the
  # `colima`+`start` command text accepted an unrelated process that also runs
  # colima (round-14). Adding the launch-time parent pid for comparison did not
  # close it either: reading that parent needs a `ps` AFTER the fork — and
  # `capture_cmd` forks for its own mktemp first — so an instantly-failing launch
  # could already be reaped and its pid recycled before the reference was even
  # taken, leaving both probes agreeing about a process that was never ours
  # (#1509 review HIGH). The job table needs no reference value and no second
  # probe, so there is no window to lose.
  #
  # Verified on macOS bash 3.2.57 INSIDE a command substitution, which is where
  # this function runs: a live child is listed, a child that has exited is not,
  # and an unrelated pid never appears. `kill -0` is NOT usable here — it reports
  # GONE for a reaped child and ALIVE for a recycled pid, which is exactly
  # backwards for this question.
  if [[ "$_pid" =~ ^[0-9]+$ ]]; then
    # The builtin runs in THIS shell, with nothing but a redirect: never inside
    # `$( )` and never in a pipeline. A subshell receives a COPY of the job table
    # made when it was forked, so a child that exits between that fork and the
    # builtin is still listed as RUNNING in the copy while the launcher has
    # already reaped it. Measured on bash 3.2.57, probing straight after a launch
    # that exits immediately: `$(jobs -pr | tr ...)` reported the pid running
    # while `jobs -pr > file` in the launcher reported it gone. Taking the stale
    # answer is a false acknowledgement of a boot that died, plus a 10-minute
    # cooldown that suppresses the retry (#1509 review HIGH).
    #
    # The status is CHECKED. `pipefail` is on but `errexit` is not, so a failing
    # `jobs` would otherwise yield an empty job set that reads as "the boot is
    # gone" — rejecting a LIVE launch, blaming pid reuse, and losing the real
    # cause entirely (#1509 review MEDIUM). An unusable job table is
    # INDETERMINATE, not a verdict.
    # rc is read on the line straight after the redirect, NOT from `$?` inside an
    # `if !` branch, where it is the negated status and always 0.
    #
    # The snapshot file lives beside the log, whose appendability was just
    # confirmed above, and carries `$$` so two heartbeat processes cannot collide.
    # bash 3.2 has no BASHPID, but `$$` differs per PROCESS, which is what matters.
    _jobsf="$HB_DIR/.colima-jobs.$$"
    # Brace group, NOT a subshell: `{ ...; } 2>>file` redirects without forking, so
    # the builtin still runs in this shell while its stderr is captured.
    #
    # The sink is the EXISTING log, opened for APPEND — not a second new file. The
    # failure worth diagnosing here is "cannot create the snapshot", and a
    # directory that refuses to create files refuses to create the capture file
    # too: the sink would fail before `jobs` ran and the cause would reach nobody,
    # leaving the reported problem to say the stderr was empty (#1509 review
    # MEDIUM). This log's appendability is CONFIRMED at the top of this function,
    # before anything is launched, so it is the one sink already known to work —
    # and it is the file the message below already tells the reader to open.
    { jobs -pr > "$_jobsf"; } 2>>"$_log"
    _jobs_rc=$?
    [[ "$_jobs_rc" -eq 0 ]] || {
      rm -f "$_jobsf"
      _colima_jobs_indeterminate "$_pid" "$_jobs_rc" "$_log"
      return 1
    }
    # Read WITHOUT a pipeline, so the accumulated value survives into this shell.
    while read -r _jobline; do _running="$_running $_jobline"; done < "$_jobsf"
    rm -f "$_jobsf"
    case " $_running " in
      *" $_pid "*) return 0 ;;
    esac
    _colima_exit_diagnostic "$_pid" "$_log"
    return 1
  fi
  printf "background 'colima start' did not stay alive (pid='%s' is not a valid pid — \$! was not captured; see %s)" "${_pid:-<none>}" "$_log"
  return 1
}
# Shared pre-stop guard (round-12 finding 1). `colima stop` / `colima stop
# --force` tears down whichever Colima/Lima instance is live at the instant it
# runs, not just the proven-stale pids the cleanup set out to reap. Each cleanup
# branch entered off an EARLIER lima_live_instances=0 inventory computed hundreds
# of lines up; re-aging the OLD pid snapshot alone cannot see a legitimate boot
# that started SINCE. Re-run the live inventory immediately before EVERY stop:
#   (1) _count_live_lima_instances — any non-Stopped instance is a live/booting VM;
#   (2) `colima status` rc 0 — a running backend;
#   (3) a colima-start/limactl wrapper younger than the boot grace — a boot
#       in progress not yet registered as an instance.
# Any of the three => a fresh instance the broad stop would destroy. rc 0 (no
# output) = inventory still clear, safe to stop; rc 1 + a human reason on stdout =
# a fresh instance is live, the caller MUST abort the stop. A probe that cannot
# run to a conclusion fails CLOSED (rc 1) — refusing the stop is the safe side.
# Bash-3.2 safe.
# The pids of live `colima start` wrappers and `limactl` processes, space
# separated, on stdout; on a failed pgrep, rc 1 with the refusal on stdout.
# Split out of _abort_if_fresh_lima_instance.
_lima_wrapper_pids() {
  local _targets=""
  capture_cmd pgrep -f '^([^[:space:]]*/)?colima[[:space:]]+start([[:space:]]|$)'
  if [[ "$CAP_RC" -gt 1 ]]; then
    printf "pre-stop re-enumeration of 'colima start' wrappers FAILED (pgrep rc=%s: %s) — refusing the stop" "$CAP_RC" "$(printf '%s' "$CAP_ERR" | tr '\n' ' ')"
    return 1
  fi
  [[ "$CAP_RC" -eq 0 ]] && _targets="$CAP_OUT"
  capture_cmd pgrep -f '^([^[:space:]]*/)?limactl[[:space:]]'
  if [[ "$CAP_RC" -gt 1 ]]; then
    printf "pre-stop re-enumeration of '/limactl ' pids FAILED (pgrep rc=%s: %s) — refusing the stop" "$CAP_RC" "$(printf '%s' "$CAP_ERR" | tr '\n' ' ')"
    return 1
  fi
  [[ "$CAP_RC" -eq 0 ]] && _targets="$_targets $CAP_OUT"
  _targets="$(printf '%s' "$_targets" | tr -s '[:space:]' ' ' | sed 's/^ //; s/ $//')"
  printf '%s' "$_targets"
}

# rc0 when every live colima-start/limactl wrapper is older than COLIMA_BOOT_GRACE_SECS (part of
# the proven-stale set); rc1 with the refusal on stdout otherwise. Split out of
# _abort_if_fresh_lima_instance.
_lima_wrappers_are_stale() {
  local _targets _why
  if ! _targets="$(_lima_wrapper_pids)"; then
    printf '%s' "$_targets"
    return 1
  fi
  # shellcheck disable=SC2086
  if ! _why="$(_pids_all_older_than "$COLIMA_BOOT_GRACE_SECS" $_targets)"; then
    printf 'a colima-start/limactl wrapper is too fresh to be part of the proven-stale set (%s) — a boot in progress' "$_why"
    return 1
  fi
}

_abort_if_fresh_lima_instance() { # -> rc0 clear ; rc1 reason-on-stdout
  local _live _cs_rc
  # Proven wedged (hstack#3770): the stop has to go through a VM Lima calls alive. A wrapper too fresh to be stale still
  # stops it. The earlier orphan cleanup runs before the proof is computed, so this is never set for it.
  if [[ "${colima_wedge_kill_ok:-0}" -eq 1 ]]; then
    _lima_wrappers_are_stale
    return
  fi
  if ! _live="$(_count_live_lima_instances)"; then
    printf 'pre-stop Lima re-enumeration FAILED (%s) — refusing the stop rather than risk tearing down a boot whose state cannot be read' "$_live"
    return 1
  fi
  if (( _live > 0 )); then
    printf 'a fresh Lima instance is live (limactl list --json now reports %s non-stopped instance(s)) — a legitimate boot started since the cleanup inventory' "$_live"
    return 1
  fi
  if command -v colima >/dev/null 2>&1; then
    capture_cmd with_timeout 20 colima status
    _cs_rc="$CAP_RC"
    if [[ "$_cs_rc" -eq 0 ]]; then
      printf "a fresh Colima backend is now running ('colima status' rc=0) — a legitimate boot started since the cleanup inventory"
      return 1
    elif [[ "$_cs_rc" -ne 1 ]]; then
      # rc is neither 0 (running) nor 1 (colima ran and reports NOT running): a
      # 20s probe timeout (perl SIGALRM -> 142), a broken shim (127), a
      # not-permitted binary (126), or any other nonzero is INDETERMINATE and does
      # NOT prove no instance is running. Fail CLOSED — only a conclusive stopped
      # status (rc 1) or does-not-exist (colima absent from PATH) permits the stop.
      # Treating a failed/timed-out probe as stopped would tear down a live backend.
      printf "pre-stop 'colima status' is INDETERMINATE (rc=%s, stderr='%s') — cannot prove no Colima backend is running; refusing the stop" "$_cs_rc" "$(printf '%s' "$CAP_ERR" | tr '\n' ' ')"
      return 1
    fi
  fi
  _lima_wrappers_are_stale || return 1
  return 0
}

# The ERE matching the Colima engine's processes: everything lima runs from the Colima home (its hostagent, the
# user-mode network, the ssh control master: all measured at PRI 4 on 2026-10-29), and the Virtualization.framework
# VM process.
_colima_engine_pattern() {
  printf '%s/|com\\.apple\\.Virtualization\\.VirtualMachine' "$(ere_escape "${COLIMA_HOME:-$HOME/.colima}")"
}

# The Colima engine's own processes, one pid per line (:func:`_colima_engine_pattern`). rc 1 with the reason on
# stdout when pgrep fails (rc > 1); none found (rc 1) is an empty, successful answer.
_colima_engine_pids() {
  capture_cmd pgrep -f "$(_colima_engine_pattern)"
  if [[ "$CAP_RC" -gt 1 ]]; then
    printf "pgrep for the Colima engine FAILED (rc=%s: %s)" "$CAP_RC" "$(printf '%s' "${CAP_ERR:-<no stderr>}" | tr '\n' ' ')"
    return 1
  fi
  printf '%s\n' "$CAP_OUT"
}

# True only when the kernel answers "No such process" (ESRCH) for <pid>. Any other answer, "Operation not permitted"
# included, proves nothing about the process, so it is not gone. bash says "No such process", zsh "no such process";
# neither localizes the strerror text on macOS.
_pid_is_gone() {
  local err
  err="$(kill -0 "$1" 2>&1)" && return 1
  [[ "$err" == *[Nn]"o such process"* ]]
}

# Move the Colima engine out of darwin-background priority (hstack#3752). The heartbeat starts colima in the
# background, and the engine it starts outlives the heartbeat's launchd job: measured at PRI 4 (efficiency cores,
# throttled I/O), it then answers its probes so slowly at high load that the wedged-wrapper cleanup reads it as
# wedged, and the stop + background restart repeats. Every tick, each engine process at PRI <= 4 gets the same
# `taskpolicy -B` the runner probe prescribes. A pid gone between pgrep and ps is a benign race, with exactly one
# signature: ps rc 1 with nothing on stdout or stderr, AND the kernel's ESRCH (:func:`_pid_is_gone`). Any other probe
# or taskpolicy failure is a problem, never silent: a failed capture (rc 127) is one even for a pid that is gone, since
# it is the host failing. macOS only: elsewhere there is no darwin-background band.
_unjail_colima_engine() {
  local pids pid pri cleared="" failed=""
  [[ "$(uname -s)" == Darwin ]] || return 0
  if ! pids="$(_colima_engine_pids)"; then
    problems+=("Colima engine QoS probe: ${pids}")
    return 0
  fi
  for pid in $pids; do
    capture_cmd ps -o pri= -p "$pid"
    pri="$(printf '%s' "$CAP_OUT" | tr -d ' ')"
    if [[ "$CAP_RC" -eq 1 && -z "$pri" && -z "$CAP_ERR" ]] && _pid_is_gone "$pid"; then
      continue
    elif [[ "$CAP_RC" -ne 0 || ! "$pri" =~ ^[0-9]+$ ]]; then
      failed+=" ${pid} (ps rc=${CAP_RC}, pri='${pri}': ${CAP_ERR:-<no stderr>})"
    elif [[ "$pri" -le 4 ]] && ! python3 "$SCRIPT_DIR/ci_heartbeat_hllm_holds.py" "$pid" "Colima engine"; then
      if capture_cmd taskpolicy -B -p "$pid"; then cleared+=" ${pid}"; else failed+=" ${pid} (taskpolicy rc=${CAP_RC}: ${CAP_ERR:-<no stderr>})"; fi
    fi
  done
  [[ -z "$cleared" ]] || remediations+=("Colima engine was QoS-JAILED (pri<=4 DARWIN_BG):${cleared} — moved out with taskpolicy -B (hstack#3752)")
  [[ -z "$failed" ]] || problems+=("Colima engine QoS check FAILED:${failed} — a jailed VM runs on the efficiency cores and reads as wedged at high load")
}
oldest_lima_age=0
# youngest_lima_age = the MIN age across probed pids. The age gates below act on
# the YOUNGEST (not the oldest): both cleanup branches kill EVERY pid in
# lima_pids, so a stale wrapper alongside a fresh `colima start` (under the grace)
# must NOT open the gate and murder the fresh boot. Only set when a pid is
# actually probed; when lima_age_probe_ok=1 with a non-empty lima_pids at least
# one pid was probed, so the gates never read an empty value (short-circuited by
# the lima_age_probe_ok/-n lima_pids checks that precede it). oldest_lima_age is
# kept for the human-readable display in the two remediation messages.
youngest_lima_age=""
lima_age_probe_ok=1
for _p in $lima_pids; do
  if ! _age="$(proc_age_secs "$_p" 2>&1)"; then
    problems+=("Lima process-age probe FAILED for pid ${_p}: ${_age:-<no diagnostic>} — refusing all age-gated Colima cleanup/start automation this tick")
    lima_age_probe_ok=0
    continue
  fi
  (( _age > oldest_lima_age )) && oldest_lima_age="$_age"
  if [[ -z "$youngest_lima_age" ]] || (( _age < youngest_lima_age )); then
    youngest_lima_age="$_age"
  fi
done

if [[ "$lima_proc_probe_ok" -eq 1 && "$lima_vm_probe_ok" -eq 1 && "$lima_age_probe_ok" -eq 1 && "$colima_probe_ok" -eq 1 && "$tw_local_ok" -eq 1 && "$lima_live_instances" -eq 0 && -n "$lima_pids" && "$colima_running" -eq 0 && "$tw_local" -gt 5000 && "$youngest_lima_age" -gt "$COLIMA_BOOT_GRACE_SECS" ]]; then
  # Orphaned limactl (no live Colima instance) actively churning localhost —
  # pure zombie, safe to kill. This is the known-safe 2026-07-06 pattern.
  # Age gate: >COLIMA_BOOT_GRACE_SECS rules out a boot in progress. The checked Lima inventory
  # proves no backend/instance is live before any broad limactl mutation.
  lima_cleanup_ok=1
  # Class C TOCTOU re-age (round-10 finding 5 sweep): youngest_lima_age was
  # computed from the EARLIER lima_pids snapshot. This branch kills the snapshot
  # pids BY PID (never a pattern, so a fresh unrelated wrapper is not a target),
  # but a snapshot pid that died and had its number REUSED by a fresh process
  # would be signalled. Re-age the exact snapshot set immediately before the kill
  # and refuse if any is now younger than the boot grace (a reused/too-fresh pid).
  # shellcheck disable=SC2086
  if ! _lima_reage_why="$(_pids_all_older_than "$COLIMA_BOOT_GRACE_SECS" $lima_pids)"; then
    problems+=("orphaned limactl cleanup: ${_lima_reage_why} — re-aged the snapshot pids immediately before the kill and refusing (a since-reused/too-fresh pid must not be signalled); remediation not recorded")
    lima_cleanup_ok=0
  fi
  # pgrep supplied a space-separated list of bare numeric PIDs; intentional
  # word splitting lets one kill invocation signal the full proven set.
  # shellcheck disable=SC2086
  if [[ "$lima_cleanup_ok" -eq 1 ]] && ! lima_kill_err="$(kill $lima_pids 2>&1)"; then
    problems+=("orphaned limactl cleanup: SIGTERM FAILED for pids [${lima_pids}]: ${lima_kill_err:-<no stderr>} — processes remain live; remediation not recorded")
    lima_cleanup_ok=0
  fi
  # `colima stop` is a BROAD teardown of whatever Colima/Lima instance is live
  # RIGHT NOW, so it must NOT run once a fresh boot has begun. The re-age above
  # only proves the OLD lima_pids snapshot is still stale; it never repeats the
  # lima_live_instances inventory, so a legitimate `colima start` launched since
  # would be torn down (round-12 finding 1, the missed sibling of the round-11
  # --force guard). Re-run the SAME live inventory immediately before the stop via
  # the shared guard and ABORT if any fresh/booting instance now exists.
  if [[ "$lima_cleanup_ok" -eq 1 ]]; then
    if _lima_fresh_why="$(_abort_if_fresh_lima_instance)"; then
      if ! lima_stop_err="$(with_timeout 20 colima stop 2>&1)"; then
        problems+=("orphaned limactl cleanup: 'colima stop' FAILED or timed out: ${lima_stop_err:-<no stderr>} — remediation incomplete")
        lima_cleanup_ok=0
      fi
    else
      problems+=("orphaned limactl cleanup: ${_lima_fresh_why} — ABORTING 'colima stop' to avoid tearing down a fresh Colima/Lima boot that appeared since the cleanup inventory; remediation not recorded")
      lima_cleanup_ok=0
    fi
  fi
  if [[ "$lima_cleanup_ok" -eq 1 ]]; then
    remediations+=("killed orphaned limactl [pids: ${lima_pids}, oldest ${oldest_lima_age}s] + colima stop — was churning ${tw_local} localhost TIME_WAIT with NO live Colima instance (IPv4 ephemeral-port exhaustion / phantom Wi-Fi outage)")
  fi
fi
