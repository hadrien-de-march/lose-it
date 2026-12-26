#!/usr/bin/env bash
# Opt-in root watchdog for the macOS file-events daemon (fseventsd): it restarts the daemon when its memory stays
# above a threshold, so no person has to run `sudo killall fseventsd` by hand. Install / uninstall / status / render,
# plus the daemon's own action (tick).
#
# Why this exists: fseventsd runs as root and, on a busy CI and agent host, can grow without bound. The reference
# consumer measured 64 GiB (19 GiB resident, the rest compressed) on 2026-11-14, which stopped every research job and
# gated test on that host for three hours until the operator restarted the daemon. No session can signal a root
# process. hstack reads the daemon's size (`ci_host_probe.py`, `compute_pool/memory_pressure.py`); this unit acts on it.
# launchd restarts fseventsd at once; its clients are told to rescan.
#
# What the daemon does, once a minute (tick):
#   1. finds the ONE process named fseventsd, owned by root, whose executable is the system's fseventsd; anything
#      else is unreadable and is never signalled;
#   2. reads its memory FOOTPRINT with `top -stats mem` (the resident size from `ps` under-reads it: 19 GiB for 64);
#   3. restarts it (SIGTERM) only when the footprint is above the threshold on TWO CONSECUTIVE ticks;
#   4. never restarts more than once per cooldown (default one hour): a trigger inside the cooldown writes an ALARM
#      line instead, because a daemon that refills that fast, or survived SIGTERM, needs a person;
#   5. an unreadable footprint is logged (SKIP_UNREADABLE) and skipped, never a restart, and breaks the streak;
#   6. logs the footprint before and after each restart, one line per action (RESTART, RESTART_FAILED, OVER_ONCE,
#      ALARM, SKIP_UNREADABLE) to the log file below. A quiet tick writes nothing, so the log alone does not show the
#      watchdog is alive: `bash mac-fseventsd-watchdog.sh status` and `launchctl print system/<label>` do.
#
# Knobs (baked into the LaunchDaemon plist at install time; the root daemon reads nothing from its environment):
#   --threshold-gib N / FSEVENTSD_WATCHDOG_GIB      footprint bound in GiB (default 4), `.hstack.yaml` host.fseventsd_watchdog_gib
#   --cooldown-secs N / FSEVENTSD_WATCHDOG_COOLDOWN_SECS   minimum seconds between restarts (default 3600),
#                                                   `.hstack.yaml` host.fseventsd_watchdog_cooldown_secs
#   `python3 -m hstack.host_knobs` prints both knobs from the repo's .hstack.yaml as VAR=value lines.
#
# The LaunchDaemon runs a ROOT-OWNED COPY of this script (in /Library/PrivilegedHelperTools), never a file a user can
# edit; `install` refuses when the folders it writes into are not root's or are writable by anyone else.
#
# Usage:
#   sudo bash scripts/mac-fseventsd-watchdog.sh install [--threshold-gib N] [--cooldown-secs N]   # operator only
#   sudo bash scripts/mac-fseventsd-watchdog.sh uninstall
#   bash scripts/mac-fseventsd-watchdog.sh status                 # no root: installed? loaded? footprint, last log line
#   bash scripts/mac-fseventsd-watchdog.sh render [--threshold-gib N] [--cooldown-secs N]   # print the plist, no root
#   bash scripts/mac-fseventsd-watchdog.sh tick [--dry-run] [--threshold-gib N] [--cooldown-secs N]
#   bash scripts/mac-fseventsd-watchdog.sh parse-mem <top's MEM cell, e.g. 3360K or 64G+>

set -euo pipefail

LABEL="com.hstack.fseventsd-watchdog"
INSTALL_DIR="/Library/PrivilegedHelperTools"
INSTALLED_SCRIPT="${INSTALL_DIR}/${LABEL}.sh"
FSEVENTSD_PATH="/System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/FSEvents.framework/Versions/A/Support/fseventsd"
DEFAULT_THRESHOLD_GIB=4   # the reference consumer's measured bound: ~7 GiB/day growth, so a restart every ~half day
DEFAULT_COOLDOWN_SECS=3600
TICK_SECS=60

