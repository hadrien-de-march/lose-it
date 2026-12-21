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
# outcome and alerts the configured room. Tailscale set NOT to run is a skip, never a repair.
#
# Usage:
#   bash tailnet-route-watch.sh [tick]   # the launchd job: check and repair
#   bash tailnet-route-watch.sh check    # report only: prints OK, SKIP or BROKEN; exit 0 OK/SKIP, 1 BROKEN, 2 unknown
#
# Knobs (environment; the launchd installer bakes them from `.hstack.yaml` `host:` through `hstack.host_knobs`):
#   TAILNET_WATCH_ALERT_ROOM      room the alerts go to (empty: no alert, logged loudly as `WARN no alert room`)
#   TAILNET_WATCH_ALERT_MEMBER    member the alerts are posted as (default tailnet-watch)
#   TAILNET_WATCH_COOLDOWN_SECS   least seconds between two repairs (default 600)
#   TAILNET_WATCH_SETTLE_SECS     seconds between accept-dns off and on; the re-check waits twice it (default 3)
#   TAILNET_WATCH_STATE_DIR       log and last-repair stamp (default $HOME/.hstack/logs)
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
COOLDOWN="${TAILNET_WATCH_COOLDOWN_SECS:-600}"
SETTLE="${TAILNET_WATCH_SETTLE_SECS:-3}"
PROBES="${TAILNET_WATCH_PROBES:-100.64.0.1 100.100.100.100}"
ALERT_ROOM="${TAILNET_WATCH_ALERT_ROOM:-}"
ALERT_MEMBER="${TAILNET_WATCH_ALERT_MEMBER:-tailnet-watch}"
TS_CANDIDATES="${TAILNET_WATCH_TAILSCALE_CANDIDATES:-/usr/local/bin/tailscale /opt/homebrew/bin/tailscale /Applications/Tailscale.app/Contents/MacOS/Tailscale}"
TS=""

paris_now() { TZ=Europe/Paris date '+%Y-%m-%d %H:%M:%S'; }
log() { printf '%s %s\n' "$(paris_now)" "$*" >> "${LOG}"; }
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

# The interface `route -n get` names for one address; empty when route answers nothing.
route_iface() { route -n get "$1" 2>>"${LOG}" | awk '/interface:/ {print $2; exit}'; }

# Silent on success; on failure prints which probe left utun and through what.
routes_ok() {
  local probe iface
  for probe in ${PROBES}; do
    iface="$(route_iface "${probe}")"
    case "${iface}" in
      utun*) ;;
      *) printf '%s via %s' "${probe}" "${iface:-none}"; return 1 ;;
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

alert() {
  local cli
  if [ -z "${ALERT_ROOM}" ]; then
    log "WARN no alert room configured (host.tailnet_watch_alert_room); this alert was not sent: $1"
    return 0
  fi
  cli="$(alert_cli)" || { log "WARN no hstack CLI found for the alert to room ${ALERT_ROOM}"; return 0; }
  "${cli}" room post "${ALERT_ROOM}" --as "${ALERT_MEMBER}" "$2" >> "${LOG}" 2>&1 \
    || log "WARN the alert to room ${ALERT_ROOM} failed (exit $?)"
}

# 0 when a repair may run now; logs and returns 1 inside the cooldown.
repair_allowed() {
  local last now
  last=0
  [ -f "${STAMP}" ] && last="$(cat "${STAMP}")"
  case "${last}" in ''|*[!0-9]*) log "WARN unreadable repair stamp '${last}', treated as no repair"; last=0 ;; esac
  now="$(epoch_now)"
  if [ $(( now - last )) -lt "${COOLDOWN}" ]; then
    log "repair skipped: the last repair ran $(( now - last )) s ago, under the ${COOLDOWN} s cooldown"
    return 1
  fi
  epoch_now > "${STAMP}"
}

reapply_config() {
  "${TS}" set --accept-dns=false >> "${LOG}" 2>&1 || log "WARN tailscale set --accept-dns=false exited $?"
  pause "${SETTLE}"
  "${TS}" set --accept-dns=true >> "${LOG}" 2>&1 || log "WARN tailscale set --accept-dns=true exited $?"
  pause "$(( SETTLE * 2 ))"
}

repaired_text() {
  printf '🟠 **Tailscale routes repaired on %s**\n\n' "$1"
  printf 'Tailnet traffic was leaving through the LAN instead of Tailscale (%s). ' "$2"
  printf 'The watchdog re-applied the Tailscale config and the routes are back on utun.\n\n'
  printf '⏱ %s Paris\n\n✅ No action needed.' "$(paris_now)"
}

broken_text() {
  printf '🔴 **Tailscale routes broken on %s**\n\n' "$1"
  printf 'Tailnet traffic leaves through the LAN instead of Tailscale (%s), and re-applying the config ' "$2"
  printf 'did not fix it. ssh, Screen Sharing and MagicDNS over the tailnet are down on this host.\n\n'
  printf '👉 Fix on %s: Tailscale menu, Disconnect then Connect.\n\n⏱ %s Paris' "$1" "$(paris_now)"
}

repair() {
  local why="$1" after host
  repair_allowed || return 1
  reapply_config
  host="$(host_name)"
  if after="$(routes_ok)"; then
    log "REPAIRED routes back on utun"
    alert "repaired (${why})" "$(repaired_text "${host}" "${why}")"
    return 0
  fi
  log "STILL BROKEN after repair: ${after}"
  alert "still broken (${after})" "$(broken_text "${host}" "${after}")"
  return 1
}

# Prints the verdict for `check`; the tick only logs. Exit 0 OK or SKIP, 1 BROKEN, 2 unknown.
run() {
  local mode="$1" why running=0
  find_tailscale || { log "ERROR no tailscale CLI found"; echo "UNKNOWN no tailscale CLI found"; return 2; }
  wants_running || running=$?
  case "${running}" in
    1) log "skip: Tailscale is not set to run"; [ "${mode}" = check ] && echo "SKIP Tailscale is not set to run"; return 0 ;;
    2) [ "${mode}" = check ] && echo "UNKNOWN cannot read the Tailscale prefs (see ${LOG})"; return 2 ;;
  esac
  if why="$(routes_ok)"; then
    [ "${mode}" = check ] && echo "OK tailnet routes on utun"
    return 0
  fi
  log "BROKEN ${why}"
  [ "${mode}" = check ] && { echo "BROKEN ${why}"; return 1; }
  repair "${why}"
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
