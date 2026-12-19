#!/usr/bin/env bash
# install-ci-heartbeat.sh — install/refresh the launchd agent that runs the CI
# health heartbeat every 60s. Companion to install-host-janitor.sh: same
# single-operator host, same "agent points at the MAIN clone so git pull ships
# content updates" contract.
#
# WHY vendored: ci-heartbeat.sh was host-local infra
# (~/VibeCode/ActionsRunners/loseit-ci-heartbeat/) for months — not in git, not
# reviewed, not backed up. It went un-remediating through the 2026-07-07 reboot
# (silently) and only its logs survived. It also carries the §9 janitor
# self-heal and §10 burst-runner over-subscription governor added 2026-07-11
# after a load-167 thrash. Living in the repo makes it reviewable, tested
# (test_ci_heartbeat_governor.py), and recoverable after a runner reinstall.
#
# This installer only INSTALLS. It never runs a tick itself. Script CONTENT
# changes need no reinstall — launchd invokes the script from the main clone on
# every tick; reinstall only when the plist (schedule, paths, env) changes.
set -euo pipefail

# Repo identity (slug → launchd label + state-dir name) resolves from the
# consuming repo's .hstack.yaml via the shared resolver — no donor tokens.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=host_ci_config.sh
source "${SCRIPT_DIR}/host_ci_config.sh"
HOST_CI_SCRIPT_DIR="${SCRIPT_DIR}"
if ! resolve_host_ci_config; then
  echo "install-ci-heartbeat FAILED: cannot resolve repo identity (see host_ci_config diagnostics above)" >&2
  exit 1
fi
PLIST_LABEL="${HOST_CI_LABEL_PREFIX}ci-heartbeat"
PLIST_PATH="${HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist"
# The launchd agent points at the heartbeat in THIS checkout's scripts/ dir.
# Run the installer FROM the long-lived main clone (worktrees come and go; the
# agent must survive them and always run the merged heartbeat script) — the
# summary below echoes the resolved path, and a temp-checkout run warns loud.
HEARTBEAT_SCRIPT="${SCRIPT_DIR}/ci-heartbeat.sh"
GH_QUOTA_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)/.safety-hooks/gh-only"
if [[ ! -x "${GH_QUOTA_DIR}/gh" || ! -f "${GH_QUOTA_DIR}/../bin/gh_quota_floor.py" \
      || ! -f "${GH_QUOTA_DIR}/../bin/gh_quota_argv.py" ]]; then
  echo "install-ci-heartbeat FAILED: quota shim is incomplete at ${GH_QUOTA_DIR}; enable templates.safety_hooks and sync this checkout before installing the service." >&2
  exit 1
fi
# The heartbeat's STATE dir (status.json, heartbeat.log, stamps, tw-assassin.py,
# zombie-allowlist.txt, the §10 .thrash-ticks counter, the .governor-disabled
# kill-switch). Host-local by design — logs and runtime state do not belong in
# git. Must mirror the heartbeat's own HB_DIR derivation exactly.
# RUNNERS_ROOT is the pool root for the WHOLE runner family, so it is resolved
# by the ONE shared resolver every member sources rather than read here:
# parameterizing it in a single member split-brains the pool, which is why an
# earlier attempt was reverted (hstack#1502 review, now family-wide via
# hstack#1503). This installer must derive the SAME state dir the heartbeat will.
if ! resolve_runner_pool_root; then
  echo "install-ci-heartbeat FAILED: cannot resolve the runner-pool root (see host_ci_config diagnostics above)" >&2
  exit 1