# The installed copy pins every path and binary. Any other copy may be pointed at stand-in binaries (FSW_*), which is
# how the tests run it on any machine and under any user.
if [ "${BASH_SOURCE[0]}" = "${INSTALLED_SCRIPT}" ]; then
  TOP_BIN="/usr/bin/top"; PGREP_BIN="/usr/bin/pgrep"; PS_BIN="/bin/ps"; KILL_BIN="/bin/kill"
  LAUNCHCTL_BIN="/bin/launchctl"; CHOWN_BIN="/usr/sbin/chown"; UNAME_BIN="/usr/bin/uname"; LOG_TAIL_BIN="/usr/bin/tail"
  STAT_BIN="/usr/bin/stat"
  STATE_DIR="/var/db/hstack-fseventsd-watchdog"; LOG_FILE="/var/log/hstack-fseventsd-watchdog.log"
  PLIST_DIR="/Library/LaunchDaemons"; SETTLE_SECS=10; NOW_OVERRIDE=""; RUN_UID="${EUID}"; ROOT_UID=0
  THRESHOLD_GIB="${DEFAULT_THRESHOLD_GIB}"; COOLDOWN_SECS="${DEFAULT_COOLDOWN_SECS}"
else
  TOP_BIN="${FSW_TOP_BIN:-/usr/bin/top}"; PGREP_BIN="${FSW_PGREP_BIN:-/usr/bin/pgrep}"; PS_BIN="${FSW_PS_BIN:-/bin/ps}"
  KILL_BIN="${FSW_KILL_BIN:-/bin/kill}"; LAUNCHCTL_BIN="${FSW_LAUNCHCTL_BIN:-/bin/launchctl}"
  CHOWN_BIN="${FSW_CHOWN_BIN:-/usr/sbin/chown}"; UNAME_BIN="${FSW_UNAME_BIN:-/usr/bin/uname}"
  LOG_TAIL_BIN="${FSW_LOG_TAIL_BIN:-/usr/bin/tail}"
  STAT_BIN="${FSW_STAT_BIN:-/usr/bin/stat}"
  STATE_DIR="${FSW_STATE_DIR:-/var/db/hstack-fseventsd-watchdog}"; LOG_FILE="${FSW_LOG:-/var/log/hstack-fseventsd-watchdog.log}"
  INSTALL_DIR="${FSW_INSTALL_DIR:-${INSTALL_DIR}}"; INSTALLED_SCRIPT="${INSTALL_DIR}/${LABEL}.sh"
  PLIST_DIR="${FSW_PLIST_DIR:-/Library/LaunchDaemons}"; SETTLE_SECS="${FSW_SETTLE_SECS:-10}"; NOW_OVERRIDE="${FSW_NOW:-}"
  RUN_UID="${FSW_EUID:-${EUID}}"; ROOT_UID="${FSW_ROOT_UID:-0}"
  THRESHOLD_GIB="${FSEVENTSD_WATCHDOG_GIB:-${DEFAULT_THRESHOLD_GIB}}"
  COOLDOWN_SECS="${FSEVENTSD_WATCHDOG_COOLDOWN_SECS:-${DEFAULT_COOLDOWN_SECS}}"
fi
PLIST_PATH="${PLIST_DIR}/${LABEL}.plist"
LAUNCHD_TARGET="system/${LABEL}"
DRY_RUN=0
PID=""; STARTED=""; RSS_BYTES=""; READ_ERR=""

refuse() {
  echo "mac-fseventsd-watchdog REFUSED: $1" >&2
  exit 2
}

now_epoch() {
  if [ -n "${NOW_OVERRIDE}" ]; then echo "${NOW_OVERRIDE}"; else /bin/date +%s; fi
}

log_line() {   # one line per action, UTC time first
  mkdir -p "$(dirname "${LOG_FILE}")"
  local text="$*" newline=$'\n'   # a command's multi-line output stays on the one line
  echo "$(/bin/date -u +%Y-%m-%dT%H:%M:%SZ) ${text//${newline}/ }" >> "${LOG_FILE}"
}

