# shellcheck shell=bash
# ci-heartbeat.sh, part 5 of 10: section 8: the colima restart and its started-by checks.
# Sourced by ci-heartbeat.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

# Post-reboot self-heal: colima does NOT auto-start on this host (its brew
# service sits in error state), so after any reboot docker stays DOWN until
# someone runs `colima start` — previously a manual step. Auto-start only in
# the unambiguous state: daemon unresponsive AND no instance running AND no
# limactl processes at all (nothing mid-startup, nothing to orphan-kill).
# 10-min cooldown so a failing start can't stack; runs in background so the
# 60s tick never blocks on the ~45s startup.
colima_stamp="$HB_DIR/.colima-autostart.last"
# The age-gated cleanup below never touches a VM Lima reports alive, so one that hangs while reported Running, or a
# Broken one, needs another way out (hstack#3770): the proven route, whose gates are in ci-heartbeat-wedge.sh.
_colima_wedge_proof
# The hostagent of a boot in progress keeps writing its log. At load ~150 a boot outlived a 300s age gate,
# and two heartbeats on separate cooldown stamps killed each other's boot for 30+ minutes (2026-10-29). So the
# wedged-wrapper cleanup also needs that log SILENT for COLIMA_HA_LOG_SILENT_SECS; a missing or unreadable log keeps
# the age-only rule. The proven route reads it too, until its veto ends (_colima_wedge_kill_gates), and counts an
# unreadable age as a log just written (ha_log_age_unreadable): it stops a VM Lima calls alive, so it fails safe.
ha_log="${COLIMA_HOME:-$HOME/.colima}/_lima/colima/ha.stderr.log"
ha_log_quiet=1
if [[ -e "$ha_log" ]]; then
  if _ha_mtime="$(_colima_file_mtime "$ha_log")" && _ha_now="$(_now_epoch_checked)"; then
    (( _ha_now - _ha_mtime <= COLIMA_HA_LOG_SILENT_SECS )) && ha_log_quiet=0
  else
    ha_log_age_unreadable=1
    problems+=("colima hostagent log ${ha_log}: age unreadable (${_ha_mtime:-} ${_ha_now:-}) — the wedged-wrapper cleanup keeps the process-age gate alone, and the proven route holds its veto until ${COLIMA_HA_LOG_VETO_MAX_SECS}s")
  fi
fi
_colima_wedge_kill_gates
if [[ "$lima_proc_probe_ok" -eq 1 && "$lima_vm_probe_ok" -eq 1 && "$colima_probe_ok" -eq 1 && "$lima_live_instances" -eq 0 && "$docker_ok" -eq 0 && "$colima_running" -eq 0 && -z "$lima_pids" ]]; then
  if ! now_epoch="$(_now_epoch_checked)"; then
    problems+=("colima autostart cooldown SKIPPED: ${now_epoch} — cannot time-anchor the 10-min cooldown this tick, so the background 'colima start' self-heal is deferred")
  elif ! last_epoch="$(read_cooldown_stamp "$colima_stamp" 2>&1)"; then
    problems+=("colima autostart cooldown probe FAILED: ${last_epoch} — refusing background 'colima start' this tick (a corrupt stamp must not relaunch every 60s)")
  else
    if [[ "$last_epoch" -gt "$now_epoch" ]]; then
      problems+=("colima autostart cooldown stamp ${colima_stamp} is in the FUTURE (${last_epoch} > now ${now_epoch}: clock rollback or corruption) — treating as expired and re-running the self-heal to re-stamp")
      last_epoch=0
    fi
    if (( now_epoch - last_epoch > 600 )); then
      # Acknowledged background start (round-10 finding 7): stamp the cooldown +
      # record the remediation ONLY AFTER the launch is confirmed alive, so an
      # immediate launch/redirect failure cannot suppress retries for 10 min behind
      # a false remediation. A non-acknowledged start is surfaced loud and leaves the
      # cooldown UNstamped so the next tick retries.
      if _acs_why="$(_ack_colima_start)"; then
        if ! _cd_err="$(write_cooldown_stamp "$colima_stamp" "$now_epoch" 2>&1)"; then
          problems+=("colima autostart cooldown: ${_cd_err} — a background 'colima start' was launched and acknowledged live but its cooldown could not be recorded; it may relaunch next tick")
        else
          remediations+=("docker DOWN with no Colima instance and no limactl — launched background 'colima start' (post-reboot self-heal, acknowledged live); progress in .colima-autostart.log")
        fi
      else
        problems+=("colima autostart: ${_acs_why} — NOT recording a cooldown stamp so the next tick retries; NO remediation recorded")
      fi
    fi
  fi
