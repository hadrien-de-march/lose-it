#!/usr/bin/env bash
# Install/uninstall the host-level launchd agent that runs
# ``scripts/runner-self-heal.sh`` every 5 minutes. It relaunches any GitHub
# Actions runner whose launchd job is loaded but whose Listener process has died,
# so a transient disconnect (the 2026-07-19 broker-cert outage) can never leave a
# runner permanently OFFLINE again. Runs on the host regardless of GitHub
# connectivity — the case the workflow-based Runner Health Watchdog can't cover.
# Mirrors install-disk-self-heal-launchd.sh (but the healer is bash-3.2 safe, so
# no bash>=4.4 resolution is needed).
#
# Usage:
#   bash scripts/install-runner-self-heal-launchd.sh [install|uninstall|status]
#
# Env knobs forwarded into the agent (see runner-self-heal.sh):
#   <PREFIX>_RUNNERS_ROOT, else HSTACK_RUNNERS_ROOT — runner pool root, resolved
#     family-wide by host_ci_config.sh (the prefixed name wins; the legacy name
#     stays honored for existing installs). Default ~/VibeCode/ActionsRunners.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The healer is always a sibling of this installer, so the same file works
# whether it lives in QTP ``scripts/`` or hstack ``templates/scripts/``.
HEALER_PATH="${SCRIPT_DIR}/runner-self-heal.sh"
LOG_DIR="${HOME}/.local/var"
INTERVAL_SECONDS="${HSTACK_RUNNER_SELF_HEAL_INTERVAL_SECONDS:-300}"
# The pool root comes from the ONE shared resolver the whole runner family
# sources, never a local read: a root parameterized in a single member
# split-brains the pool (hstack#1502 review / hstack#1503).
# shellcheck source=host_ci_config.sh
source "${SCRIPT_DIR}/host_ci_config.sh"
# Sourcing defines functions only. The pool is resolved inside the `install`
# branch, NOT here: `uninstall` and `status` use no root, and resolving up front
# made both abort whenever the two root names conflicted or the config failed to
# parse — so the one incident where an operator most needs to remove or inspect
# the loaded job was the one where the tool refused to run (hstack#1508 review
# HIGH).
# The prefix the healer must resolve the pool root under at RUNTIME, persisted
# into the plist below: a launchd-started healer has no checkout context, so
# without it the healer defaults to HSTACK and a consumer pool under
# <PREFIX>_RUNNERS_ROOT would be invisible to it — the same reinstall trap #1502
# fixed for the heartbeat. resolve_runner_pool_root set it (via
# resolve_runner_pool_env_prefix) from .hstack.yaml, so this installer no longer
# needs to resolve full repo identity just to learn the prefix, and it can no
# longer persist HSTACK on a consumer host merely because the installing shell
# happened to carry no prefix in its environment (hstack#1508 review HIGH).
#
# The PREFIX alone is resolved here, before the label, because the launchd label
# is pool-scoped and every subcommand needs it. Persisting a per-pool prefix into
# a job whose Label (and therefore PLIST_PATH) was FIXED left two isolated pools
# on one host sharing a single launchd job: installing the second healer unloaded
# and overwrote the first, so only the last pool installed was ever healed
# (hstack#1508 review HIGH). Resolving the prefix cannot abort `uninstall` and
# `status` for the reason the ROOT resolution did — it never compares the two
# root names, so a root CONFLICT still leaves both subcommands usable; only an
# unparseable .hstack.yaml stops them, and naming the pool in the environment
# gets past that.
if ! resolve_runner_pool_env_prefix; then
  echo "ERROR: cannot resolve this host's runner-pool env prefix, and the launchd label of the self-heal job is derived from it — so which job to install, remove or inspect is unknown. Set HOST_CI_ENV_PREFIX (or HSTACK_HOST_CI_ENV_PREFIX) to name the pool explicitly and re-run; refusing to guess" >&2
  exit 1
