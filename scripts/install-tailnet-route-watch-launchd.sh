#!/usr/bin/env bash
# install-tailnet-route-watch-launchd.sh: install, refresh, remove or inspect the user LaunchAgent that runs
# tailnet-route-watch.sh (the Tailscale route watchdog, see that script's header for the incident behind it).
#
# A user LaunchAgent in gui/<uid>, not a root daemon: `tailscale set` and `route -n get` need no root on macOS.
# `install` copies the watchdog to a stable folder outside every checkout (a Dropbox sync or a reaped worktree must
# never take the network watchdog down with it), backs up any plist or watchdog copy it replaces, retires a
# host-local stopgap copy of the watchdog, writes the plist and re-bootstraps the agent. Re-running it is safe.
#
# Usage (from the long-lived checkout; the knobs come from `.hstack.yaml` `host:`):
#   bash -c 'knobs="$(python3 -m hstack.host_knobs)" && env $knobs bash scripts/install-tailnet-route-watch-launchd.sh install'
#   bash scripts/install-tailnet-route-watch-launchd.sh status | render | uninstall
#
# Knobs (environment, baked into the plist at install time):
#   TAILNET_WATCH_INTERVAL_SECS  seconds between ticks (default 120, 30..3600)
#   TAILNET_WATCH_COOLDOWN_SECS  least seconds between two repairs (default 600, >= 60)
#   TAILNET_WATCH_ALERT_ROOM     room the alerts go to (default empty: no alert, the watchdog logs it loudly)
#   TAILNET_WATCH_ALERT_MEMBER   member the alerts are posted as (default tailnet-watch)
# Locations (tests point them at a temporary folder):
#   TAILNET_WATCH_INSTALL_DIR (default $HOME/.hstack/bin), TAILNET_WATCH_STATE_DIR (default $HOME/.hstack/logs),
#   TAILNET_WATCH_LAUNCH_AGENTS_DIR (default $HOME/Library/LaunchAgents), TAILNET_WATCH_LAUNCHCTL_BIN (default launchctl)
#
# Guard test: tests/test_install_tailnet_route_watch_launchd.py
set -euo pipefail

LABEL="com.hstack.tailnet-route-watch"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_SCRIPT="${SCRIPT_DIR}/tailnet-route-watch.sh"
INSTALL_DIR="${TAILNET_WATCH_INSTALL_DIR:-${HOME}/.hstack/bin}"
INSTALLED_SCRIPT="${INSTALL_DIR}/tailnet-route-watch.sh"
STOPGAP_SCRIPT="${INSTALL_DIR}/tailnet_route_watch.sh"
STATE_DIR="${TAILNET_WATCH_STATE_DIR:-${HOME}/.hstack/logs}"
PLIST_PATH="${TAILNET_WATCH_LAUNCH_AGENTS_DIR:-${HOME}/Library/LaunchAgents}/${LABEL}.plist"
LAUNCHCTL="${TAILNET_WATCH_LAUNCHCTL_BIN:-launchctl}"
DOMAIN="gui/$(id -u)"
INTERVAL="${TAILNET_WATCH_INTERVAL_SECS:-120}"
COOLDOWN="${TAILNET_WATCH_COOLDOWN_SECS:-600}"
ALERT_ROOM="${TAILNET_WATCH_ALERT_ROOM:-}"
ALERT_MEMBER="${TAILNET_WATCH_ALERT_MEMBER:-tailnet-watch}"
AGENT_PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

die() { echo "install-tailnet-route-watch FAILED: $*" >&2; exit 1; }