elif [[ "$lima_proc_probe_ok" -eq 1 && "$lima_age_probe_ok" -eq 1 && ( "$colima_wedge_kill_ok" -eq 1 || ( "$lima_vm_probe_ok" -eq 1 && "$colima_probe_ok" -eq 1 && "$lima_live_instances" -eq 0 && "$docker_ok" -eq 0 && "$colima_running" -eq 0 && -n "$lima_pids" && "$youngest_lima_age" -gt "$COLIMA_BOOT_GRACE_SECS" && "$ha_log_quiet" -eq 1 ) ) ]]; then
  # Wedged-wrapper self-heal (2026-07-07): a `colima start -f` whose VM died
  # (lima 2.1.3 hostagent "send on closed channel" panic at qemu_driver.go:407,
  # or a lost start race) lingers FOREVER holding limactl pids, so the
  # no-limactl branch above never fires and docker stays DOWN (observed
  # 02:19->05:21 outage, 3h of UNRESPONSIVE ticks with zero remediation).
  # Age gate >COLIMA_BOOT_GRACE_SECS plus a silent hostagent log (ha_log_quiet): a boot
  # still writing its log is in progress however long it takes, so this never
  # murders one. Same stamp/cooldown as the branch above so
  # the two branches can't stack starts.
  if ! now_epoch="$(_now_epoch_checked)"; then
    problems+=("wedged Colima cleanup cooldown SKIPPED: ${now_epoch} — cannot time-anchor the cooldown this tick, so the wedged-wrapper cleanup is deferred")
  elif ! last_epoch="$(read_cooldown_stamp "$colima_stamp" 2>&1)"; then
    problems+=("wedged Colima cleanup cooldown probe FAILED: ${last_epoch} — refusing to stack a new start")
  else
    if [[ "$last_epoch" -gt "$now_epoch" ]]; then
      problems+=("wedged Colima cleanup cooldown stamp ${colima_stamp} is in the FUTURE (${last_epoch} > now ${now_epoch}: clock rollback or corruption) — treating as expired and re-running the self-heal to re-stamp")
      last_epoch=0
    fi
    if (( now_epoch - last_epoch > 600 )); then
      wedge_cleanup_ok=1
      # TOCTOU re-verification (round-10 finding 5): youngest_lima_age gated this
      # branch off an EARLIER lima_pids snapshot (~180 lines up). A `colima start`
      # launched SINCE that snapshot would be murdered by the old pattern-based
      # `pkill -f 'colima start'` (it matched ARGV, not the proven-stale pid set).
      # Re-enumerate the CURRENT kill targets, age each, and kill EXACTLY the
      # proven-stale set BY PID — refusing the whole cleanup if any current target
      # is younger than the boot grace (a boot in progress) or its age is unprovable.
      _wedge_pids=""
      if _wedge_reverify="$(_wedge_stale_targets)"; then
        _wedge_pids="$_wedge_reverify"
        # shellcheck disable=SC2086
        if [[ -n "$_wedge_pids" ]] && ! wedge_kill_err="$(kill $_wedge_pids 2>&1)"; then
          problems+=("wedged Colima cleanup: SIGTERM FAILED for limactl pids [${_wedge_pids}]: ${wedge_kill_err:-<no stderr>} — refusing to report remediation or stack a new start")
          wedge_cleanup_ok=0
        fi
      else
        problems+=("wedged Colima cleanup: ${_wedge_reverify} — re-verified target freshness immediately before the kill and refusing (a fresh 'colima start'/limactl launched since the snapshot must not be killed); NOT stacking a new start")
        wedge_cleanup_ok=0
      fi
      # `colima stop --force` and the kill are ONE destructive unit: skip BOTH when
      # the re-verify refused, so a fresh boot in progress is never torn down.
      if [[ "$wedge_cleanup_ok" -eq 1 ]]; then
        sleep 3
        # Re-prove NO fresh Colima/Lima instance exists IMMEDIATELY before the
        # force-stop (round-11 finding 3, generalized in round-12 finding 1). The
        # freshness proof + SIGTERM + 3s settle above open a window in which a
        # legitimate `colima start` can begin; `colima stop --force` runs AFTER that
        # window, so without a re-check it would tear down the fresh boot. Use the
        # SAME shared pre-stop guard the graceful `colima stop` uses — it re-runs the
        # live lima_live_instances inventory AND re-enumerates young colima-start/
        # limactl wrappers (the round-11 pid re-verify was pid-only, so a fresh
        # instance with no young wrapper slipped past) — and ABORT loud on any fresh
        # instance rather than kill it.
        if ! _wedge_prestop="$(_abort_if_fresh_lima_instance)"; then
          problems+=("wedged Colima cleanup: ${_wedge_prestop} — a fresh Colima/Lima boot appeared during the SIGTERM settle window; ABORTING 'colima stop --force' to avoid tearing down a legitimate boot; NOT reporting remediation or stacking a new start")
          wedge_cleanup_ok=0
        elif ! wedge_stop_err="$(with_timeout 30 colima stop --force 2>&1)"; then
          problems+=("wedged Colima cleanup: 'colima stop --force' FAILED or timed out: ${wedge_stop_err:-<no stderr>} — refusing to report remediation or stack a new start")
          wedge_cleanup_ok=0
        fi
      fi
      if [[ "$wedge_cleanup_ok" -eq 1 ]]; then
        # Acknowledged background start (round-10 finding 7): stamp the cooldown +
        # record the remediation ONLY AFTER the launch is confirmed alive; a
        # non-acknowledged start is surfaced loud and leaves the cooldown UNstamped
        # so the next tick retries rather than being suppressed for 10 min.
        if _acs_why="$(_ack_colima_start)"; then
          # The restart gets a whole proof window of its own: a slow boot is not a wedge.
          _colima_streak_clear
          if ! _cd_err="$(write_cooldown_stamp "$colima_stamp" "$now_epoch" 2>&1)"; then
            problems+=("wedged Colima cleanup: ${_cd_err} — a colima start was launched and acknowledged live but its cooldown could not be recorded; it may relaunch next tick")
          else
            remediations+=("docker DOWN with WEDGED colima/limactl wrappers [killed pids: ${_wedge_pids}, oldest ${oldest_lima_age}s] — killed corpses + colima stop --force + background 'colima start' (wedged-wrapper self-heal, acknowledged live)")
          fi
        else
          problems+=("wedged Colima cleanup: ${_acs_why} — NOT recording a cooldown stamp so the next tick retries; NO remediation recorded")
        fi
      fi
    fi
  fi
