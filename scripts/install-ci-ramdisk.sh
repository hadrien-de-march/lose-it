#!/bin/bash
# install-ci-ramdisk.sh — install the LaunchAgent that maintains the CI
# RAM-disk scratch (ci-ramdisk.sh). Mirrors install-ci-heartbeat.sh: the
# agent points at the LONG-LIVED clone so `git pull` ships script updates,
# and repo identity resolves through the shared host_ci_config.sh resolver —
# no donor tokens baked into this file.
#
# Idempotent — safe to re-run. RunAtLoad creates the RAM disk (or the
# on-disk fallback, when `scratch.ramdisk_mb` is 0) at boot; the interval
# below self-heals if the agent ever disappears.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=host_ci_config.sh
source "${SCRIPT_DIR}/host_ci_config.sh"
HOST_CI_SCRIPT_DIR="${SCRIPT_DIR}"
if ! resolve_host_ci_config; then
  echo "install-ci-ramdisk FAILED: cannot resolve repo identity (see host_ci_config diagnostics above)" >&2
  exit 1
fi
if ! resolve_runner_pool_root; then
  echo "install-ci-ramdisk FAILED: cannot resolve the runner-pool root (see host_ci_config diagnostics above)" >&2
  exit 1
fi

PLIST_LABEL="${HOST_CI_LABEL_PREFIX}ci-ramdisk"
PLIST_PATH="${HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist"
LAUNCHD_DOMAIN="gui/$(id -u)"
RAMDISK_SCRIPT="${SCRIPT_DIR}/ci-ramdisk.sh"
STATE_DIR="${RUNNERS_ROOT}/${HOST_CI_SLUG}-ci-ramdisk"
TICK_SECONDS="${CI_RAMDISK_TICK_SECONDS:-300}"

[[ -f "${RAMDISK_SCRIPT}" ]] || {
  echo "install-ci-ramdisk FAILED: script not found at ${RAMDISK_SCRIPT} — ci-ramdisk.sh must sit next to this installer" >&2
  exit 1
}

# Disposable-checkout guard: the agent points at RAMDISK_SCRIPT forever, so
# installing from a checkout that later gets pruned (a git worktree, a tmp
# dir, a CI _work tree) strands the agent silently. A `.git` FILE (a
# `gitdir: …` pointer) means this checkout is a worktree, not a normal
# clone, whatever it is named.
_checkout_dir="$(cd "${SCRIPT_DIR}/.." 2>/dev/null && pwd)" || _checkout_dir=""
_ov_disposable="${HOST_CI_ENV_PREFIX}_ALLOW_DISPOSABLE_CI_RAMDISK"
_disposable=0
case "${RAMDISK_SCRIPT}" in
  "${TMPDIR:-/tmp}"*|*/Worktrees/*|*/worktrees/*|/tmp/*|/private/tmp/*|*/_work/*)
    _disposable=1 ;;
esac
[[ "${_disposable}" -eq 0 && -n "${_checkout_dir}" && -f "${_checkout_dir}/.git" ]] && _disposable=1
if [[ "${_disposable}" -eq 1 ]]; then
  if [[ "${!_ov_disposable:-0}" == "1" ]]; then
    echo "install-ci-ramdisk WARNING: ${RAMDISK_SCRIPT} looks like a TEMPORARY checkout; installing anyway because ${_ov_disposable}=1 — the launchd agent will break if this checkout is pruned." >&2
  else
    echo "install-ci-ramdisk FAILED: ${RAMDISK_SCRIPT} sits in a TEMPORARY checkout (tmp dir, git worktree, or CI _work tree); the launchd agent would point here forever and go silently offline the moment this checkout is pruned. Re-run from the long-lived main clone, or set ${_ov_disposable}=1 to override." >&2
    exit 1
  fi
fi

mkdir -p "${HOME}/Library/LaunchAgents" "${STATE_DIR}"

cat > "${PLIST_PATH}" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${RAMDISK_SCRIPT}</string>
  </array>
  <key>StartInterval</key>
  <integer>${TICK_SECONDS}</integer>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>RunAtLoad</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>60</integer>
  <key>StandardOutPath</key>
  <string>${STATE_DIR}/launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>${STATE_DIR}/launchd.err.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
</dict>
</plist>
PLIST

plutil -lint "${PLIST_PATH}" >/dev/null || {
  echo "install-ci-ramdisk FAILED: generated plist ${PLIST_PATH} does not lint" >&2
  exit 1
}
# bootout of a not-yet-loaded agent fails by design — the idempotent first-install path.
launchctl bootout "${LAUNCHD_DOMAIN}/${PLIST_LABEL}" 2>/dev/null || true
launchctl bootstrap "${LAUNCHD_DOMAIN}" "${PLIST_PATH}"
launchctl kickstart -k "${LAUNCHD_DOMAIN}/${PLIST_LABEL}"
echo "install-ci-ramdisk: loaded ${PLIST_LABEL} (RunAtLoad + ${TICK_SECONDS}s self-heal), scratch at ${HOME}/ci-scratch/tmp"