parse_mem() {   # top's MEM cell (3360K, 512M, 64G, 19G+, 0B, 1024) as bytes
  local raw="$1" mult
  [[ "${raw}" =~ ^([0-9]+)([BKMGT]?)[+-]?$ ]] || refuse "cannot read a memory size from top's cell '${raw}'"
  case "${BASH_REMATCH[2]}" in
    '' | B) mult=1 ;;
    K) mult=1024 ;;
    M) mult=$((1024 * 1024)) ;;
    G) mult=$((1024 * 1024 * 1024)) ;;
    T) mult=$((1024 * 1024 * 1024 * 1024)) ;;
  esac
  echo $((BASH_REMATCH[1] * mult))
}

parse_options() {   # --threshold-gib N, --cooldown-secs N, --dry-run (tick only: checked by the caller)
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --threshold-gib) [ "$#" -ge 2 ] || refuse "--threshold-gib needs a value"; THRESHOLD_GIB="$2"; shift 2 ;;
      --cooldown-secs) [ "$#" -ge 2 ] || refuse "--cooldown-secs needs a value"; COOLDOWN_SECS="$2"; shift 2 ;;
      --dry-run) DRY_RUN=1; shift ;;
      *) refuse "unknown option '$1'" ;;
    esac
  done
  [[ "${THRESHOLD_GIB}" =~ ^[0-9]+$ ]] && [ "${THRESHOLD_GIB}" -ge 1 ] \
    || refuse "threshold '${THRESHOLD_GIB}' GiB is not a whole number >= 1 (knob host.fseventsd_watchdog_gib)"
  [[ "${COOLDOWN_SECS}" =~ ^[0-9]+$ ]] && [ "${COOLDOWN_SECS}" -ge 60 ] \
    || refuse "cooldown '${COOLDOWN_SECS}' s is not a whole number >= 60 (knob host.fseventsd_watchdog_cooldown_secs)"
}

read_footprint() {   # <pid>: sets RSS_BYTES from top's MEM column; else READ_ERR and return 1
  local raw
  if ! raw="$("${TOP_BIN}" -l 1 -pid "$1" -stats mem 2>&1)"; then READ_ERR="top failed for pid $1: ${raw}"; return 1; fi
  raw="$(echo "${raw}" | /usr/bin/tail -1 | /usr/bin/tr -d '[:space:]')"
  if ! RSS_BYTES="$(parse_mem "${raw}" 2>&1)"; then READ_ERR="top's memory cell '${raw}' is unreadable"; return 1; fi
}

read_start() {   # <pid>: sets STARTED, the start time ps prints; else READ_ERR and return 1
  if STARTED="$("${PS_BIN}" -o lstart= -p "$1" 2>&1)" && [ -n "${STARTED}" ]; then return 0; fi
  READ_ERR="ps could not read when pid $1 started: ${STARTED:-no answer}"; return 1
}

identify() {   # sets PID and STARTED (its start time) for the one root system fseventsd; else READ_ERR and return 1
  local pids owner
  local rc=0
  pids="$("${PGREP_BIN}" -x fseventsd 2>&1)" || rc=$?
  if [ "${rc}" -eq 1 ] && [ -z "${pids}" ]; then READ_ERR="no process named fseventsd"; return 1; fi
  if [ "${rc}" -ne 0 ]; then READ_ERR="pgrep failed (exit ${rc}): ${pids}"; return 1; fi
  if [ "$(echo "${pids}" | /usr/bin/wc -l | /usr/bin/tr -d ' ')" -ne 1 ]; then
    READ_ERR="expected exactly one fseventsd, found: ${pids//$'\n'/ }"; return 1
  fi
  if ! owner="$("${PS_BIN}" -o uid=,comm= -p "${pids}" 2>&1)"; then READ_ERR="ps could not read pid ${pids}: ${owner}"; return 1; fi
  owner="$(echo "${owner}" | /usr/bin/sed 's/^ *//')"
  if [ "${owner}" != "0 ${FSEVENTSD_PATH}" ]; then READ_ERR="pid ${pids} is '${owner}', not root's system fseventsd"; return 1; fi
  read_start "${pids}" || return 1
  PID="${pids}"
}