fi
# A RELATIVE pool-root override would resolve against the CURRENT
# working directory, which differs between this installer run and the launchd
# agent's (launchd starts the heartbeat from `/`). The two would then compute
# DIFFERENT state dirs from the "same" override and silently diverge. Refuse
# anything that is not absolute. The refusal names RUNNER_POOL_ROOT_VAR — the
# variable the shared resolver actually selected — never the legacy name
# unconditionally: on a host whose root came from <PREFIX>_RUNNERS_ROOT that
# would send the operator to fix a variable that is not in play, and setting the
# legacy name to a second value is then the split-brain the resolver refuses
# (hstack#1508 review round 17 MEDIUM).
case "${RUNNERS_ROOT}" in
  /*) ;;
  *)
    echo "install-ci-heartbeat FAILED: ${RUNNER_POOL_ROOT_VAR:-HSTACK_RUNNERS_ROOT}='${RUNNERS_ROOT}' is not an absolute path — install-time and launchd resolve it from different working directories, so the state dir would silently diverge. Set an absolute path." >&2
    exit 1
    ;;
esac
_ov_state="${HOST_CI_ENV_PREFIX}_CI_HEARTBEAT_STATE_DIR"
STATE_DIR="${!_ov_state:-${RUNNERS_ROOT}/${HOST_CI_SLUG}-ci-heartbeat}"
# A RELATIVE ${_ov_state} override BYPASSES the RUNNERS_ROOT
# guard above: the default STATE_DIR inherits the (already-absolute) RUNNERS_ROOT,
# but an explicit relative override would be created relative to THIS installer's
# working directory, while the launchd agent (and the heartbeat's own HB_DIR)
# resolve it from `/` — so the advertised/created state dir would diverge from
# the one the running heartbeat uses. Refuse anything not absolute, exactly as
# the heartbeat's own HB_DIR guard does.
case "${STATE_DIR}" in
  /*) ;;
  *)
    echo "install-ci-heartbeat FAILED: ${_ov_state}='${STATE_DIR}' is not an absolute path — install-time and launchd resolve it from different working directories, so the state dir would silently diverge. Set an absolute path." >&2
    exit 1
    ;;
esac
# The operator's own gui session on this single-operator host (the same uid
# the runner fleet, deploy tooling, and install-host-janitor.sh assume).
LAUNCHD_DOMAIN="gui/$(id -u)"

[[ -f "${HEARTBEAT_SCRIPT}" ]] || {
  echo "install-ci-heartbeat FAILED: heartbeat script not found at ${HEARTBEAT_SCRIPT} — ci-heartbeat.sh must sit next to this installer" >&2
  exit 1
}
# Disposable-checkout guard (round-14 MEDIUM 3). The launchd agent points at
# HEARTBEAT_SCRIPT forever, so installing from a checkout that later gets pruned
# strands the agent silently. The old path list matched only tmp dirs and a
# capitalized `/Worktrees/`, missing common disposable shapes: a GitHub Actions
# `_work` tree, a lowercase/arbitrarily-named git worktree. Match the known-
# disposable path shapes AND, robustly, detect a git WORKTREE by its `.git` — a
# worktree checkout has a `.git` FILE (a `gitdir: …` pointer), whereas a normal
# clone has a `.git` DIRECTORY; a worktree can live under ANY name, so a path
# pattern alone cannot catch it. FAIL LOUD (hstack#1494): a warning did NOT stop
# the bootstrap, so the plist still landed inside the slot and launchd points at
# it forever — the moment the slot is released or pruned the heartbeat self-heal
# layer goes silently offline (exactly the hidden-failure class the standards
# forbid). Refuse the install instead, naming the path. The one escape hatch —
# <PREFIX>_ALLOW_DISPOSABLE_CI_HEARTBEAT=1 — downgrades the refusal to a warning
# for a genuinely stable but unusually-named layout that trips the detector.
#
# PREFIX is repo.env_var_prefix (HOST_CI_ENV_PREFIX), the same seam every other
# operational override in this family reads (hstack#1502): the escape hatch was
# left spelled HSTACK_* there, so on a consumer host the ONE way past this
# refusal was to set the meta-tool prefix, which leaks hstack namespace into that
# repo operational contract (hstack#1493 Part A residue). For hstack itself the
# derived name is byte-identical, so no hstack host changes behaviour. A consumer
# host that had set the old HSTACK_* spelling is not silently ignored: the
# refusal below names the variable this installer actually reads, so the operator
# is told the right name instead of retrying a dead one.
_ov_disposable="${HOST_CI_ENV_PREFIX}_ALLOW_DISPOSABLE_CI_HEARTBEAT"
_hb_disposable=0
case "${HEARTBEAT_SCRIPT}" in
  "${TMPDIR:-/tmp}"*|*/Worktrees/*|*/worktrees/*|/tmp/*|/private/tmp/*|*/_work/*)
    _hb_disposable=1 ;;
esac
_hb_checkout_dir="$(cd "$(dirname "${HEARTBEAT_SCRIPT}")/.." 2>/dev/null && pwd)" || _hb_checkout_dir=""
if [[ "${_hb_disposable}" -eq 0 && -n "${_hb_checkout_dir}" && -f "${_hb_checkout_dir}/.git" ]]; then
  _hb_disposable=1  # `.git` is a FILE → this checkout is a git worktree
fi
if [[ "${_hb_disposable}" -eq 1 ]]; then
  if [[ "${!_ov_disposable:-0}" == "1" ]]; then
    echo "install-ci-heartbeat WARNING: ${HEARTBEAT_SCRIPT} looks like a TEMPORARY checkout (tmp dir, git worktree, or CI _work tree); installing anyway because ${_ov_disposable}=1 — the launchd agent will break if this checkout is pruned." >&2
  else
    echo "install-ci-heartbeat FAILED: ${HEARTBEAT_SCRIPT} sits in a TEMPORARY checkout (tmp dir, git worktree, or CI _work tree); the launchd agent would point here forever and go silently offline the moment this checkout is pruned. Re-run this installer from the long-lived main clone, or set ${_ov_disposable}=1 to override for a genuinely stable but unusually-named layout." >&2
    exit 1
  fi
fi

mkdir -p "${HOME}/Library/LaunchAgents" "${STATE_DIR}"

# Persist the overrides that shaped THIS install into the agent's own
# environment: launchd starts the heartbeat with a minimal env, so an override
# honored only at install time (e.g. a custom state dir advertised and created
# below) would silently diverge from the path the running heartbeat recomputes.
# The state-dir OPERATIONAL override carries the consumer's env_var_prefix
# (${_ov_state}, i.e. <PREFIX>_CI_HEARTBEAT_STATE_DIR — the exact name the running
# heartbeat re-reads); the shared runner-pool root is persisted under BOTH names
# the resolver honors, HSTACK_RUNNERS_ROOT and <PREFIX>_RUNNERS_ROOT (hstack#1503). The identity-bootstrap HSTACK_HOST_CI_* overrides stay
# HSTACK_*-namespaced (read BEFORE the prefix is known). HSTACK_HOST_CI_ENV_PREFIX
# MUST be persisted too: on a .hstack.yaml-less env-only install the launched
# heartbeat has no file to re-derive the prefix from, so without it every
# operational override would resolve under an EMPTY prefix and the tick would
# fail loud forever (hstack#1502 review HIGH).
xml_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
# The pool root is persisted under BOTH names the resolver honors, and the value
# read here is the resolver's OUTPUT (resolve_runner_pool_root exports the root it
# selected under both names) — NOT whatever raw override the installing shell
# happened to carry. Persisting only the ambient HSTACK_RUNNERS_ROOT meant a host
# whose pool came from <PREFIX>_RUNNERS_ROOT, or from the default, persisted
# NOTHING, so the launchd heartbeat re-derived a root the installer had not
# validated (hstack#1508 review HIGH). Only one name is emitted when the prefix IS
# HSTACK: two identical <key> entries would make plutil reject the plist AFTER the
# installer already replaced the working one.
_pool_root_vars=(HSTACK_RUNNERS_ROOT)
if [[ "${RUNNER_POOL_ENV_PREFIX}" != "HSTACK" ]]; then
  _pool_root_vars+=("${RUNNER_POOL_ENV_PREFIX}_RUNNERS_ROOT")
fi
EXTRA_ENV_XML=""
for _var in "${_ov_state}" "${_pool_root_vars[@]}" \
    HSTACK_HOST_CI_REPO HSTACK_HOST_CI_SLUG HSTACK_HOST_CI_GH_USER \
    HSTACK_HOST_CI_RUNNER_PLIST_OWNERS HSTACK_HOST_CI_ENV_PREFIX; do
  _val="$(eval "printf '%s' \"\${${_var}:-}\"")"
  [[ -n "${_val}" ]] || continue
  EXTRA_ENV_XML="${EXTRA_ENV_XML}    <key>${_var}</key>
    <string>$(xml_escape "${_val}")</string>
"
done

# Every dynamic value interpolated into the plist heredoc must be XML-escaped,
# not just EXTRA_ENV_XML: a state dir like `/tmp/hb&logs` (or a slug/path with
# `<`/`>`) would otherwise produce a plist that plutil rejects AFTER the
# installer already overwrote the previous one, leaving no loadable agent.
PLIST_LABEL_XML="$(xml_escape "${PLIST_LABEL}")"
HEARTBEAT_SCRIPT_XML="$(xml_escape "${HEARTBEAT_SCRIPT}")"
STATE_DIR_XML="$(xml_escape "${STATE_DIR}")"
GH_QUOTA_DIR_XML="$(xml_escape "${GH_QUOTA_DIR}")"

# Generate into a temp sibling and lint THAT, promoting it onto the live plist
# only after a clean lint. A direct `cat > "${PLIST_PATH}"` truncates the live
# agent's plist BEFORE generation+lint succeed, so a generation bug or a bad
# escape would leave NO loadable agent behind — the silent-death mode this
# installer exists to prevent. The temp sits in the same dir so the promote is
# an atomic same-filesystem rename; on any lint/rename failure the temp is
# removed and the existing plist is left untouched.
PLIST_TMP="${PLIST_PATH}.tmp.$$"
cat > "${PLIST_TMP}" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_LABEL_XML}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${HEARTBEAT_SCRIPT_XML}</string>
  </array>
  <key>StartInterval</key>
  <integer>60</integer>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>RunAtLoad</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>30</integer>
  <key>StandardOutPath</key>
  <string>${STATE_DIR_XML}/launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>${STATE_DIR_XML}/launchd.err.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${GH_QUOTA_DIR_XML}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>HSTACK_GH_CLASS</key>
    <string>default</string>
${EXTRA_ENV_XML}  </dict>
</dict>
</plist>
PLIST

if ! plutil -lint "${PLIST_TMP}" >/dev/null; then
  rm -f "${PLIST_TMP}"
  echo "install-ci-heartbeat FAILED: generated plist does not lint (temp ${PLIST_TMP} removed; existing ${PLIST_PATH} left intact)" >&2
  exit 1
fi
if ! mv "${PLIST_TMP}" "${PLIST_PATH}"; then
  rm -f "${PLIST_TMP}"
  echo "install-ci-heartbeat FAILED: could not promote linted plist onto ${PLIST_PATH}" >&2
  exit 1
fi

# A persisted per-label disable (`launchctl disable`, which SURVIVES reboots)
# silently suppresses RunAtLoad/StartInterval: the plist sits installed but the
# agent never fires again after the next reboot — the exact silent-death mode
# of the 2026-07-07 outage. `enable` clears any such override and is a no-op
# when none exists; run it unconditionally so a forgotten disable can never
# outlive a reinstall.
launchctl enable "${LAUNCHD_DOMAIN}/${PLIST_LABEL}"
# bootout of a not-yet-loaded agent fails by design — that IS the idempotent
# first-install path, and it is the ONLY tolerated bootout failure. macOS
# reports absence as ESRCH: rc 3 and/or "No such process"/"Could not find
# service". Any OTHER failure (permission, bad domain) is surfaced loud and
# aborts BEFORE bootstrap, so its cause is not masked by a secondary
# bootstrap-time error.
bootout_err="$(launchctl bootout "${LAUNCHD_DOMAIN}/${PLIST_LABEL}" 2>&1)" && bootout_rc=0 || bootout_rc=$?
if [[ "${bootout_rc}" -ne 0 ]]; then
  case "${bootout_rc}:${bootout_err}" in
    3:*|*"No such process"*|*"Could not find service"*|*"could not find service"*) ;;
    *)
      echo "install-ci-heartbeat FAILED: launchctl bootout ${LAUNCHD_DOMAIN}/${PLIST_LABEL} failed (rc=${bootout_rc}): ${bootout_err:-<no stderr>} — not the benign not-loaded case; refusing to bootstrap over an unknown launchd state" >&2
      exit 1
      ;;
  esac
fi
# The old agent was already booted out above, so a bootstrap failure leaves the
# heartbeat UNLOADED — the 60s self-heal daemon is OFFLINE until an operator
# intervenes. A bare `set -e` would abort here with no context, so capture the
# rc + stderr and emit an actionable recovery diagnostic naming the unloaded
# state and the exact command to re-run.
bootstrap_err="$(launchctl bootstrap "${LAUNCHD_DOMAIN}" "${PLIST_PATH}" 2>&1)" && bootstrap_rc=0 || bootstrap_rc=$?
if [[ "${bootstrap_rc}" -ne 0 ]]; then
  echo "install-ci-heartbeat FAILED: launchctl bootstrap ${LAUNCHD_DOMAIN} ${PLIST_PATH} failed (rc=${bootstrap_rc}): ${bootstrap_err:-<no stderr>} — the previous agent was already booted out, so the CI heartbeat is now left UNLOADED and the 60s self-heal daemon is OFFLINE. Re-run to recover: launchctl bootstrap ${LAUNCHD_DOMAIN} ${PLIST_PATH}" >&2
  exit 1
fi

echo "install-ci-heartbeat: installed and bootstrapped ${LAUNCHD_DOMAIN}/${PLIST_LABEL}"
echo "  plist:  ${PLIST_PATH}"
echo "  script: ${HEARTBEAT_SCRIPT} (every 60s + at load)"
echo "  state:  ${STATE_DIR} (status.json, heartbeat.log, .thrash-ticks, .governor-disabled)"
echo "verify with:"
echo "  launchctl print ${LAUNCHD_DOMAIN}/${PLIST_LABEL} | head -25 && tail -5 ${STATE_DIR}/heartbeat.log"
