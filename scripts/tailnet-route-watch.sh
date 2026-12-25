#!/usr/bin/env bash
# tailnet-route-watch.sh: the macOS watchdog for Tailscale routes that leave the OS routing table.
#
# Why this exists (founders' decision, 2026-12-20): on a Mac the Tailscale network extension stayed connected
# (WantRunning true, peers answering `tailscale ping`), but its routes left the routing table: `route -n get
# 100.64.0.1` and `route -n get 100.100.100.100` answered the LAN interface (en0) instead of a utun interface. For
# hours every tailnet TCP flow and every MagicDNS name died silently (ssh and Screen Sharing between the Macs, room
# asks, release delivery over ssh). Re-applying the Tailscale config (accept-dns off, a few seconds, on) put the
# routes back on utun at once.
#
# Every tick: when Tailscale is set to run, each probe address must route through a utun interface. When one does
# not, the watchdog logs BROKEN, re-applies the config ONCE (never twice inside the cooldown), checks again, logs the
# outcome and alerts the configured room when something is left to do, or at the third repair in 24 h (founders'
# decision, 2026-12-23). Tailscale set NOT to run is a skip, never a repair; a route query that fails
# is UNKNOWN, never a repair either.
#
# Usage:
#   bash tailnet-route-watch.sh [tick]   # the launchd job: check and repair
#   bash tailnet-route-watch.sh check    # report only: prints OK, SKIP, BROKEN or UNKNOWN; never repairs
# Exit: 0 OK, SKIP or repaired; 1 broken, or a repair that failed; 2 unknown, or repaired with an unknown repair count;
# 3 repaired, but the alert was not sent.
#
# Knobs (environment; the launchd installer bakes them from `.hstack.yaml` `host:` through `hstack.host_knobs`):
#   TAILNET_WATCH_ALERT_ROOM      room the alerts go to (empty: no alert, logged loudly as `WARN no alert room`)
#   TAILNET_WATCH_ALERT_MEMBER    member the alerts are posted as (default tailnet-watch)
#   TAILNET_WATCH_COOLDOWN_SECS   least seconds between two repairs (default 600)
#   TAILNET_WATCH_SETTLE_SECS     seconds between accept-dns off and on; the re-check waits twice it (default 3)
#   TAILNET_WATCH_STATE_DIR       log, last-repair stamp and repair times (default $HOME/.hstack/logs)
#   TAILNET_WATCH_PROBES          addresses that must route through utun (default "100.64.0.1 100.100.100.100")
#   TAILNET_WATCH_TAILSCALE_BIN   the tailscale CLI (default: PATH, then TAILNET_WATCH_TAILSCALE_CANDIDATES)
#   TAILNET_WATCH_HSTACK_BIN      the hstack CLI that posts alerts (default $HOME/.local/bin/hstack, then PATH)
#   TAILNET_WATCH_NOW             epoch seconds standing in for `date +%s` (tests)
#
# Installer: install-tailnet-route-watch-launchd.sh. Guard test: tests/test_tailnet_route_watch.py
set -uo pipefail

STATE_DIR="${TAILNET_WATCH_STATE_DIR:-${HOME}/.hstack/logs}"
LOG="${STATE_DIR}/tailnet-route-watch.log"
STAMP="${STATE_DIR}/tailnet-route-watch.last-repair"
# The successful repairs of the last 24 h, one epoch time a line: only the third one is told to the founders.
REPAIRS="${STATE_DIR}/tailnet-route-watch.repairs"
QUIET_REPAIRS=3
COOLDOWN="${TAILNET_WATCH_COOLDOWN_SECS:-600}"
SETTLE="${TAILNET_WATCH_SETTLE_SECS:-3}"
PROBES="${TAILNET_WATCH_PROBES:-100.64.0.1 100.100.100.100}"
ALERT_ROOM="${TAILNET_WATCH_ALERT_ROOM:-}"
ALERT_MEMBER="${TAILNET_WATCH_ALERT_MEMBER:-tailnet-watch}"
TS_CANDIDATES="${TAILNET_WATCH_TAILSCALE_CANDIDATES:-/usr/local/bin/tailscale /opt/homebrew/bin/tailscale /Applications/Tailscale.app/Contents/MacOS/Tailscale}"
TS=""

