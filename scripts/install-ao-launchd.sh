#!/usr/bin/env bash
# Install / uninstall / status for the agent-orchestrator launchd
# user agent. Companion to `ao-daemon-runner.sh`: this script
# manages the plist; the runner sets up env + launches `ao start`.
#
# Why a separate script from the legacy
# `install-pr-daemon-launchd.sh`:
# - Different launchd model. The legacy daemon is periodic
#   (`StartInterval` re-fires the runner every N seconds). AO is
#   long-running (`KeepAlive: true` — relaunch on crash, no
#   periodic re-fire).
# - Different label namespace so both can coexist during the
#   migration's parallel-run period (see `docs/ao-poc-report.md`
#   Migration sequencing step 4).
# - Different PR-scoping. AO drives a project as a whole, not one
#   PR at a time — so this label has no `${PR_NUMBER}` suffix.
#
# Usage:
#   bash scripts/install-ao-launchd.sh install
#   bash scripts/install-ao-launchd.sh uninstall
#   bash scripts/install-ao-launchd.sh status

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
RUNNER_PATH="${REPO_ROOT}/scripts/ao-daemon-runner.sh"
STATE_DIR="${REPO_ROOT}/coordination/.ao-daemon"
LOG_DIR="${STATE_DIR}/logs"
LABEL_FILE="${STATE_DIR}/launchd.label"

# The plist label is derived from the consumer's GitHub org/repo so
# distinct remotes such as `acme/app` and `other/app` do not collide.
# Cache the chosen label under coordination state so uninstall/status
# still target the installed agent if git remote resolution later
# fails on that host.
sanitize_label_component() {
  printf '%s' "${1}" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9._-' '-'
}

cached_label() {
  if [[ -f "${LABEL_FILE}" ]]; then
    local cached
    cached="$(<"${LABEL_FILE}")"
    if [[ -n "${cached}" ]]; then
      printf '%s\n' "${cached}"
      return 0
    fi
  fi
  return 1
}

remote_slug() {
  local raw="${1%.git}"
  local path

  if [[ "${raw}" == *:* && "${raw}" != *://* ]]; then
    path="${raw#*:}"
  else
    path="${raw#*://}"
    path="${path#*/}"
  fi

  path="${path#/}"
  local org="${path%%/*}"
  local repo="${path##*/}"
  if [[ -z "${org}" || -z "${repo}" || "${org}" == "${repo}" ]]; then
    echo "ERROR: unable to derive org/repo from origin URL: ${1}" >&2
    return 1
  fi

  local org_slug repo_slug
  org_slug="$(sanitize_label_component "${org}")"
  repo_slug="$(sanitize_label_component "${repo}")"
  printf 'com.hstack.ao.%s.%s\n' "${org_slug}" "${repo_slug}"
}

origin_label() {
  local raw
  if raw="$(git -C "${REPO_ROOT}" remote get-url origin)"; then
    remote_slug "${raw}"
    return $?
  else
    local git_status=$?
    echo "ERROR: failed to resolve git remote 'origin' for ${REPO_ROOT} (exit ${git_status})." >&2
    return "${git_status}"
  fi
}

derive_label_for_install() {
  if origin_label; then
    return 0
  fi

  echo "ERROR: install requires a current org-scoped launchd label from the 'origin' remote." >&2
  echo "Fix the git remote for ${REPO_ROOT}; cached state at ${LABEL_FILE} is not used for install." >&2
  return 1
}

derive_label_for_existing_agent() {
  if cached_label; then
    echo "WARNING: using cached launchd label from ${LABEL_FILE}." >&2
    return 0
  fi

  if origin_label; then
    return 0
  fi

  echo "ERROR: unable to derive an org-scoped launchd label for ${REPO_ROOT}." >&2
  echo "Set a valid 'origin' remote or reinstall from a checkout whose cached label still exists at ${LABEL_FILE}." >&2
  return 1
}

mkdir -p "${LOG_DIR}" "${HOME}/Library/LaunchAgents"

LABEL=""
LAUNCHD_TARGET=""
PLIST_PATH=""

load_label_context() {
  local mode="${1}"

  case "${mode}" in
    install)
      LABEL="$(derive_label_for_install)"
      ;;
    uninstall|status)
      LABEL="$(derive_label_for_existing_agent)"
      ;;
    *)
      echo "ERROR: unsupported launchd label mode: ${mode}" >&2
      return 1
      ;;
  esac

  LAUNCHD_TARGET="gui/$(id -u)/${LABEL}"
  PLIST_PATH="${HOME}/Library/LaunchAgents/${LABEL}.plist"
}