fi
# Whoever started the engine, it must not run in the darwin-background band (hstack#3752).
_unjail_colima_engine

# The REAL exhaustion predictor is distinct local ephemeral ports consumed, not raw
# TIME_WAIT count: many TW share a local port (same L, different foreign), and a
# reboot-clearable "wedged reaper" can leave tens of thousands of harmless frozen
# corpses parked below the ceiling. Alert only when actual headroom is thin.
port_range_ok=1
capture_cmd sysctl -n net.inet.ip.portrange.first
range_first="$CAP_OUT"
if [[ "$CAP_RC" -ne 0 || ! "$range_first" =~ ^[0-9]+$ || "$range_first" -lt 1 || "$range_first" -gt 65535 ]]; then
  problems+=("ephemeral-port range probe FAILED: sysctl net.inet.ip.portrange.first rc=${CAP_RC}, value='${range_first}', stderr='${CAP_ERR:-<none>}' — refusing fallback policy values and suppressing port automation this tick")
  port_range_ok=0
fi
capture_cmd sysctl -n net.inet.ip.portrange.last
range_last="$CAP_OUT"
if [[ "$CAP_RC" -ne 0 || ! "$range_last" =~ ^[0-9]+$ || "$range_last" -lt 1 || "$range_last" -gt 65535 ]]; then
  problems+=("ephemeral-port range probe FAILED: sysctl net.inet.ip.portrange.last rc=${CAP_RC}, value='${range_last}', stderr='${CAP_ERR:-<none>}' — suppressing port automation this tick")
  port_range_ok=0