paris_now() { TZ=Europe/Paris date '+%Y-%m-%d %H:%M:%S'; }
log() { printf '%s %s\n' "$(paris_now)" "$*" >> "${LOG}"; }
# Every tick that fails says why on stderr too, for whoever runs it by hand.
complain() { log "$1"; echo "tailnet-route-watch: $1" >&2; }
epoch_now() { printf '%s' "${TAILNET_WATCH_NOW:-$(date +%s)}"; }
host_name() { if command -v scutil >/dev/null; then scutil --get ComputerName; else hostname; fi; }
pause() { perl -e "select(undef,undef,undef,$1)"; }

find_tailscale() {
  local candidate
  if [ -n "${TAILNET_WATCH_TAILSCALE_BIN:-}" ]; then TS="${TAILNET_WATCH_TAILSCALE_BIN}"; return 0; fi
  TS="$(command -v tailscale)" && [ -n "${TS}" ] && return 0
  for candidate in ${TS_CANDIDATES}; do
    [ -x "${candidate}" ] && { TS="${candidate}"; return 0; }
  done
  return 1
}

# Prints the interface `route -n get` names for one address, `none` when the routing table holds no route to it.
# Returns 2, printing the reason, when the query itself failed: macOS `route` exits 0 on "not in table", so that
# message is the only empty answer that measures anything.
route_iface() {
  local out iface status=0
  out="$(route -n get "$1" 2>&1)" || status=$?
  iface="$(printf '%s\n' "${out}" | awk '/interface:/ {print $2}')"
  if [ "${status}" -eq 0 ] && [ -n "${iface}" ]; then printf '%s' "${iface}"; return 0; fi
  case "${status}:${out}" in 0:*"not in table"*) printf 'none'; return 0 ;; esac
  printf 'route query for %s failed (exit %s): %s' "$1" "${status}" "${out:-no output}"
  return 2
}

# 0, silent: every probe is on utun. 1: prints which probe left utun and through what. 2: prints why it is unknown.
routes_ok() {
  local probe iface
  for probe in ${PROBES}; do
    iface="$(route_iface "${probe}")" || { printf '%s' "${iface}"; return 2; }
    case "${iface}" in
      utun*) ;;
      *) printf '%s via %s' "${probe}" "${iface}"; return 1 ;;
    esac
  done
}

# 0: set to run; 1: set NOT to run; 2: the prefs could not be read.
wants_running() {
  local prefs
  prefs="$("${TS}" debug prefs 2>&1)" || { log "ERROR cannot read Tailscale prefs: ${prefs}"; return 2; }
  printf '%s' "${prefs}" | grep -qE '"WantRunning": *true' && return 0
  printf '%s' "${prefs}" | grep -qE '"WantRunning": *false' && return 1
  log "ERROR Tailscale prefs carry no WantRunning field"
  return 2
}

alert_cli() {
  if [ -n "${TAILNET_WATCH_HSTACK_BIN:-}" ]; then printf '%s' "${TAILNET_WATCH_HSTACK_BIN}"; return 0; fi
  [ -x "${HOME}/.local/bin/hstack" ] && { printf '%s' "${HOME}/.local/bin/hstack"; return 0; }
  command -v hstack
}

alert_failed() { complain "ERROR $1"; return 3; }

# 0: sent, or no room is configured (a choice, logged). 3: the configured room did not get the alert.
alert() {
  local cli
  if [ -z "${ALERT_ROOM}" ]; then
    log "WARN no alert room configured (host.tailnet_watch_alert_room); this alert was not sent: $1"
    return 0
  fi
  cli="$(alert_cli)" || { alert_failed "no hstack CLI found for the alert to room ${ALERT_ROOM}"; return 3; }
  "${cli}" room post "${ALERT_ROOM}" --as "${ALERT_MEMBER}" "$2" >> "${LOG}" 2>&1 \
    || alert_failed "the alert to room ${ALERT_ROOM} failed (exit $?), see ${LOG}"
}

# 0 when a repair may run now; logs and returns 1 inside the cooldown.
repair_allowed() {
  local last now
  last=0
  [ -f "${STAMP}" ] && last="$(cat "${STAMP}")"
  case "${last}" in ''|*[!0-9]*) log "WARN unreadable repair stamp '${last}', treated as no repair"; last=0 ;; esac
  now="$(epoch_now)"
  if [ $(( now - last )) -lt "${COOLDOWN}" ]; then
    complain "repair skipped: the last repair ran $(( now - last )) s ago, under the ${COOLDOWN} s cooldown"
    return 1
  fi
  epoch_now > "${STAMP}" || { complain "ERROR cannot write the repair stamp ${STAMP}: no repair without it"; return 1; }
}