fi
# The DEFAULT pool keeps the historical label verbatim, so hosts that installed
# before this change are untouched and need no migration; only a non-default pool
# gets a distinct label, and before this PR such a pool could not be installed
# correctly at all (the root was not parameterized).
LABEL="com.hstack.runner-self-heal"
# The log basename is scoped with the label. Pool-specific jobs writing to ONE
# pair of log files cannot be told apart afterwards: the healer's messages name
# runners, and two pools can hold same-named runners, so a failure could not be
# attributed to a pool from the logs alone (hstack#1508 review MEDIUM).
LOG_BASENAME="runner-self-heal"
if [[ "${RUNNER_POOL_ENV_PREFIX}" != "HSTACK" ]]; then
  if ! LABEL_SUFFIX="$(printf '%s' "${RUNNER_POOL_ENV_PREFIX}" | LC_ALL=C tr '[:upper:]' '[:lower:]')"; then
    echo "ERROR: failed to build the pool-scoped launchd label from prefix '${RUNNER_POOL_ENV_PREFIX}'; refusing to fall back to the shared label, which would overwrite another pool's job" >&2
    exit 1
  fi
  LABEL="${LABEL}.${LABEL_SUFFIX}"
  LOG_BASENAME="${LOG_BASENAME}.${LABEL_SUFFIX}"
fi
PLIST_PATH="${HOME}/Library/LaunchAgents/${LABEL}.plist"
# The healer is bash-3.2 compatible; /bin/bash is the trusted absolute path.
BASH_BIN="${HSTACK_RUNNER_SELF_HEAL_BASH:-/bin/bash}"

# The other-healer scan and the lock / unload machinery live in sibling helpers.
# shellcheck source=_runner_self_heal_scan.sh
source "${SCRIPT_DIR}/_runner_self_heal_scan.sh"
# shellcheck source=_runner_self_heal_lock_unload.sh
source "${SCRIPT_DIR}/_runner_self_heal_lock_unload.sh"

usage() {
  echo "Usage: bash scripts/install-runner-self-heal-launchd.sh [install|uninstall|status]" >&2
  exit 2
}

# XML-escape a value before it is interpolated into the plist. A path (or any
# dynamic value) containing ``&``, ``<``, ``>`` etc. would otherwise produce
# malformed XML — ``plutil -lint`` would reject it, or worse a value like
# ``a&b`` would silently corrupt the plist. Implemented with ``sed`` rather than
# bash ``${s//&/&amp;}`` on purpose: bash 5.x treats a literal ``&`` in a
# pattern-substitution replacement as the matched text (a 5.0 feature), so the
# pure-bash form escapes correctly under /bin/bash 3.2 but emits ``<lt;`` under a
# Homebrew bash 5.x — a silent cross-version divergence. ``&`` is escaped FIRST
# (``\&`` = a literal ampersand in the sed replacement) so the ``&`` introduced
# for the other entities is never re-escaped.
xml_escape() {
  printf '%s' "$1" | sed \
    -e 's/&/\&amp;/g' \
    -e 's/</\&lt;/g' \
    -e 's/>/\&gt;/g' \
    -e 's/"/\&quot;/g' \
    -e "s/'/\\&apos;/g"
}

# The plist up to and including EnvironmentVariables: what launchd runs and with
# which environment (the pool prefix and root the healer resolves at runtime).
_print_plist_program_xml() {
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$(xml_escape "${LABEL}")</string>
  <key>ProgramArguments</key>
  <array>
    <string>$(xml_escape "${BASH_BIN}")</string>
    <string>$(xml_escape "${HEALER_PATH}")</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>$(xml_escape "${HOME}")</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>HSTACK_HOST_CI_ENV_PREFIX</key>
    <string>$(xml_escape "${RUNNER_POOL_ENV_PREFIX}")</string>
    <key>HSTACK_RUNNERS_ROOT</key>
    <string>$(xml_escape "${RUNNERS_ROOT}")</string>
  </dict>
EOF
}

# The rest of the plist: the schedule and the log paths.
_print_plist_schedule_xml() {
  cat <<EOF
  <key>StartInterval</key>
  <integer>$(xml_escape "${INTERVAL_SECONDS}")</integer>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>RunAtLoad</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>60</integer>
  <key>StandardOutPath</key>
  <string>$(xml_escape "${LOG_DIR}")/$(xml_escape "${LOG_BASENAME}").out.log</string>
  <key>StandardErrorPath</key>
  <string>$(xml_escape "${LOG_DIR}")/$(xml_escape "${LOG_BASENAME}").err.log</string>
</dict>
</plist>
EOF
}