sample() {   # identify, then RSS_BYTES; else READ_ERR and return 1
  identify && read_footprint "${PID}"
}

seconds_since_last() {   # seconds since the last SIGTERM, or "none"
  local f="${STATE_DIR}/last_restart" last
  if [ ! -f "${f}" ]; then echo "none"; return 0; fi
  last="$(cat "${f}")"
  [[ "${last}" =~ ^[0-9]+$ ]] || refuse "${f} holds '${last}', not an epoch time"
  echo $(( $(now_epoch) - last ))
}

wait_for_replacement() {   # <old pid> <its start time>: sets PID/STARTED of the replacement, else READ_ERR (return 1)
  # A number can be given out again, so the same pid with another start time is another process.
  local old="$1" old_started="$2" waited=0
  while :; do
    if identify; then
      if [ "${PID}" != "${old}" ] || [ "${STARTED}" != "${old_started}" ]; then return 0; fi
      READ_ERR="pid ${old} is still running (started ${old_started})"
    fi
    if [ "${waited}" -ge "${SETTLE_SECS}" ]; then return 1; fi
    sleep 1; waited=$((waited + 1))
  done
}

restart_daemon() {   # <pid> <rss before> <reason>: SIGTERM, record the time, then prove a replacement runs
  local old="$1" before="$2" why="$3" old_started="${STARTED}" after
  "${KILL_BIN}" -TERM "${old}" || refuse "could not send SIGTERM to pid ${old} (${why})"
  mkdir -p "${STATE_DIR}"
  now_epoch > "${STATE_DIR}/last_restart"
  rm -f "${STATE_DIR}/over_streak"
  if wait_for_replacement "${old}" "${old_started}"; then
    # The new process proves the restart. Its footprint is only reported, so one that cannot be read is said, not failed.
    if read_footprint "${PID}"; then after="${RSS_BYTES}"; else after="unreadable (${READ_ERR})"; fi
    log_line "RESTART pid=${old} rss_before_bytes=${before} new_pid=${PID} rss_after_bytes=${after} reason=${why}"
    return 0
  fi
  log_line "RESTART_FAILED pid=${old} rss_before_bytes=${before} observed=${READ_ERR} reason=${why}"
  refuse "SIGTERM was sent to pid ${old} but no replacement fseventsd is proven after ${SETTLE_SECS} s: ${READ_ERR}"
}

act_on_overage() {   # the footprint is above the threshold: first read arms, second read restarts (cooldown permitting)
  local why="footprint ${RSS_BYTES} bytes is above the threshold ${THRESHOLD_GIB} GiB" since
  if [ ! -f "${STATE_DIR}/over_streak" ]; then
    [ "${DRY_RUN}" -eq 1 ] && { echo "pid=${PID} over once: ${why}"; return 0; }
    mkdir -p "${STATE_DIR}"; echo 1 > "${STATE_DIR}/over_streak"
    log_line "OVER_ONCE pid=${PID} rss_bytes=${RSS_BYTES} threshold_gib=${THRESHOLD_GIB} (restart only if the next read is also above)"
    return 0
  fi
  since="$(seconds_since_last)" || return $?
  if [ "${since}" != "none" ] && [ "${since}" -lt "${COOLDOWN_SECS}" ]; then
    [ "${DRY_RUN}" -eq 1 ] && { echo "pid=${PID} alarm: ${why}, last restart ${since} s ago"; return 0; }
    log_line "ALARM pid=${PID} rss_bytes=${RSS_BYTES} reason=${why}, but the last restart was ${since} s ago (cooldown ${COOLDOWN_SECS} s): a person must look"
    return 0
  fi
  [ "${DRY_RUN}" -eq 1 ] && { echo "pid=${PID} restart: ${why}"; return 0; }
  restart_daemon "${PID}" "${RSS_BYTES}" "${why}"
}

