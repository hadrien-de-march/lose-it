#!/usr/bin/env bash
# install-tailnet-route-watch-launchd.sh: install, refresh, remove or inspect the user LaunchAgent that runs
# tailnet-route-watch.sh (the Tailscale route watchdog, see that script's header for the incident behind it).
#
# A user LaunchAgent in gui/<uid>, not a root daemon: `tailscale set` and `route -n get` need no root on macOS.
# `install` copies the watchdog to a stable folder outside every checkout (a Dropbox sync or a reaped worktree must
# never take the network watchdog down with it), backs up any plist or watchdog copy it replaces, writes the plist,
# re-bootstraps the agent, then retires a host-local stopgap copy of the watchdog. Every file is in place before the
# loaded agent is booted out, so a step that fails before that leaves the running watchdog as it was. Re-running is safe.
#
# `status` exits 0 only when the agent is loaded and the routes check passes: 1 when the agent is not loaded, 2 when
# launchctl could not tell, else the exit code of the watchdog's `check`.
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
  local status=0
  python3 -c 'import html, sys; sys.stdout.write(html.escape(sys.argv[1], quote=False))' "$1" || status=$?
  (( status == 0 )) && return 0
  echo "python3 exited ${status} escaping '$1' for the plist" >&2
  return "${status}"
}

# Returns non-zero when a value cannot be escaped or the plist cannot be written. Each step is checked by name: the
# caller's `|| die` turns errexit off in here, and a failed `$(...)` in an argument is never seen at all. Only the two
# folders need escaping: validate_knobs holds every other value to characters XML takes as they are.
render_plist() {
  local script_xml state_xml log_xml
  script_xml="$(xml_escape "${INSTALLED_SCRIPT}")" || return 1
  state_xml="$(xml_escape "${STATE_DIR}")" || return 1
  log_xml="${state_xml}/tailnet-route-watch.out"
  printf '%s\n' '<?xml version="1.0" encoding="UTF-8"?>' \
    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">' \
    '<plist version="1.0">' '<dict>' "  <key>Label</key>" "  <string>${LABEL}</string>" \
    '  <key>ProgramArguments</key>' '  <array>' '    <string>/bin/bash</string>' \
    "    <string>${script_xml}</string>" '    <string>tick</string>' '  </array>' \
    '  <key>EnvironmentVariables</key>' '  <dict>' \
    '    <key>PATH</key>' "    <string>${AGENT_PATH}</string>" \
    '    <key>TAILNET_WATCH_STATE_DIR</key>' "    <string>${state_xml}</string>" \
    '    <key>TAILNET_WATCH_COOLDOWN_SECS</key>' "    <string>${COOLDOWN}</string>" \
    '    <key>TAILNET_WATCH_ALERT_ROOM</key>' "    <string>${ALERT_ROOM}</string>" \
    '    <key>TAILNET_WATCH_ALERT_MEMBER</key>' "    <string>${ALERT_MEMBER}</string>" \
    '  </dict>' '  <key>StartInterval</key>' "  <integer>${INTERVAL}</integer>" \
    '  <key>RunAtLoad</key>' '  <true/>' '  <key>ProcessType</key>' '  <string>Interactive</string>' \
    '  <key>StandardOutPath</key>' "  <string>${log_xml}</string>" \
    '  <key>StandardErrorPath</key>' "  <string>${log_xml}</string>" '</dict>' '</plist>'
}

# Copies an existing file to <file>.bak-<stamp> unless it already holds exactly the new bytes. A copy, not a move: the
# loaded agent may be running the file, and the publication that follows can still fail.
backup_if_changed() {
  local target="$1" fresh="$2" stamp
  [[ -e "${target}" ]] || return 0
  cmp -s "${target}" "${fresh}" && return 0
  stamp="$(date +%Y%m%d-%H%M%S)"
  cp -p "${target}" "${target}.bak-${stamp}" || die "cannot back up ${target}"
  echo "backup=${target}.bak-${stamp}"
}

# publish <source> <target> <mode>: the target is replaced by a rename, so it is always the old or the new file whole.
# A subshell, so its EXIT trap removes the staged copy whichever step fails; `set -e` then stops the install.
publish() (
  source="$1" target="$2" mode="$3" staged="$2.new-$$"
  trap 'rm -f "${staged}"' EXIT
  cp "${source}" "${staged}" || die "cannot copy ${source} for ${target}"
  chmod "${mode}" "${staged}" || die "cannot set mode ${mode} for ${target}"
  backup_if_changed "${target}" "${source}"
  mv -f "${staged}" "${target}" || die "cannot move ${staged} to ${target}"
)

