#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PR_NUMBER="${LOSEIT_PR_DAEMON_PR_NUMBER:-${2:-}}"
STATE_DIR="${REPO_ROOT}/coordination/.pr-daemon"
LOG_DIR="${STATE_DIR}/logs"
PLIST_PATH="${HOME}/Library/LaunchAgents/com.loseit.pr${PR_NUMBER}-daemon.plist"
LABEL="com.loseit.pr${PR_NUMBER}-daemon"
RUNNER_PATH="${REPO_ROOT}/scripts/pr-daemon-runner.sh"
INTERVAL_SECONDS="${LOSEIT_PR_DAEMON_INTERVAL_SECONDS:-90}"

mkdir -p "${LOG_DIR}" "${HOME}/Library/LaunchAgents"

write_plist() {
  if [[ -z "${PR_NUMBER}" ]]; then
    echo "ERROR: set LOSEIT_PR_DAEMON_PR_NUMBER or pass the PR number as the second argument." >&2
    exit 1
  fi
  local command_string
  command_string="$(printf 'cd %q && %q' "${REPO_ROOT}" "${RUNNER_PATH}")"
  {
    _daemon_plist_program "${command_string}"
    _daemon_plist_environment
  } > "${PLIST_PATH}"
}

# The plist's preamble, label, program and working directory (write_plist).
_daemon_plist_program() {
  local command_string="$1"
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/zsh</string>
    <string>-lc</string>
    <string>${command_string}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${REPO_ROOT}</string>
EOF
}

# The plist's environment, schedule and log keys, closing the document (write_plist).
_daemon_plist_environment() {
  cat <<EOF
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${REPO_ROOT}/.safety-hooks/gh-only:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${HOME}/.local/bin</string>
    <key>HOME</key>
    <string>${HOME}</string>
    <key>LOSEIT_PR_DAEMON_PR_NUMBER</key>
    <string>${PR_NUMBER}</string>
  </dict>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>RunAtLoad</key>
  <true/>
  <key>StartInterval</key>
  <integer>${INTERVAL_SECONDS}</integer>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/launchd.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/launchd.stderr.log</string>
</dict>
</plist>
EOF
}

install_agent() {
  write_plist
  launchctl bootout "gui/$(id -u)/${LABEL}" >/dev/null 2>&1 || true
  launchctl bootstrap "gui/$(id -u)" "${PLIST_PATH}"
  launchctl kickstart -k "gui/$(id -u)/${LABEL}"
  echo "installed=${PLIST_PATH}"
  echo "label=${LABEL}"
}

uninstall_agent() {
  launchctl bootout "gui/$(id -u)/${LABEL}" >/dev/null 2>&1 || true
  rm -f "${PLIST_PATH}"
  echo "removed=${PLIST_PATH}"
}

status_agent() {
  if [[ -f "${PLIST_PATH}" ]]; then
    echo "plist=${PLIST_PATH}"
  else
    echo "plist=missing"
  fi
  launchctl print "gui/$(id -u)/${LABEL}" 2>/dev/null || true
}

main() {
  local cmd="${1:-install}"
  case "${cmd}" in
    install) install_agent ;;
    uninstall) uninstall_agent ;;
    status) status_agent ;;
    *)
      echo "Usage: $0 [install|uninstall|status] [pr-number]" >&2
      exit 1
      ;;
  esac
}

main "$@"
