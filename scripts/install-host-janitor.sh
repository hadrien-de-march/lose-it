#!/usr/bin/env bash
# install-host-janitor.sh — install/refresh the launchd agent that runs the
# CI janitor sweeps OFF the runner pool (Batch 47). Idempotent: rewrites the
# plist and re-bootstraps the agent; safe to re-run after every change to
# host-janitor-tick.sh's schedule or logging (script CONTENT changes need no
# reinstall — launchd invokes the script from the main clone on every tick).
#
# This installer only INSTALLS. It never runs a tick itself.
set -euo pipefail

# Repo identity (slug → launchd label + log names) resolves from the consuming
# repo's .hstack.yaml via the shared resolver — no donor tokens in canonical.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=host_ci_config.sh
source "${SCRIPT_DIR}/host_ci_config.sh"
HOST_CI_SCRIPT_DIR="${SCRIPT_DIR}"
if ! resolve_host_ci_config; then
  echo "install-host-janitor FAILED: cannot resolve repo identity (see host_ci_config diagnostics above)" >&2
  exit 1
fi
PLIST_LABEL="${HOST_CI_LABEL_PREFIX}ci-janitor-fallback"
PLIST_PATH="${HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist"
LOG_FILE="${HOME}/Library/Logs/${HOST_CI_SLUG}-ci-janitor-fallback.log"
GH_QUOTA_DIR="${HOST_CI_REPO_ROOT}/.safety-hooks/gh-only"
DAEMON_PATH="${GH_QUOTA_DIR}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
# The launchd agent points at the tick script in THIS checkout's scripts/ dir.
# Run the installer FROM the long-lived main clone (worktrees come and go; the
# agent must survive them and always run the merged tick script) — the summary
# below echoes the resolved path so a worktree-run mistake is visible.
TICK_SCRIPT="${SCRIPT_DIR}/host-janitor-tick.sh"
# The operator's own gui session on this single-operator host (the same uid
# the runner fleet and deploy tooling assume).
LAUNCHD_DOMAIN="gui/$(id -u)"

is_linked_worktree() {
  local checkout_root="$1" git_dir common_dir git_probe_err
  git_probe_err="$(mktemp)"
  if ! git_dir="$(git -C "${checkout_root}" rev-parse --path-format=absolute --git-dir 2>"${git_probe_err}")"; then
    printf 'install-host-janitor FAILED: cannot inspect Git directory for checkout %s; refusing to persist an unverified launchd path\n' \
      "${checkout_root}" >&2
    sed 's/^/git stderr: /' "${git_probe_err}" >&2
    rm -f "${git_probe_err}"
    return 2
  fi
  if ! common_dir="$(git -C "${checkout_root}" rev-parse --path-format=absolute --git-common-dir 2>"${git_probe_err}")"; then
    printf 'install-host-janitor FAILED: cannot inspect Git common directory for checkout %s; refusing to persist an unverified launchd path\n' \
      "${checkout_root}" >&2
    sed 's/^/git stderr: /' "${git_probe_err}" >&2
    rm -f "${git_probe_err}"
    return 2
  fi
  rm -f "${git_probe_err}"
  [[ "${git_dir}" != "${common_dir}" ]]
}

xml_escape() {
  # Dynamic paths/labels are XML text nodes. Escape them with the standard
  # library rather than shell substitutions whose replacement ordering can
  # double-escape ampersands.
  python3 - "${1}" <<'PY'
import html
import sys

sys.stdout.write(html.escape(sys.argv[1], quote=False))
PY
}

render_plist() {
  local output_path="$1" label_xml tick_xml log_xml path_xml root_xml
  label_xml="$(xml_escape "${PLIST_LABEL}")"
  tick_xml="$(xml_escape "${TICK_SCRIPT}")"
  log_xml="$(xml_escape "${LOG_FILE}")"
  path_xml="$(xml_escape "${DAEMON_PATH}")"
  root_xml="$(xml_escape "${HOST_CI_REPO_ROOT}")"
  {
    _janitor_plist_program "${label_xml}" "${tick_xml}" "${path_xml}" "${root_xml}"
    _janitor_plist_schedule "${log_xml}"
  } > "${output_path}"
}

# The plist's preamble, label, program and working directory (render_plist;
# arguments are XML-escaped). WorkingDirectory is the checkout root, so a tick
# never runs from launchd's default cwd "/" (hstack#5809).
_janitor_plist_program() {
  local label_xml="$1" tick_xml="$2" path_xml="$3" root_xml="$4"
  cat <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${label_xml}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${tick_xml}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${root_xml}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${path_xml}</string>
    <key>HSTACK_GH_CLASS</key>
    <string>default</string>
  </dict>
PLIST
}