fi
if [[ "$port_range_ok" -eq 1 && "$range_last" -lt "$range_first" ]]; then
  problems+=("ephemeral-port range probe FAILED: invalid kernel range ${range_first}-${range_last} (last < first) — suppressing port automation this tick")
  port_range_ok=0
fi
if [[ "$port_range_ok" -eq 1 ]]; then
  port_ceiling=$(( range_last - range_first + 1 ))
else
  range_first=1
  range_last=0
  port_ceiling=0
fi
ports_used=0
ports_used_ok=1
if [[ "$netstat_ok" -eq 1 && "$port_range_ok" -eq 1 ]]; then
  # `set -o pipefail` makes the assignment's rc the pipeline's rightmost non-zero
  # stage. It MUST be inspected: a `sort`/`wc` failure under host pressure yields
  # a partial/zero count, which INFLATES headroom and SILENTLY suppresses both
  # the exhaustion alert and the reclaim. Fail toward surfacing: on a failed
  # pipeline (or a non-numeric count) raise a loud problem and do NOT trust
  # ports_used/headroom for alert-suppression this tick.
  ports_used="$(awk -v lo="$range_first" -v hi="$range_last" '{n=split($4,a,"."); p=a[n]; if(p>=lo && p<=hi) print p}' <<<"$netstat_out" | sort -u | wc -l | tr -d ' ')"
  _ports_used_rc=$?
  if [[ "$_ports_used_rc" -ne 0 || ! "$ports_used" =~ ^[0-9]+$ ]]; then
    problems+=("ephemeral-port usage count FAILED: awk|sort|wc pipeline rc=${_ports_used_rc}, value='${ports_used}' — a partial/zero count would inflate headroom and SUPPRESS the exhaustion alert; refusing to trust port headroom this tick")
    ports_used_ok=0
    ports_used=0
  fi
fi
headroom=$(( port_ceiling - ports_used ))

# How long to wait for a launched reclaim to record its start. This is NOT a
# liveness budget. Both verdicts below are EVENTS that, once true, stay true —
# the reclaim recording its own start, or its pid leaving the process table
# without one — so no amount of host load can turn either into the other, and
# waiting longer can never downgrade a success into a failure. Only a reclaim
# that is STILL RUNNING yet has recorded nothing at all reaches this bound, and
# that is reported INDETERMINATE rather than as a failed launch.
TW_RECLAIM_START_WAIT_SECONDS=30