# Always runs both steps: DNS must be asked back on whatever the first step did. Returns 1 when either step failed.
reapply_config() {
  local failed=0
  "${TS}" set --accept-dns=false >> "${LOG}" 2>&1 \
    || { log "ERROR tailscale set --accept-dns=false exited $?"; failed=1; }
  pause "${SETTLE}"
  "${TS}" set --accept-dns=true >> "${LOG}" 2>&1 \
    || { log "ERROR tailscale set --accept-dns=true exited $?"; failed=1; }
  pause "$(( SETTLE * 2 ))"
  return "${failed}"
}

# The founders read these four: which Mac, what does not work for them, whether it is repaired, the one thing to do.
# The technical reason is in the log only.
repaired_text() {
  printf '🟡 **%s: the connection keeps dropping**\n\n' "$1"
  printf 'This Mac could not be reached from your other Mac or your phone, %s times in 24 hours. ' "${QUIET_REPAIRS}"
  printf 'It was repaired by itself each time, and it works now.\n\n'
  printf '⏱ %s Paris\n\n✅ Nothing to do.' "$(paris_now)"
}

uncounted_text() {
  printf '🟡 **%s: the connection dropped**\n\n' "$1"
  printf 'This Mac could not be reached from your other Mac or your phone. It was repaired by itself, and it works now. '
  printf 'How often this happened lately could not be counted.\n\n'
  printf '⏱ %s Paris\n\n✅ Nothing to do.' "$(paris_now)"
}

broken_text() {
  printf '🔴 **%s cannot be reached**\n\n' "$1"
  printf 'You cannot reach this Mac from your other Mac or your phone. The automatic repair did not work.\n\n'
  printf '👉 On %s: Tailscale menu: Disconnect, then Connect.\n\n⏱ %s Paris' "$1" "$(paris_now)"
}

incomplete_text() {
  printf '🟠 **%s: the connection may not work**\n\n' "$1"
  printf 'You may not be able to reach this Mac from your other Mac or your phone. '
  printf 'The automatic repair could not be confirmed.\n\n'
  printf '👉 On %s: Tailscale menu: Disconnect, then Connect.\n\n⏱ %s Paris' "$1" "$(paris_now)"
}

# Prints the times of the repairs of the last 24 h before $1, one a line; returns 1, logged, when they cannot be read,
# one malformed time included: a count without it would be a guess. A last line without its newline is malformed: the
# first digits of a time read as an old repair.
recent_repairs() {
  local stamp
  [ -e "${REPAIRS}" ] || return 0
  if [ ! -f "${REPAIRS}" ] || [ ! -r "${REPAIRS}" ]; then complain "ERROR cannot read ${REPAIRS}"; return 1; fi
  while :; do
    if ! IFS= read -r stamp; then
      [ -n "${stamp}" ] || return 0
      complain "ERROR unreadable repair time '${stamp}' in ${REPAIRS}: cut before its newline"; return 1
    fi
    case "${stamp}" in
      ''|*[!0-9]*) complain "ERROR unreadable repair time '${stamp}' in ${REPAIRS}"; return 1 ;;
      *) if [ $(( $1 - stamp )) -lt 86400 ]; then printf '%s\n' "${stamp}"; fi ;;
    esac
  done < "${REPAIRS}"
}

# Keeps the repair times $1, one a line; returns 2 when it cannot, the writer's own words on stderr and in the log. They
# are written beside the file and moved over it: a write that fails leaves the times kept before.
write_repairs() {
  local cause staged status=0
  if [ -d "${REPAIRS}" ]; then complain "ERROR cannot write ${REPAIRS}: it is a folder"; return 2; fi
  if ! staged="$(mktemp "${REPAIRS}.XXXXXX" 2>&1)"; then
    complain "ERROR cannot write ${REPAIRS}: no temporary file beside it: ${staged:-no reason given}"
    return 2
  fi
  cause="$({ printf '%s\n' "$1" | sed '/^$/d' > "${staged}" && mv -f "${staged}" "${REPAIRS}"; } 2>&1)" || status=$?
  if [ "${status}" -eq 0 ]; then return 0; fi
  complain "ERROR cannot write ${REPAIRS} (exit ${status}): ${cause:-no reason given}"
  rm -f "${staged}" || complain "ERROR cannot remove ${staged}"
  return 2
}