# The plist's schedule and log keys, closing the document (render_plist).
_janitor_plist_schedule() {
  local log_xml="$1"
  cat <<PLIST
  <key>StartInterval</key>
  <!-- 180s (2026-07-12): tightened from 600s so the off-pool janitor preempts a
       superseded in-progress Main CI run within ~3 min. The push-triggered "Main
       CI Supersede Cancel" workflow is the fast (seconds) layer when the light
       pool has headroom; this launchd tick is the backstop, so its cadence sets
       the worst-case preemption latency. A tick is a ~20s gh-api pass and takes
       a single-owner mkdir lock, so overlapping ticks self-skip. -->
  <integer>180</integer>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>RunAtLoad</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${log_xml}</string>
  <key>StandardErrorPath</key>
  <string>${log_xml}</string>
</dict>
</plist>
PLIST
}

install_plist_atomically() {
  local candidate_path="$1" destination_path="$2"
  if ! plutil -lint "${candidate_path}" >/dev/null; then
    echo "install-host-janitor FAILED: generated plist candidate ${candidate_path} does not lint; preserving ${destination_path}" >&2
    return 1
  fi
  # The candidate is created beside the destination, so rename is atomic and a
  # reader can observe only the old valid plist or the new valid plist.
  mv -f "${candidate_path}" "${destination_path}"
}

[[ -f "${TICK_SCRIPT}" ]] || {
  echo "install-host-janitor FAILED: tick script not found at ${TICK_SCRIPT} — host-janitor-tick.sh must sit next to this installer" >&2
  exit 1
}
temporary_checkout=0
case "${TICK_SCRIPT}" in
  "${TMPDIR:-/tmp}"*|/tmp/*|/private/tmp/*) temporary_checkout=1 ;;
esac
worktree_probe_rc=0
is_linked_worktree "${SCRIPT_DIR}" || worktree_probe_rc=$?
case "${worktree_probe_rc}" in
  0) temporary_checkout=1 ;;
  1) ;;
  *) exit "${worktree_probe_rc}" ;;
esac
if [[ "${temporary_checkout}" -eq 1 ]]; then
  echo "install-host-janitor WARNING: ${TICK_SCRIPT} looks like a TEMPORARY checkout (linked worktree/tmp) — the launchd agent will break when it is pruned. Re-run this installer from the long-lived main clone." >&2
fi

[[ -x "${GH_QUOTA_DIR}/gh" && -f "${GH_QUOTA_DIR}/../bin/gh_quota_floor.py" \
   && -f "${GH_QUOTA_DIR}/../bin/gh_quota_argv.py" ]] || {
  echo "install-host-janitor FAILED: quota shim incomplete at ${GH_QUOTA_DIR}; sync safety hooks before installing" >&2
  exit 1
}
mkdir -p "${HOME}/Library/LaunchAgents" "$(dirname "${LOG_FILE}")"

PLIST_CANDIDATE="$(mktemp "${PLIST_PATH}.tmp.XXXXXX")"
cleanup_plist_candidate() {
  if [[ -n "${PLIST_CANDIDATE:-}" ]]; then
    rm -f "${PLIST_CANDIDATE}"
  fi
}
trap cleanup_plist_candidate EXIT
render_plist "${PLIST_CANDIDATE}"
install_plist_atomically "${PLIST_CANDIDATE}" "${PLIST_PATH}"
PLIST_CANDIDATE=""

# A persisted per-label disable (`launchctl disable`, which SURVIVES reboots)
# silently suppresses RunAtLoad/StartInterval: the plist sits installed but the
# agent never fires again after the next reboot — the silent-death mode that
# left the janitor unloaded across the 2026-07-07 reboot. `enable` clears any
# such override and is a no-op when none exists; run it unconditionally so a
# forgotten disable can never outlive a reinstall.
launchctl enable "${LAUNCHD_DOMAIN}/${PLIST_LABEL}"
# bootout of a not-yet-loaded agent fails by design — that IS the idempotent
# first-install path. Every other failure (permissions/domain corruption) is
# fatal and its original diagnostic must survive.
bootout_err="$(mktemp)"
if ! launchctl bootout "${LAUNCHD_DOMAIN}/${PLIST_LABEL}" 2>"${bootout_err}"; then
  if grep -Eiq 'could not find service|service.*not found|no such process' "${bootout_err}"; then
    echo "install-host-janitor: ${LAUNCHD_DOMAIN}/${PLIST_LABEL} was not loaded yet (first install)"
  else
    echo "install-host-janitor FAILED: launchctl bootout ${LAUNCHD_DOMAIN}/${PLIST_LABEL} failed:" >&2
    sed 's/^/launchctl stderr: /' "${bootout_err}" >&2
    rm -f "${bootout_err}"
    exit 1
  fi
fi
rm -f "${bootout_err}"
launchctl bootstrap "${LAUNCHD_DOMAIN}" "${PLIST_PATH}"

echo "install-host-janitor: installed and bootstrapped ${LAUNCHD_DOMAIN}/${PLIST_LABEL}"
echo "  plist: ${PLIST_PATH}"
echo "  tick:  ${TICK_SCRIPT} (every 180s + at load)"
echo "  log:   ${LOG_FILE}"
echo "verify with:"
echo "  launchctl print ${LAUNCHD_DOMAIN}/${PLIST_LABEL} | head -25 && tail -40 ${LOG_FILE}"