tick() {   # one evaluation; --dry-run only prints the decision and writes nothing
  parse_options "$@"
  if ! sample; then
    if [ "${DRY_RUN}" -eq 1 ]; then echo "unreadable: ${READ_ERR}" >&2; return 3; fi
    rm -f "${STATE_DIR}/over_streak"
    log_line "SKIP_UNREADABLE ${READ_ERR} (no restart)"
    return 3
  fi
  if [ "${RSS_BYTES}" -le $((THRESHOLD_GIB * 1024 * 1024 * 1024)) ]; then
    [ "${DRY_RUN}" -eq 1 ] && echo "pid=${PID} none: footprint ${RSS_BYTES} bytes is within ${THRESHOLD_GIB} GiB" || rm -f "${STATE_DIR}/over_streak"
    return 0
  fi
  act_on_overage
}

render() {   # the LaunchDaemon's plist. Interactive: a job without a ProcessType is starved exactly when the host is loaded.
  cat <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string><string>${INSTALLED_SCRIPT}</string><string>tick</string>
    <string>--threshold-gib</string><string>${THRESHOLD_GIB}</string>
    <string>--cooldown-secs</string><string>${COOLDOWN_SECS}</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>${TICK_SECS}</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardErrorPath</key><string>${LOG_FILE}</string>
</dict>
</plist>
PLIST
}

require_root() {   # macOS and root, or a refusal
  [ "$("${UNAME_BIN}" -s)" = "Darwin" ] || refuse "$1 is for macOS (launchd); this host is $("${UNAME_BIN}" -s)"
  [ "${RUN_UID}" -eq "${ROOT_UID}" ] || refuse "$1 needs root: run 'sudo bash scripts/mac-fseventsd-watchdog.sh $1'"
}

stat_number() {   # <GNU format> <BSD format> <path>: the number stat prints, or a refusal naming what each form printed
  local gnu_format="$1" bsd_format="$2" path="$3" gnu="" bsd=""
  # GNU `stat -c` first, BSD `stat -f` second. On GNU `-f` asks for FILE-SYSTEM status, so the BSD form fails or prints
  # a non-number there; on BSD `-c` is an illegal option. Each answer must be a decimal, else the folder is not trusted.
  if gnu="$("${STAT_BIN}" -c "${gnu_format}" "${path}" 2>&1)" && [[ "${gnu}" =~ ^[0-9]+$ ]]; then printf '%s' "${gnu}"; return 0; fi
  if bsd="$("${STAT_BIN}" -f "${bsd_format}" "${path}" 2>&1)" && [[ "${bsd}" =~ ^[0-9]+$ ]]; then printf '%s' "${bsd}"; return 0; fi
  refuse "cannot read ${path} with ${STAT_BIN}: -c ${gnu_format} gave '${gnu}', -f ${bsd_format} gave '${bsd}'"
}