# Renders the plist first: until that succeeds the script the loaded agent runs is not replaced either. A subshell for
# the same reason: the rendered temporary file never outlives a failed publication.
publish_files() (
  fresh="$(mktemp)" || die "cannot create a temporary file for ${PLIST_PATH}"
  trap 'rm -f "${fresh}"' EXIT
  render_plist > "${fresh}" || die "cannot render ${PLIST_PATH}"
  install_script
  publish "${fresh}" "${PLIST_PATH}" 644
)

# Whether launchctl's message says the agent is not loaded, as opposed to a failure to answer.
says_not_loaded() {
  case "$1" in
    *"No such process"*|*"service not found"*|*"Could not find service"*) return 0 ;;
  esac
  return 1
}

bootout_if_loaded() {
  local out status=0
  out="$("${LAUNCHCTL}" bootout "${DOMAIN}/${LABEL}" 2>&1)" || status=$?
  (( status == 0 )) && return 0
  says_not_loaded "${out}" && return 0
  die "launchctl bootout ${DOMAIN}/${LABEL} exited ${status}: ${out}"
}

install_script() {
  [[ -f "${SOURCE_SCRIPT}" ]] || die "the watchdog ${SOURCE_SCRIPT} is missing next to this installer"
  bash -n "${SOURCE_SCRIPT}" || die "${SOURCE_SCRIPT} does not parse; refusing to install it"
  mkdir -p "${INSTALL_DIR}" "${STATE_DIR}" "$(dirname "${PLIST_PATH}")"
  publish "${SOURCE_SCRIPT}" "${INSTALLED_SCRIPT}" 755
}

# Only once the new agent is loaded: until then the loaded agent may be the one that runs the stopgap.
retire_stopgap() {
  [[ -e "${STOPGAP_SCRIPT}" ]] || return 0
  mv "${STOPGAP_SCRIPT}" "${STOPGAP_SCRIPT}.replaced-$(date +%Y%m%d-%H%M%S)" \
    || die "the agent is installed, but the stopgap ${STOPGAP_SCRIPT} could not be moved aside"
  echo "retired=${STOPGAP_SCRIPT}"
}

install_agent() {
  validate_knobs
  publish_files
  bootout_if_loaded
  "${LAUNCHCTL}" bootstrap "${DOMAIN}" "${PLIST_PATH}" \
    || die "launchctl bootstrap ${DOMAIN} ${PLIST_PATH} failed: the watchdog is NOT loaded now, run install again"
  retire_stopgap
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

# 0: loaded. 1: not loaded. 2: launchctl failed to answer. Both failures put launchctl's own message on stderr.
agent_state() {
  local out status=0
  out="$("${LAUNCHCTL}" print "${DOMAIN}/${LABEL}" 2>&1)" || status=$?
  if (( status == 0 )); then
    printf '%s\n' "${out}" | awk 'tolower($0) ~ /state =|last exit/ && n++ < 3'
    return 0
  fi
  echo "launchctl print ${DOMAIN}/${LABEL} exited ${status}: ${out}" >&2
  if says_not_loaded "${out}"; then echo "agent=not loaded"; return 1; fi
  echo "agent=unknown"
  return 2
}

# Prints every part, then exits on the agent's state, then on its plist: healthy routes never hide a watchdog that is not
# running, or one that is loaded now but has no plist to load it from at the next login (exit 1).
status_agent() {
  local agent=0 plist=0 routes=0
  if [[ -f "${PLIST_PATH}" ]]; then
    echo "plist=${PLIST_PATH}"
  else
    echo "plist=missing"
    echo "no plist at ${PLIST_PATH}: the watchdog will not start at the next login; run: $0 install" >&2
    plist=1
  fi
  agent_state || agent=$?
  if [[ -x "${INSTALLED_SCRIPT}" ]]; then
    TAILNET_WATCH_STATE_DIR="${STATE_DIR}" bash "${INSTALLED_SCRIPT}" check || routes=$?
  else
    echo "script=missing"
    routes=1
  fi
  (( agent == 0 )) || return "${agent}"
  (( plist == 0 )) || return "${plist}"
  return "${routes}"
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