# Read <marker> and report whether it records <pid>. The reclaim writes its OWN
# pid there and the governor deletes the file before every launch, so neither a
# marker left by an earlier reclaim nor a recycled pid can answer for this launch.
#
# THREE outcomes, deliberately distinct. An UNREADABLE marker is not the same
# observation as an ABSENT one, and collapsing them re-creates the exact false
# verdict this whole path exists to remove: a reclaim that recorded its start
# into a file the heartbeat cannot open would read as one that never started, and
# the OS cause would reach nobody.
#
#   rc0 = the marker records <pid> — the reclaim started
#   rc1 = nothing to read yet: no marker, or a marker that does not name <pid>
#         (including the empty file that exists for an instant between create and
#         write, where `read` returns 1 with NO stderr)
#   rc2 = the marker EXISTS and could not be read; TW_MARKER_ERR names the cause
#
# The discriminator is stderr, not the status: all three shapes return 1 from
# `read` (measured on bash 3.2.57 — an unreadable file, a directory at the path,
# and an absent file). A failed redirect prints to stderr and never runs `read`;
# an empty file prints nothing. `[[ -e ]]` rather than `[[ -f ]]` so junk left at
# the marker path (a directory) is reported as unreadable rather than as absent.
# The sink is a FRESH mktemp, never a fixed path, for the reason capture_cmd
# documents. Bash-3.2 safe.
TW_MARKER_ERR=""
_tw_started_by() { # _tw_started_by <marker> <pid>
  local _seen="" _errf
  TW_MARKER_ERR=""
  [[ -e "$1" ]] || return 1
  if ! _errf="$(mktemp 2>/dev/null)"; then
    TW_MARKER_ERR="mktemp FAILED (host disk/TMPDIR exhausted?) — the marker read is not diagnosable"
    return 2
  fi
  # Brace group, NOT a subshell: the redirect captures stderr without forking, so
  # the value read survives into this shell.
  { read -r _seen < "$1"; } 2>"$_errf"
  if [[ -s "$_errf" ]]; then
    TW_MARKER_ERR="$(tr '\n' ' ' < "$_errf")"
    rm -f "$_errf"
    return 2
  fi
  rm -f "$_errf"
  [[ "$_seen" == "$2" ]]
}

# The unreadable-marker verdict, worded once: the wait below reaches it from
# several places and they must not drift apart.
_tw_unreadable_marker_reason() { # _tw_unreadable_marker_reason <marker>
  TW_START_REASON="the start marker $1 EXISTS but could NOT be read (${TW_MARKER_ERR:-<no stderr>}) — a reclaim that recorded its start there is indistinguishable from one that never ran"
}

# The ONE place a NON-start outcome is decided. Every such exit from the wait
# below routes through here, because reaching an exit condition is not evidence
# that the start event did not happen — only that this loop stopped looking. The
# pid can leave the process table, the liveness probe can fail, or the bound can
# elapse WHILE the reclaim is recording its start, and in each case the last
# sample taken before that exit is already out of date. So read the marker ONE
# more time and let a recorded start win.
#
# That is the monotonicity this whole design rests on: once the marker says
# started, no later sample may downgrade it. The pid-is-gone branch had this
# re-read from the start; the probe-failure and bound-elapsed branches did not,
# and a start recorded during the very probe that crossed the bound was reported
# INDETERMINATE with the cooldown left unstamped. Keeping the re-read in one
# function is what makes the three branches provably consistent instead of three
# call sites kept in step by hand.
#
# <fallback-rc> is what the caller would otherwise return: 1 (never started) or 2
# (INDETERMINATE). The caller sets TW_START_REASON before calling; a recorded
# start clears it so no stale reason survives. An unreadable marker stays
# INDETERMINATE here too, never folded back into a failed launch.
_tw_decide_not_started() { # _tw_decide_not_started <marker> <pid> <fallback-rc>
  local _mrc
  _tw_started_by "$1" "$2"; _mrc=$?
  if [[ "$_mrc" -eq 0 ]]; then
    TW_START_REASON=""
    return 0
  fi
  if [[ "$_mrc" -ne 1 ]]; then
    _tw_unreadable_marker_reason "$1"
    return 2
  fi
  return "$3"
}