require_root_only_dir() {   # a folder the root daemon's files live in: root's, and writable by nobody else
  local dir="$1" owner mode
  [ -d "${dir}" ] || refuse "${dir} is not a folder"
  owner="$(stat_number '%u' '%u' "${dir}")"; mode="$(stat_number '%a' '%Lp' "${dir}")"
  [ "${owner}" = "${ROOT_UID}" ] || refuse "${dir} is owned by uid ${owner}, not root: a root daemon's file cannot live there"
  [ $(( 8#${mode} & 8#022 )) -eq 0 ] || refuse "${dir} has mode ${mode}: writable by group or others"
}

is_loaded() {   # loaded (0), confirmed absent (1), or a refusal naming launchctl's own failure
  local out
  if out="$("${LAUNCHCTL_BIN}" print "${LAUNCHD_TARGET}" 2>&1)"; then return 0; fi
  case "${out}" in
    *"Could not find service"*) return 1 ;;
    *) refuse "launchctl print ${LAUNCHD_TARGET} failed, so whether the job is loaded is unknown: ${out}" ;;
  esac
}

install_daemon() {
  require_root install
  parse_options "$@"
  require_root_only_dir "${INSTALL_DIR}"
  require_root_only_dir "${PLIST_DIR}"
  mkdir -p "${STATE_DIR}"
  "${CHOWN_BIN}" root:wheel "${STATE_DIR}"; chmod 755 "${STATE_DIR}"
  cp "${BASH_SOURCE[0]}" "${INSTALLED_SCRIPT}"; "${CHOWN_BIN}" root:wheel "${INSTALLED_SCRIPT}"; chmod 755 "${INSTALLED_SCRIPT}"
  render > "${PLIST_PATH}"; "${CHOWN_BIN}" root:wheel "${PLIST_PATH}"; chmod 644 "${PLIST_PATH}"
  if is_loaded; then "${LAUNCHCTL_BIN}" bootout "${LAUNCHD_TARGET}"; fi
  "${LAUNCHCTL_BIN}" bootstrap system "${PLIST_PATH}"
  log_line "INSTALLED ${LABEL} threshold_gib=${THRESHOLD_GIB} cooldown_secs=${COOLDOWN_SECS} script=${INSTALLED_SCRIPT}"
  echo "installed=${PLIST_PATH} threshold_gib=${THRESHOLD_GIB} cooldown_secs=${COOLDOWN_SECS} log=${LOG_FILE}"
}

uninstall_daemon() {
  require_root uninstall
  if is_loaded; then "${LAUNCHCTL_BIN}" bootout "${LAUNCHD_TARGET}"; fi
  rm -f "${PLIST_PATH}" "${INSTALLED_SCRIPT}"
  log_line "UNINSTALLED ${LABEL}"
  echo "removed=${PLIST_PATH}; the log ${LOG_FILE} is kept"
}

installed_knob() {   # <option>: the value the installed plist passes to tick, or a refusal
  local value
  value="$(/usr/bin/sed -n "s|.*<string>$1</string><string>\([0-9]*\)</string>.*|\1|p" "${PLIST_PATH}" | /usr/bin/head -1)"
  [ -n "${value}" ] || refuse "${PLIST_PATH} carries no $1 value: reinstall it"
  echo "${value}"
}

status() {   # plist, launchd, the decision now, the last log line; non-zero when it cannot decide
  local now last rc=0
  # With no option given, judge by the knobs the INSTALLED daemon runs with, not this copy's defaults.
  if [ "$#" -eq 0 ] && [ -f "${PLIST_PATH}" ]; then
    set -- --threshold-gib "$(installed_knob --threshold-gib)" --cooldown-secs "$(installed_knob --cooldown-secs)"
  fi
  if [ -f "${PLIST_PATH}" ]; then echo "plist: ${PLIST_PATH}"; else echo "plist: NOT INSTALLED (${PLIST_PATH})"; fi
  if is_loaded; then echo "launchd: ${LAUNCHD_TARGET} loaded"; else echo "launchd: ${LAUNCHD_TARGET} NOT LOADED"; fi
  now="$(tick --dry-run "$@" 2>&1)" || rc=$?
  echo "now: ${now}"
  if [ ! -f "${LOG_FILE}" ]; then
    echo "last log line: none (${LOG_FILE} does not exist)"
  elif last="$("${LOG_TAIL_BIN}" -1 "${LOG_FILE}" 2>&1)"; then
    echo "last log line: ${last}"
  else
    echo "last log line: UNREADABLE ${LOG_FILE}: ${last}"; [ "${rc}" -ne 0 ] || rc=1
  fi
  return "${rc}"
}

main() {
  local cmd="${1:-}"
  [ -n "${cmd}" ] || refuse "usage: install | uninstall | status | render | tick [--dry-run] | parse-mem <cell>"
  shift
  case "${cmd}" in
    install) install_daemon "$@" ;;
    uninstall) uninstall_daemon ;;
    status) status "$@" ;;
    render) parse_options "$@"; render ;;
    tick) tick "$@" ;;
    parse-mem) [ "$#" -eq 1 ] || refuse "parse-mem takes one argument; got $#"; parse_mem "$1" ;;
    *) refuse "unknown command '${cmd}'" ;;
  esac
}

main "$@"
