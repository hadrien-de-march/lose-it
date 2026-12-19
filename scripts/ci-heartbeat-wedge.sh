# shellcheck shell=bash
# ci-heartbeat.sh, part 4a: section 8: what the heartbeat must PROVE before it stops a Colima VM.
# Sourced by ci-heartbeat.sh at top level, before ci-heartbeat-colima.sh, so it runs in that script's shell: same
# variables, options and traps. Not executable on its own. It only defines the gates and functions; the decision
# itself runs at the top of ci-heartbeat-restart.sh.
#
# Measured 2026-10-30 on a consumer host: a heartbeat stopped a healthy VZ VM, up for 27713 s, at load 132. At load
# 60-180 `docker info`, `colima status` and the socket probe all time out on a healthy VM, ticks run 70-180 s apart,
# boots were killed at 480-540 s, and a settled hostagent writes `Time sync` to its log every 10 s. So a kill of a VM
# that Lima calls alive (the proven route) needs ALL of:
#   1. `docker info`, `colima status` AND a direct /_ping on the socket (curl's own 60 s limit) all failing on
#      COLIMA_WEDGE_MIN_TICKS ticks in a row spanning at least COLIMA_WEDGE_MIN_SECS. Any answer clears the count. The
#      tick count stops two failed ticks either side of a long sleep from reading as an outage; the span stops a
#      burst of quick ticks from reading as one.
#   2. Every limactl and `colima start` wrapper older than COLIMA_BOOT_GRACE_SECS, however slow the host is. Every
#      Colima cleanup of this heartbeat uses the same grace.
#   3. The hostagent log silent for COLIMA_HA_LOG_SILENT_SECS, until the streak reaches COLIMA_HA_LOG_VETO_MAX_SECS:
#      a hung guest beside a live hostagent can keep writing it, and a veto without an end would bring back the 3 h
#      outage of 2026-07-07.
# Each gate is a <PREFIX>_COLIMA_* override (PREFIX = repo.env_var_prefix), bounded on both sides.

# Set COLIMA_<name> from <PREFIX>_COLIMA_<name>, else <default>. Canonical decimal: bash reads a leading-zero literal
# as OCTAL in (( )), and the digit bound stops a long value wrapping at 64 bits into the window.
_colima_wedge_knob() { # <name> <default> <min> <max>
  local var="${HOST_CI_ENV_PREFIX}_COLIMA_$1" raw dec
  raw="${!var:-$2}"
  dec="$raw"
  while [[ "${#dec}" -gt 1 && "$dec" == 0* ]]; do dec="${dec#0}"; done
  if ! [[ "$raw" =~ ^[0-9]+$ && "${#dec}" -le 5 ]] || (( dec < $3 || dec > $4 )); then
    problems+=("Colima wedge proof: ${var}='${raw}' is not an integer in [$3,$4]; using the $2 default")
    dec="$2"
  fi
  printf -v "COLIMA_$1" '%s' "$dec"
}
_colima_wedge_knob WEDGE_MIN_TICKS 10 3 60          # the hstack#3770 count, kept: the strictest of the two fleets
_colima_wedge_knob WEDGE_MIN_SECS 600 300 7200      # 2026-10-30 consumer brief: ten minutes of failure
_colima_wedge_knob BOOT_GRACE_SECS 900 300 3600     # boots were killed at 480-540 s on 2026-10-30
_colima_wedge_knob HA_LOG_SILENT_SECS 300 60 1800   # the hstack#3720 gate
_colima_wedge_knob HA_LOG_VETO_MAX_SECS 1800 600 14400  # longer than any healthy boot measured
COLIMA_PING_MAX_SECS=60

colima_wedge_streak="$HB_DIR/.colima-wedge-streak"
colima_wedge_proven=0
colima_wedge_kill_ok=0
colima_streak_ticks=0
colima_streak_secs=0
# 1 when the hostagent log exists but its age cannot be read (ci-heartbeat-restart.sh): the proven route then holds its
# veto, as for a log written just now, until COLIMA_HA_LOG_VETO_MAX_SECS (hstack#4333, QTP's rule).
ha_log_age_unreadable=0