# Wait for the launched reclaim to ANNOUNCE ITSELF, instead of sampling `ps` a
# fixed 2s after the launch and reading a miss as an immediate exit. That sample
# lost the acknowledgement two ways on a loaded host (hstack#1520): the child may
# not have exec-ed the assassin yet, so its command line does not name it; and a
# reclaim that legitimately FINISHES in under two seconds — run_reclaim returns
# at once when the loopback count already sits below its floor — is simply gone
# by the time the sample runs. Both read as "did not stay alive", which leaves
# the cooldown unstamped and relaunches the reclaim on the very next 60s tick.
#
#   rc0 = the reclaim recorded its start; the caller may record the remediation
#   rc1 = the pid left the process table having recorded nothing: the launch,
#         the redirect, or the interpreter failed
#   rc2 = INDETERMINATE — the marker could not be READ, the liveness probe
#         failed, or the bound elapsed with the pid still alive and nothing
#         recorded. NOT a failed launch: the caller must leave the cooldown
#         unstamped and say which of the three it is.
#
# The loop has exactly FIVE exits, and none of them may report a non-start off a
# sample older than its own decision:
#
#   1. the poll read says started               -> rc0, straight off a fresh read
#   2. the poll read says unreadable            -> rc2, straight off a fresh read
#   3. the pid left the process table           -> _tw_decide_not_started ... 1
#   4. the liveness probe itself failed         -> _tw_decide_not_started ... 2
#   5. the bound elapsed, pid still alive       -> _tw_decide_not_started ... 2
#
# 1 and 2 need no re-read because the read they act on IS the decision. 3, 4 and
# 5 all re-read through the one helper, so a start recorded while that last probe
# was running still wins.
#
# The rc1/rc2 reason lands in TW_START_REASON. Bash-3.2 safe.
TW_START_REASON=""
_await_tw_reclaim_start() { # _await_tw_reclaim_start <pid> <marker>
  local _pid="$1" _marker="$2" _mrc _deadline=$(( SECONDS + TW_RECLAIM_START_WAIT_SECONDS ))
  TW_START_REASON=""
  while :; do
    _tw_started_by "$_marker" "$_pid"; _mrc=$?
    [[ "$_mrc" -eq 0 ]] && return 0
    if [[ "$_mrc" -ne 1 ]]; then _tw_unreadable_marker_reason "$_marker"; return 2; fi
    # `ps` never decides that the reclaim IS running — only the marker does — so
    # a recycled pid can no longer fake an acknowledgement the way it could for
    # the command-line match this replaced. rc1 (no such process) is the single
    # answer ps decides here and it is unambiguous; rc>1 means ps itself could
    # not run, which is INDETERMINATE and never a confirmed exit (round-20).
    capture_cmd ps -p "$_pid" -o pid=
    if [[ "$CAP_RC" -eq 1 ]]; then
      TW_START_REASON="pid=${_pid} left the process table without recording a start in ${_marker}"
      _tw_decide_not_started "$_marker" "$_pid" 1
      return $?
    fi
    if [[ "$CAP_RC" -ne 0 ]]; then
      TW_START_REASON="the liveness probe for pid=${_pid} FAILED rc=${CAP_RC}: $(printf '%s' "${CAP_ERR:-<no stderr>}" | tr '\n' ' ')"
      _tw_decide_not_started "$_marker" "$_pid" 2
      return $?
    fi
    [[ "$SECONDS" -ge "$_deadline" ]] && break
    sleep 1
  done
  TW_START_REASON="pid=${_pid} is still running but recorded no start in ${_marker} within ${TW_RECLAIM_START_WAIT_SECONDS}s"
  _tw_decide_not_started "$_marker" "$_pid" 2
  return $?
}

# Auto-reclaim BEFORE the alert threshold: the kernel TIME_WAIT reaper wedges
# under backlog (frozen corpses never timer-expire), but loopback corpses die
# to a root-free 4-tuple SYN strike (tw-assassin.py — validated: fresh corpse
# killed on attempt 1; live connections unstrikeable since their port bind
# fails). Fires early (headroom <6000) so exhaustion never reaches the
# EADDRNOTAVAIL cliff; 10-min cooldown; background so the tick never blocks.
# External-endpoint corpses are unreclaimable without reboot — alert covers those.
# The reclaim helper ships in the SAME scripts/ dir as this heartbeat (the
# `scripts` template group installs reclaim-loopback-timewait.py next to
# ci-heartbeat.sh) — NOT in the host-local state dir, which neither the
# installer nor the template group populates. Pointing ASSASSIN at $HB_DIR
# silently skipped this self-heal on every fresh consumer.
ASSASSIN="$SCRIPT_DIR/reclaim-loopback-timewait.py"
assassin_stamp="$HB_DIR/.tw-assassin.last"