launchctl_bootout_if_loaded() {
  local output status

  set +e
  output="$(launchctl bootout "${LAUNCHD_TARGET}" 2>&1)"
  status=$?
  set -e

  if [[ ${status} -eq 0 ]]; then
    return 0
  fi

  if [[ "${output}" == *"No such process"* || "${output}" == *"service not found"* || "${output}" == *"Could not find service"* ]]; then
    return 0
  fi

  echo "ERROR: launchctl bootout failed for ${LAUNCHD_TARGET}." >&2
  echo "${output}" >&2
  return "${status}"
}

print_launchctl_status() {
  local output status

  set +e
  output="$(launchctl print "${LAUNCHD_TARGET}" 2>&1)"
  status=$?
  set -e

  if [[ ${status} -eq 0 ]]; then
    printf '%s\n' "${output}"
    return 0
  fi

  if [[ "${output}" == *"No such process"* || "${output}" == *"service not found"* || "${output}" == *"Could not find service"* ]]; then
    echo "(not loaded)"
    return 0
  fi

  echo "ERROR: launchctl print failed for ${LAUNCHD_TARGET}." >&2
  echo "${output}" >&2
  return "${status}"
}

xml_escape() {
  # Escape XML element-body metacharacters so a path containing `&`,
  # `<`, or `>` (e.g. ``~/Claude & Codex/demo``) interpolates into the
  # plist heredoc without producing invalid XML. The `&` substitution
  # MUST come first or it would re-escape the `&amp;` / `&lt;` /
  # `&gt;` produced below.
  local s="$1"
  s="${s//&/&amp;}"
  s="${s//</&lt;}"
  s="${s//>/&gt;}"
  printf '%s' "$s"
}

require_runner_executable() {
  if [[ ! -x "${RUNNER_PATH}" ]]; then
    echo "ERROR: ${RUNNER_PATH} is missing or not executable. Run \`hstack sync\`." >&2
    exit 1
  fi
}

# The plist up to and including EnvironmentVariables: what launchd runs, where and with which env.
# Args: label, command, repo root and HOME, each already XML-escaped.
print_plist_program_xml() {
  local label_xml="$1" command_xml="$2" repo_root_xml="$3" home_xml="$4"
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${label_xml}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/zsh</string>
    <string>-lc</string>
    <string>${command_xml}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${repo_root_xml}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${repo_root_xml}/.safety-hooks/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${home_xml}/.local/bin</string>
    <key>HOME</key>
    <string>${home_xml}</string>
  </dict>
EOF
}

# The rest of the plist: lifecycle (RunAtLoad / KeepAlive / throttle) and the log paths.
# Arg: the XML-escaped log directory.
print_plist_lifecycle_xml() {
  local log_dir_xml="$1"
  cat <<EOF
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
    <key>Crashed</key>
    <true/>
  </dict>
  <key>ThrottleInterval</key>
  <integer>30</integer>
  <key>StandardOutPath</key>
  <string>${log_dir_xml}/launchd.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${log_dir_xml}/launchd.stderr.log</string>
</dict>
</plist>
EOF
}

write_plist() {
  require_runner_executable

  local command_string
  command_string="$(printf 'cd %q && %q' "${REPO_ROOT}" "${RUNNER_PATH}")"

  # Every value that ends up inside a `<string>...</string>` element
  # must be XML-escaped. `${LABEL}` is sanitized to `[a-z0-9._-]` and
  # carries no metachars, but the path-derived values can — surface
  # them through `xml_escape`.
  local label_xml command_xml repo_root_xml home_xml log_dir_xml
  label_xml="$(xml_escape "${LABEL}")"
  command_xml="$(xml_escape "${command_string}")"
  repo_root_xml="$(xml_escape "${REPO_ROOT}")"
  home_xml="$(xml_escape "${HOME}")"
  log_dir_xml="$(xml_escape "${LOG_DIR}")"

  {
    print_plist_program_xml "${label_xml}" "${command_xml}" "${repo_root_xml}" "${home_xml}"
    print_plist_lifecycle_xml "${log_dir_xml}"
  } > "${PLIST_PATH}"
}

