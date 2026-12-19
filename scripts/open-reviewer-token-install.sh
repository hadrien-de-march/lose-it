#!/usr/bin/env bash
# open-reviewer-token-install.sh -- open scripts/install-reviewer-token.sh in a NEW macOS Terminal
# window, for the operator to paste a reviewer token into (hstack#4534).
#
# The ONE part of the token install an agent may run: it starts the installer in a window the
# operator types into and returns at once. The agent never receives the token; the installer
# prompts for it in that window. Every argument is passed through to the installer (--key,
# --target, --known-hosts, --config, --check) and printed back, so an argument that looks like a
# token (`sk-ant-`) is refused before anything opens, without being echoed.
#
# Usage: open-reviewer-token-install.sh [install-reviewer-token.sh arguments...]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALLER="${SCRIPT_DIR}/install-reviewer-token.sh"

refuse_token_arguments() {
  local arg
  for arg in "$@"; do
    case "$arg" in
      *sk-ant-*)
        echo "open-reviewer-token-install: REFUSED: an argument looks like a token. The token is pasted in the window, never passed." >&2
        exit 2 ;;
    esac
  done
}

# The command the window runs; every word shell-quoted, so the window runs exactly these arguments.
window_command() {
  local command arg
  command="bash $(printf '%q' "$INSTALLER")"
  for arg in "$@"; do command+=" $(printf '%q' "$arg")"; done
  printf '%s; echo; read -r -p "Press Enter to close this window. " _\n' "$command"
}

main() {
  local command
  refuse_token_arguments "$@"
  [ -r "$INSTALLER" ] || { echo "open-reviewer-token-install: $INSTALLER is missing" >&2; exit 1; }
  command -v osascript >/dev/null || { echo "open-reviewer-token-install: osascript is not on PATH (macOS only)" >&2; exit 1; }
  command="$(window_command "$@")"
  osascript -e 'on run argv' -e 'tell application "Terminal" to do script (item 1 of argv)' \
    -e 'tell application "Terminal" to activate' -e 'end run' "$command" >/dev/null
  echo "opened a Terminal window running: ${command%%; echo*}"
  echo "the operator pastes the token there; nothing of it comes back here"
}

main "$@"