# 0 when this repair is the QUIET_REPAIRS-th in 24 h (the count then starts again); 1: nothing to tell the founders;
# 2: the count could not be read (it starts again from this repair, where the file can be written) or kept (the times
# kept before stay).
repairs_to_tell() {
  local now times seen=0
  now="$(epoch_now)"
  if ! times="$(recent_repairs "${now}")"; then
    write_repairs "${now}"
    return 2
  fi
  times="${times:+${times}$'\n'}${now}"
  for _ in ${times}; do seen=$(( seen + 1 )); done  # digits only; no command that could fail unseen
  if [ "${seen}" -ge "${QUIET_REPAIRS}" ]; then times=""; fi
  write_repairs "${times}" || return 2
  if [ -z "${times}" ]; then return 0; fi
  log "quiet: repair ${seen} in 24 h, told at ${QUIET_REPAIRS}"
  return 1
}

# After a repair that worked, for reason $1 on Mac $2. An unknown count is told as such, never as QUIET_REPAIRS drops: a
# connection that keeps dropping is not hidden by it. Returns 2 then, 3 when an alert could not be sent.
tell_repaired() {
  local counted=0
  repairs_to_tell || counted=$?
  case "${counted}" in
    0) alert "repaired ($1)" "$(repaired_text "$2")" ;;
    1) return 0 ;;
    *) alert "repaired, count unavailable ($1)" "$(uncounted_text "$2")" || return; return 2 ;;
  esac
}

repair() {
  local why="$1" after host status=0
  repair_allowed || return 1
  host="$(host_name)"
  if ! reapply_config; then
    complain "ERROR re-applying the Tailscale config failed, MagicDNS may be off, see ${LOG}"
    alert "config not re-applied (${why})" "$(incomplete_text "${host}")"
    return 1
  fi
  after="$(routes_ok)" || status=$?
  if [ "${status}" -eq 0 ]; then
    log "REPAIRED routes back on utun"
    tell_repaired "${why}" "${host}"
    return
  fi
  if [ "${status}" -eq 2 ]; then
    complain "ERROR cannot verify the repair: ${after}"
    alert "repair not verified (${after})" "$(incomplete_text "${host}")"
    return 2
  fi
  complain "STILL BROKEN after repair: ${after}"
  alert "still broken (${after})" "$(broken_text "${host}")"
  return 1
}

# Prints one verdict line and logs everything but OK. Returns 0 OK or SKIP, 1 BROKEN, 2 UNKNOWN. Changes nothing.
measure() {
  local why running=0 routes=0
  wants_running || running=$?
  case "${running}" in
    1) log "skip: Tailscale is not set to run"; echo "SKIP Tailscale is not set to run"; return 0 ;;
    2) echo "UNKNOWN cannot read the Tailscale prefs (see ${LOG})"; return 2 ;;
  esac
  why="$(routes_ok)" || routes=$?
  case "${routes}" in
    0) echo "OK tailnet routes on utun" ;;
    1) log "BROKEN ${why}"; echo "BROKEN ${why}" ;;
    *) log "ERROR ${why}"; echo "UNKNOWN ${why}" ;;
  esac
  return "${routes}"
}

# `check` prints the verdict and stops; the tick repairs on BROKEN and on nothing else. Exit codes: see the header.
run() {
  local mode="$1" verdict state=0
  if find_tailscale; then
    verdict="$(measure)" || state=$?
  else
    log "ERROR no tailscale CLI found"
    verdict="UNKNOWN no tailscale CLI found" state=2
  fi
  if [ "${mode}" = check ]; then echo "${verdict}"; return "${state}"; fi
  if [ "${state}" -eq 2 ]; then echo "tailnet-route-watch: ${verdict}" >&2; fi
  if [ "${state}" -ne 1 ]; then return "${state}"; fi
  repair "${verdict#BROKEN }"
}

main() {
  case "${1:-tick}" in
    tick|check) ;;
    *) echo "usage: $0 [tick|check]" >&2; return 64 ;;
  esac
  mkdir -p "${STATE_DIR}" || { echo "tailnet-route-watch: cannot create ${STATE_DIR}" >&2; return 2; }
  run "${1:-tick}"
}

main "$@"