# The mtime of <file> in epoch seconds on stdout, rc 0; rc 1 with what each form printed. GNU `stat -c %Y` first, BSD
# `stat -f %m` second: on GNU `-f` means FILE-SYSTEM status, so `stat -f %m` exits 0 there with a non-number, which is
# how a Linux host read a hostagent log written 5 s ago as unreadable (hstack#4333). Each form must print a decimal.
_colima_file_mtime() { # <file>
  local gnu="" bsd=""
  if gnu="$(stat -c %Y "$1" 2>&1)" && [[ "$gnu" =~ ^[0-9]+$ ]]; then printf '%s' "$gnu"; return 0; fi
  if bsd="$(stat -f %m "$1" 2>&1)" && [[ "$bsd" =~ ^[0-9]+$ ]]; then printf '%s' "$bsd"; return 0; fi
  printf "stat -c %%Y gave '%s', stat -f %%m gave '%s'" "$gnu" "$bsd"
  return 1
}

# Forget the streak: any answer, a probe that proves nothing, and a restart, which gives the new boot its own clock.
_colima_streak_clear() {
  local err
  colima_streak_ticks=0
  colima_streak_secs=0
  err="$(rm -f "$colima_wedge_streak" 2>&1)" || problems+=("Colima wedge proof: could not clear ${colima_wedge_streak}: ${err}")
}

# A streak whose first failed tick is older than this is a stale file, not an outage: every gate closes well before.
COLIMA_WEDGE_STREAK_HORIZON_SECS=604800