write_plist() {
  mkdir -p "${LOG_DIR}" "${HOME}/Library/LaunchAgents"
  # Generate into a temp SIBLING (same dir => same filesystem => atomic mv) and
  # lint BEFORE swapping it in. A bad dynamic value or a short write can then
  # never destroy an already-loaded plist: the existing file is replaced only
  # after a well-formed one exists on disk.
  local tmp
  tmp="$(mktemp "${PLIST_PATH}.XXXXXX")"
  {
    _print_plist_program_xml
    _print_plist_schedule_xml
  } > "${tmp}"
  if ! plutil -lint "${tmp}" >/dev/null; then
    rm -f "${tmp}"
    echo "ERROR: generated plist failed plutil -lint; leaving ${PLIST_PATH} unchanged" >&2
    exit 1
  fi
  mv "${tmp}" "${PLIST_PATH}"
}

cmd="${1:-install}"
case "${cmd}" in
  install)
    if ! resolve_runner_pool_root; then
      echo "install-runner-self-heal FAILED: cannot resolve the runner-pool root (see host_ci_config diagnostics above)" >&2
      exit 1
    fi
    # The healer refuses a non-absolute pool root at every tick (its
    # ownership check compares against absolute launchd working directories).
    # Enforce the SAME contract HERE, at install time, so a relative override
    # fails loudly now instead of silently baking a root into the plist that
    # makes the installed agent heal NOTHING on every run.
    if [[ "${RUNNERS_ROOT}" != /* ]]; then
      # Name the variable the SHARED resolver actually selected. Saying
      # "HSTACK_RUNNERS_ROOT" on a host whose root came from LOSEIT_RUNNERS_ROOT
      # sends the operator to fix a variable that is not in play; setting the
      # legacy name to a second value is then a split-brain the child refuses
      # (hstack#1508 review round 13 MEDIUM).
      echo "ERROR: ${RUNNER_POOL_ROOT_VAR:-HSTACK_RUNNERS_ROOT} must be an absolute path: got '${RUNNERS_ROOT}' — refusing to install" >&2
      exit 1
    fi
    # ONE healer per host, full stop: install refuses whenever ANY other self-heal
    # healer is present, loaded or backed by a plist, and names it (hstack#1508
    # DECIDED option A; the reasoning sits above _refuse_if_other_healer_loaded).
    #
    # Everything from here to `launchctl load` is the critical section.
    _take_healer_install_lock || exit 1
    _refuse_if_other_healer_loaded
    _refuse_if_other_healer_plist
    # Match the healer's RUNTIME rejection: it refuses a SYMLINK root at every tick
    # (``find "$root"`` with the default -P treats a symlinked root as a file and
    # never descends, so it would heal NOTHING). An ABSOLUTE-but-symlink root
    # passes the absolute check above yet the healer refuses it — install would
    # then report success while every tick exits without healing. Reject it HERE
    # too, so install-time validation matches the runtime contract (hstack#1471).
    # ``[[ -L ]]`` catches both a symlink-to-directory and a dangling symlink,
    # exactly the roots the healer's ``[[ -L ]]`` / ``[[ ! -d ]]`` branches refuse.
    if [[ -L "${RUNNERS_ROOT}" ]]; then
      # Same rule as the relative-root refusal above: name the variable the
      # shared resolver actually selected. Naming the legacy one on a prefixed
      # host sends the operator to set a SECOND root value, which the resolver
      # then refuses as a split-brain (hstack#1508 review round 14 MEDIUM).
      echo "ERROR: ${RUNNER_POOL_ROOT_VAR:-HSTACK_RUNNERS_ROOT} is a symlink: '${RUNNERS_ROOT}' — point it at the physical pool directory (the healer refuses a symlink root at runtime); refusing to install" >&2
      exit 1
    fi
    [[ -x "${HEALER_PATH}" ]] || { echo "ERROR: healer not executable: ${HEALER_PATH}" >&2; exit 1; }
    [[ -x "${BASH_BIN}" ]] || { echo "ERROR: bash not executable: ${BASH_BIN}" >&2; exit 1; }
    # write_plist ATOMICALLY OVERWRITES the target plist, so a pre-existing plist
    # describing a DIFFERENT loaded Label is handled first (hstack#1471, HIGH; the
    # full case analysis sits above _unload_foreign_prior_plist).
    _unload_foreign_prior_plist
    write_plist   # lints + atomically installs the plist
    # Unload any prior instance before reloading. Tolerate ONLY a confirmed
    # not-loaded outcome; a permission/session unload failure must abort so we
    # never ``load`` on top of a job launchd still considers loaded.
    # NO legacy migration here. The guard above refuses whenever a legacy healer
    # is loaded or has a plist, so by this point there is nothing to retire and
    # the whole move-aside / restore / commit dance was unreachable. Retiring a
    # working healer mid-install was the source of the round 6-9 ordering
    # findings; not doing it at all is what removes them (hstack#1508 review
    # round 10). Uninstall keeps the retirement, where there is no replacement to
    # load afterwards and so no window to get wrong.
    safe_unload || exit 1
    if ! launchctl load -w "${PLIST_PATH}"; then
      echo "ERROR: failed to load ${LABEL} from ${PLIST_PATH}" >&2
      exit 1
    fi
    _release_healer_install_lock
    echo "installed ${LABEL} (runs every ${INTERVAL_SECONDS}s, watching ${RUNNERS_ROOT})"
    _report_other_healers
    ;;
  uninstall)
    # The SAME host-wide lock as install. Without it, an uninstall can confirm
    # the job absent, a concurrent install can then write and load a fresh plist,
    # and the `rm -f` below deletes it — leaving a LOADED healer with no plist to
    # unload it by, while uninstall reports success (hstack#1508 review round 10).
    # Both commands mutate the same launchd job, so both must hold the lock.
    _take_healer_install_lock || exit 1
    # DO NOT delete the plist on a real unload failure — removing it would strand
    # a still-loaded job with no file to unload it cleanly.
    safe_unload || exit 1
    rm -f "${PLIST_PATH}"
    echo "uninstalled ${LABEL}"
    # NO retirement of the historical-label job. Deciding it was "ours" meant
    # reading a plist on DISK to speak for a job launchd had already loaded, and
    # a plist edited after the load could make one pool's uninstall remove
    # another pool's only healer. That was the last ownership decision left in
    # this script; removing it closes the class rather than moving it to a fourth
    # call site (hstack#1508 DECIDED option A).
    #
    # `_report_other_healers` below NAMES any such job instead, so removing a
    # pre-pool-scoping predecessor is two commands and a visible instruction,
    # not a silent guess.
    _release_healer_install_lock
    _report_other_healers
    ;;
  status)
    # A nonzero ``launchctl print`` is only "not loaded" when launchd CONFIRMS
    # the service is absent. A permission / bootstrap-domain error is NOT proof
    # of absence — reporting "not loaded" then would hide a still-running job and
    # invite a duplicate load. Distinguish the two and fail loud on the latter.
    status_err="$(mktemp)"
    if launchctl print "gui/$(id -u)/${LABEL}" >/dev/null 2>"${status_err}"; then
      rm -f "${status_err}"
      echo "${LABEL}: loaded"
      _report_other_healers
    elif _launchctl_stderr_says_absent "${status_err}"; then
      rm -f "${status_err}"
      echo "${LABEL}: not loaded"
      _report_other_healers
    else
      # A permission / bootstrap-domain / launchctl error is NOT proof of absence —
      # cannot determine the true state, so report UNKNOWN with the cause and fail
      # loud rather than invent a false "not loaded" that hides a still-running job.
      echo "ERROR: cannot determine ${LABEL} state — status unknown (launchctl print failed):" >&2
      sed 's/^/  /' "${status_err}" >&2
      rm -f "${status_err}"
      exit 1
    fi
    ;;
  *)
    usage
    ;;
esac