validate_knobs() {
  [[ "${INTERVAL}" =~ ^[0-9]+$ ]] && (( INTERVAL >= 30 && INTERVAL <= 3600 )) \
    || die "TAILNET_WATCH_INTERVAL_SECS must be an integer in [30, 3600]; got '${INTERVAL}'"
  [[ "${COOLDOWN}" =~ ^[0-9]+$ ]] && (( COOLDOWN >= 60 )) \
    || die "TAILNET_WATCH_COOLDOWN_SECS must be an integer >= 60; got '${COOLDOWN}'"
  [[ -z "${ALERT_ROOM}" || "${ALERT_ROOM}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] \
    || die "TAILNET_WATCH_ALERT_ROOM must be empty or match [A-Za-z0-9][A-Za-z0-9._-]*; got '${ALERT_ROOM}'"
  [[ "${ALERT_MEMBER}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] \
    || die "TAILNET_WATCH_ALERT_MEMBER must match [A-Za-z0-9][A-Za-z0-9._-]*; got '${ALERT_MEMBER}'"
}

xml_escape() {
  python3 -c 'import html, sys; sys.stdout.write(html.escape(sys.argv[1], quote=False))' "$1"
}

plist_env_entry() { printf '    <key>%s</key>\n    <string>%s</string>\n' "$1" "$(xml_escape "$2")"; }

render_plist() {
  local log_xml
  log_xml="$(xml_escape "${STATE_DIR}/tailnet-route-watch.out")"
  printf '%s\n' '<?xml version="1.0" encoding="UTF-8"?>' \
    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">' \
    '<plist version="1.0">' '<dict>' "  <key>Label</key>" "  <string>${LABEL}</string>" \
    '  <key>ProgramArguments</key>' '  <array>' '    <string>/bin/bash</string>' \
    "    <string>$(xml_escape "${INSTALLED_SCRIPT}")</string>" '    <string>tick</string>' '  </array>' \
    '  <key>EnvironmentVariables</key>' '  <dict>'
  plist_env_entry PATH "${AGENT_PATH}"
  plist_env_entry TAILNET_WATCH_STATE_DIR "${STATE_DIR}"
  plist_env_entry TAILNET_WATCH_COOLDOWN_SECS "${COOLDOWN}"
  plist_env_entry TAILNET_WATCH_ALERT_ROOM "${ALERT_ROOM}"
  plist_env_entry TAILNET_WATCH_ALERT_MEMBER "${ALERT_MEMBER}"
  printf '%s\n' '  </dict>' '  <key>StartInterval</key>' "  <integer>${INTERVAL}</integer>" \
    '  <key>RunAtLoad</key>' '  <true/>' '  <key>ProcessType</key>' '  <string>Interactive</string>' \
    '  <key>StandardOutPath</key>' "  <string>${log_xml}</string>" \
    '  <key>StandardErrorPath</key>' "  <string>${log_xml}</string>" '</dict>' '</plist>'
}

# Moves an existing file aside as <file>.bak-<stamp> unless it already holds exactly the new bytes.
backup_if_changed() {
  local target="$1" fresh="$2" stamp
  [[ -e "${target}" ]] || return 0
  cmp -s "${target}" "${fresh}" && return 0
  stamp="$(date +%Y%m%d-%H%M%S)"
  mv "${target}" "${target}.bak-${stamp}" || die "cannot back up ${target}"
  echo "backup=${target}.bak-${stamp}"
}

bootout_if_loaded() {
  local out status=0
  out="$("${LAUNCHCTL}" bootout "${DOMAIN}/${LABEL}" 2>&1)" || status=$?
  (( status == 0 )) && return 0
  case "${out}" in
    *"No such process"*|*"service not found"*|*"Could not find service"*) return 0 ;;
  esac
  die "launchctl bootout ${DOMAIN}/${LABEL} exited ${status}: ${out}"
}

install_script() {
  [[ -f "${SOURCE_SCRIPT}" ]] || die "the watchdog ${SOURCE_SCRIPT} is missing next to this installer"
  bash -n "${SOURCE_SCRIPT}" || die "${SOURCE_SCRIPT} does not parse; refusing to install it"
  mkdir -p "${INSTALL_DIR}" "${STATE_DIR}" "$(dirname "${PLIST_PATH}")"
  backup_if_changed "${INSTALLED_SCRIPT}" "${SOURCE_SCRIPT}"
  cp "${SOURCE_SCRIPT}" "${INSTALLED_SCRIPT}" && chmod 755 "${INSTALLED_SCRIPT}"
  if [[ -e "${STOPGAP_SCRIPT}" ]]; then
    mv "${STOPGAP_SCRIPT}" "${STOPGAP_SCRIPT}.replaced-$(date +%Y%m%d-%H%M%S)"
    echo "retired=${STOPGAP_SCRIPT}"
  fi
}

install_agent() {
  local fresh
  validate_knobs
  install_script
  fresh="$(mktemp)"
  render_plist > "${fresh}"
  backup_if_changed "${PLIST_PATH}" "${fresh}"
  mv "${fresh}" "${PLIST_PATH}" && chmod 644 "${PLIST_PATH}"
  bootout_if_loaded
  "${LAUNCHCTL}" bootstrap "${DOMAIN}" "${PLIST_PATH}" || die "launchctl bootstrap ${DOMAIN} ${PLIST_PATH} failed"
  echo "installed=${PLIST_PATH}"
  echo "script=${INSTALLED_SCRIPT}"
  [[ -n "${ALERT_ROOM}" ]] || echo "WARNING: no alert room (host.tailnet_watch_alert_room); repairs are only logged" >&2
}

uninstall_agent() {
  bootout_if_loaded
  rm -f "${PLIST_PATH}"
  echo "removed=${PLIST_PATH}"
  echo "kept=${INSTALLED_SCRIPT} (logs in ${STATE_DIR})"
}

status_agent() {
  local out
  [[ -f "${PLIST_PATH}" ]] && echo "plist=${PLIST_PATH}" || echo "plist=missing"
  if out="$("${LAUNCHCTL}" print "${DOMAIN}/${LABEL}" 2>&1)"; then
    printf '%s\n' "${out}" | awk 'tolower($0) ~ /state =|last exit/ && n++ < 3'
  else
    echo "agent=not loaded"
  fi
  [[ -x "${INSTALLED_SCRIPT}" ]] || { echo "script=missing"; return 1; }
  TAILNET_WATCH_STATE_DIR="${STATE_DIR}" bash "${INSTALLED_SCRIPT}" check
}

main() {
  case "${1:-status}" in
    install) install_agent ;;
    uninstall) uninstall_agent ;;
    status) status_agent ;;
    render) validate_knobs; render_plist ;;
    *) echo "usage: $0 [install|uninstall|status|render]" >&2; exit 64 ;;
  esac
}

main "$@"