# Print <field> as canonical decimal when it is a plain decimal of at most <digits> significant digits; rc 1 otherwise.
# The check is on the STRING, before any arithmetic: in (( )) a longer value wraps at 64 bits into a valid-looking
# epoch, and a leading zero reads as octal.
_colima_decimal_field() { # <field> <digits>
  local value="${1#"${1%%[!0]*}"}"
  [[ "$1" =~ ^[0-9]+$ ]] || return 1
  value="${value:-0}"
  (( ${#value} <= $2 )) || return 1
  printf '%s' "$value"
}

# The stored `<first_epoch> <ticks>` ($1 $2) as canonical decimals when it can continue the streak at now ($3): rc 0
# with `first ticks` on stdout, rc 1 with the bad field named. Every comparison runs on fields already bounded.
_colima_streak_parse() { # <raw_first> <raw_ticks> <now>
  local first ticks
  if ! first="$(_colima_decimal_field "$1" 11)"; then
    printf "first_epoch '%s' is not a decimal of at most 11 digits" "$1"
  elif ! ticks="$(_colima_decimal_field "$2" 6)"; then
    printf "ticks '%s' is not a decimal of at most 6 digits" "$2"
  elif (( first > $3 )); then
    printf 'first_epoch %s is after now %s' "$first" "$3"
  elif (( $3 - first > COLIMA_WEDGE_STREAK_HORIZON_SECS )); then
    printf 'first_epoch %s is more than %ss before now %s' "$first" "$COLIMA_WEDGE_STREAK_HORIZON_SECS" "$3"
  else
    printf '%s %s' "$first" "$ticks"
    return 0
  fi
  return 1
}

# Count one tick on which every probe failed, at <now> (a canonical epoch). The file holds `<first_epoch> <ticks>`;
# anything else, a legacy bare count or an overflowing field included, restarts the count from this tick (one tick,
# zero seconds), the direction that cannot kill. rc 1 when the count could not be stored: the counters are then zeroed,
# so a count that cannot accumulate never reads as progress and the caller leaves the proof unset.
_colima_streak_record() { # <now>
  local raw_first="" raw_ticks="" first="" ticks=0 fields err
  if [[ -e "$colima_wedge_streak" ]]; then
    read -r raw_first raw_ticks < "$colima_wedge_streak"
    if fields="$(_colima_streak_parse "$raw_first" "$raw_ticks" "$1")"; then
      read -r first ticks <<<"$fields"
    else
      problems+=("Colima wedge proof: ${colima_wedge_streak}: ${fields}; counting from this tick")
    fi
  fi
  [[ -n "$first" ]] || { first="$1"; ticks=0; }
  colima_streak_ticks=$(( ticks + 1 ))
  colima_streak_secs=$(( $1 - first ))
  if ! err="$( { printf '%s %s\n' "$first" "$colima_streak_ticks" > "$colima_wedge_streak"; } 2>&1 )"; then
    colima_streak_ticks=0
    colima_streak_secs=0
    problems+=("Colima wedge proof: cannot write ${colima_wedge_streak} (${err}); the proof cannot accumulate, so a stuck VM is not restarted")
    return 1
  fi
}

# The direct check of dockerd behind the socket. curl's own limit is the bound that counts: a refusal (7), its own
# timeout (28), a dropped connection (52, 55, 56) or a wrong answer is evidence. The outer bound only catches a host
# too stalled to end curl (142), which, like a curl that could not run, says nothing about the VM. Sets
# colima_ping_verdict to answered, evidence or unprovable.
_colima_socket_ping() {
  local sock="${COLIMA_HOME:-$HOME/.colima}/default/docker.sock"
  capture_cmd with_timeout "$(( COLIMA_PING_MAX_SECS + 15 ))" curl -sS --max-time "$COLIMA_PING_MAX_SECS" \
    --unix-socket "$sock" http://localhost/_ping
  if [[ "$CAP_RC" -eq 0 && "$CAP_OUT" == OK ]]; then
    colima_ping_verdict=answered
  elif [[ " 0 7 28 52 55 56 " == *" $CAP_RC "* ]]; then
    colima_ping_verdict=evidence
  else
    colima_ping_verdict=unprovable
    problems+=("Colima wedge proof: the socket probe could not give an answer (curl rc=${CAP_RC}, '${CAP_ERR:-<no stderr>}') on ${sock}; that says nothing about the VM, so the count starts again")
  fi
}

# Gate 1: sets colima_wedge_proven. Runs every tick so the count survives in its file.
_colima_wedge_proof() {
  local now
  colima_wedge_proven=0
  if [[ "$docker_ok" -eq 1 || "$colima_running" -eq 1 ]]; then _colima_streak_clear; return 0; fi
  if ! now="$(_now_epoch_checked)" || ! now="$(_colima_decimal_field "$now" 11)"; then
    problems+=("Colima wedge proof: the clock gave no bounded epoch (${now}); this tick does not count")
    _colima_streak_clear
    return 0
  fi
  _colima_socket_ping
  [[ "$colima_ping_verdict" == evidence ]] || { _colima_streak_clear; return 0; }
  _colima_streak_record "$now" || return 0
  if (( colima_streak_ticks >= COLIMA_WEDGE_MIN_TICKS && colima_streak_secs >= COLIMA_WEDGE_MIN_SECS )); then
    colima_wedge_proven=1
  else
    problems+=("docker info, colima status and the socket all failed for ${colima_streak_ticks} tick(s) over ${colima_streak_secs}s; the wedged-Colima cleanup needs ${COLIMA_WEDGE_MIN_TICKS} ticks over ${COLIMA_WEDGE_MIN_SECS}s")
  fi
}

# Gates 2 and 3 on a proven wedge: sets colima_wedge_kill_ok, the only thing that opens the proven route.
# Reads youngest_lima_age (ci-heartbeat-colima.sh), ha_log_quiet and ha_log_age_unreadable (ci-heartbeat-restart.sh).
_colima_wedge_kill_gates() {
  colima_wedge_kill_ok=0
  [[ "$colima_wedge_proven" -eq 1 ]] || return 0
  if [[ -n "$lima_pids" ]] && (( youngest_lima_age <= COLIMA_BOOT_GRACE_SECS )); then
    problems+=("Colima wedge proven, restart declined: the youngest limactl/colima-start wrapper is ${youngest_lima_age}s old and a boot gets ${COLIMA_BOOT_GRACE_SECS}s")
  elif [[ "$ha_log_age_unreadable" -eq 1 ]] && (( colima_streak_secs < COLIMA_HA_LOG_VETO_MAX_SECS )); then
    problems+=("Colima wedge proven, restart declined: the hostagent log's age is unreadable, so it counts as written (streak ${colima_streak_secs}s); this veto ends at ${COLIMA_HA_LOG_VETO_MAX_SECS}s")
  elif [[ "$ha_log_quiet" -ne 1 ]] && (( colima_streak_secs < COLIMA_HA_LOG_VETO_MAX_SECS )); then
    problems+=("Colima wedge proven, restart declined: the hostagent log was written in the last ${COLIMA_HA_LOG_SILENT_SECS}s (streak ${colima_streak_secs}s); this veto ends at ${COLIMA_HA_LOG_VETO_MAX_SECS}s")
  else
    colima_wedge_kill_ok=1
  fi
}