# The shared checkout root that owns REPO_ROOT's git metadata (the parent of the common git
# dir). Prints it on stdout; any failure explains itself on stderr and exits non-zero.
resolve_shared_checkout_root() {
  local common_raw common_dir git_output git_status
  set +e
  git_output="$(cd "${REPO_ROOT}" && git rev-parse --git-common-dir 2>&1)"
  git_status=$?
  set -e
  if [[ ${git_status} -ne 0 ]]; then
    echo "ERROR: failed to resolve git metadata for ${REPO_ROOT} (git exit ${git_status}):" >&2
    printf '  %s\n' "${git_output}" >&2
    echo "  Check that the path is a git checkout, the working tree is intact, and \`git\` is on PATH." >&2
    exit 1
  fi
  common_raw="${git_output}"
  if [[ "${common_raw}" != /* ]]; then
    common_raw="${REPO_ROOT}/${common_raw}"
  fi
  # Each step is checked explicitly: this function runs inside an OR-list
  # (`|| exit`), where errexit is off, so an unchecked failed `cd` would let
  # `pwd` answer from the wrong directory.
  if ! common_dir="$(cd "${common_raw}" && pwd)"; then
    echo "ERROR: the git metadata directory ${common_raw} reported for ${REPO_ROOT} is not reachable." >&2
    return 1
  fi
  if ! (cd "${common_dir}/.." && pwd); then
    echo "ERROR: the parent of the git metadata directory ${common_dir} (for ${REPO_ROOT}) is not reachable." >&2
    return 1
  fi
}

preflight_runner() {
  # Mirrors `ao-daemon-runner.sh`'s shared-checkout guard. Without
  # this pre-check, `install` happily registers a launchd job whose
  # runner exits with code 3 the moment it launches — operators see
  # `installed=...` and assume success, but no AO process ever
  # starts and the only diagnostic is in the launchd stderr log.
  require_runner_executable
  local shared_root
  shared_root="$(resolve_shared_checkout_root)" || exit "$?"
  if [[ "${REPO_ROOT}" == "${shared_root}" ]]; then
    echo "ERROR: ${REPO_ROOT} is the shared checkout (${shared_root})." >&2
    echo "  AO must run from a non-Dropbox linked worktree, otherwise launchd would" >&2
    echo "  start the runner and ao-daemon-runner.sh would immediately exit 3." >&2
    echo "  Claim a worktree with scripts/worktree-claim.sh and re-run install" >&2
    echo "  from there." >&2
    exit 1
  fi
}

install_agent() {
  preflight_runner
  write_plist
  printf '%s\n' "${LABEL}" > "${LABEL_FILE}"
  launchctl_bootout_if_loaded
  launchctl bootstrap "gui/$(id -u)" "${PLIST_PATH}"
  launchctl kickstart -k "${LAUNCHD_TARGET}"
  echo "installed=${PLIST_PATH}"
  echo "label=${LABEL}"
  echo "logs=${LOG_DIR}"
}

uninstall_agent() {
  launchctl_bootout_if_loaded
  rm -f "${PLIST_PATH}"
  echo "removed=${PLIST_PATH}"
}

status_agent() {
  if [[ -f "${PLIST_PATH}" ]]; then
    echo "plist=${PLIST_PATH}"
  else
    echo "plist=missing"
  fi
  print_launchctl_status
}

main() {
  local cmd="${1:-install}"
  case "${cmd}" in
    install|uninstall|status)
      load_label_context "${cmd}"
      "${cmd}_agent"
      ;;
    *)
      echo "Usage: $0 [install|uninstall|status]" >&2
      exit 1
      ;;
  esac
}

main "$@"
