#!/usr/bin/env bash
# Install / uninstall / status for a root LaunchDaemon that raises this
# CI-host Mac's IPv4 ephemeral-port ceiling and shortens TIME_WAIT.
#
# Why this exists:
#   A busy hstack CI host runs a self-hosted runner fleet + Colima Docker
#   + agent daemons, which collectively open hundreds of short-lived IPv4
#   connections per second. macOS ships only 16,384 ephemeral ports
#   (49152-65535) with a ~30s TIME_WAIT, so under this load every port
#   lands in TIME_WAIT and new outbound IPv4 connect() calls fail with
#   EADDRNOTAVAIL ("Can't assign requested address"). IPv6 has a separate
#   pool and keeps working, so the symptom masquerades as "the network is
#   down" on IPv4-only paths (home Wi-Fi, some VPNs) while IPv6 hosts look
#   fine. See docs/self_hosted_runner_setup.md "IPv4 ephemeral-port
#   exhaustion".
#
# Unlike every other hstack launchd artifact (user LaunchAgents under
# ~/Library/LaunchAgents in the gui/<uid> domain), this MUST be a root
# LaunchDaemon in /Library/LaunchDaemons / the `system` domain, because
# `sysctl -w` requires root and the tuning must apply host-wide at boot.
# RunAtLoad fires sysctl at every boot (the runtime `sysctl -w` values do
# not survive a reboot on their own), and StartInterval re-asserts them
# every NET_TUNING_REAPPLY_SECS so a drift — a peer tool or a stale daemon
# re-pinning a longer MSL — cannot silently revert the fix for days.
#
# Usage:
#   sudo bash scripts/install-net-tuning-launchd.sh install
#   sudo bash scripts/install-net-tuning-launchd.sh uninstall
#   bash scripts/install-net-tuning-launchd.sh status
#   bash scripts/install-net-tuning-launchd.sh verify   # assert live sysctl, no root
#   bash scripts/install-net-tuning-launchd.sh render   # print plist, no root
#
# Tunables (env, read at install time and baked into the plist):
#   NET_TUNING_PORTRANGE_FIRST  low end of the ephemeral range (default 16384,
#                               i.e. a ~49k-port pool vs the ~16k default)
#   NET_TUNING_MSL              TCP max segment lifetime in ms; TIME_WAIT is
#                               2*MSL (default 250 -> 0.5s vs the ~30s default)
#   NET_TUNING_REAPPLY_SECS     re-assert interval in seconds (default 3600)
#
# Why MSL defaults to 250 ms (measured on a consumer CI Mac, 2026-07-06):
#   once the ephemeral range saturates, macOS's TIME_WAIT reaper drains the
#   backlog at only ~10-30 sockets/s, so a 60k backlog takes 1-2 HOURS to
#   clear and ALL outbound IPv4 is dead meanwhile. A daemon re-pinning
#   msl=5000 on every boot made each burst 20x larger than at 250 ("works a
#   few hours then dies"). At 250 ms a burst must exceed ~98k new conns/s
#   (49k ports / 0.5 s) to saturate. The host's flows are almost all
#   localhost/LAN or TLS-protected, so the 4-tuple aliasing risk is nil.

set -euo pipefail

LABEL="com.hstack.net-tuning"
PLIST_PATH="/Library/LaunchDaemons/${LABEL}.plist"
LAUNCHD_TARGET="system/${LABEL}"

PORTRANGE_FIRST="${NET_TUNING_PORTRANGE_FIRST:-16384}"
MSL="${NET_TUNING_MSL:-250}"
REAPPLY_SECS="${NET_TUNING_REAPPLY_SECS:-3600}"

# Read path for post-install verification and `status`/`verify`. Overridable
# so the verification logic is unit-testable without root or a live daemon.
# The plist's own write path stays pinned to the absolute /usr/sbin/sysctl —
# the root daemon must not inherit a caller's PATH.
SYSCTL_BIN="${NET_TUNING_SYSCTL_BIN:-/usr/sbin/sysctl}"
NETSTAT_BIN="${NET_TUNING_NETSTAT_BIN:-/usr/sbin/netstat}"

validate_tunables() {
  if ! [[ "${PORTRANGE_FIRST}" =~ ^[0-9]+$ ]] || (( PORTRANGE_FIRST < 1024 || PORTRANGE_FIRST > 60000 )); then
    echo "ERROR: NET_TUNING_PORTRANGE_FIRST must be an integer in [1024, 60000]; got '${PORTRANGE_FIRST}'." >&2
    exit 1
  fi
  # IPv6 minimum path MTU concerns aside, MSL bounds keep TIME_WAIT sane
  # without going so low that legitimately-delayed duplicate segments alias
  # onto a fresh 4-tuple.
  if ! [[ "${MSL}" =~ ^[0-9]+$ ]] || (( MSL < 100 || MSL > 30000 )); then
    echo "ERROR: NET_TUNING_MSL must be an integer in [100, 30000] ms; got '${MSL}'." >&2
    exit 1
  fi
  if ! [[ "${REAPPLY_SECS}" =~ ^[0-9]+$ ]] || (( REAPPLY_SECS < 60 || REAPPLY_SECS > 86400 )); then
    echo "ERROR: NET_TUNING_REAPPLY_SECS must be an integer in [60, 86400] s; got '${REAPPLY_SECS}'." >&2
    exit 1
  fi
}

render_plist() {
  # Every interpolated value is an integer validated to ^[0-9]+$ above, so
  # no XML escaping is required (contrast install-ao-launchd.sh, whose
  # path-derived values need xml_escape).
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/sbin/sysctl</string>
    <string>-w</string>
    <string>net.inet.ip.portrange.first=${PORTRANGE_FIRST}</string>
    <string>net.inet.ip.portrange.hifirst=${PORTRANGE_FIRST}</string>
    <string>net.inet.tcp.msl=${MSL}</string>
  </array>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>RunAtLoad</key>
  <true/>
  <key>StartInterval</key>
  <integer>${REAPPLY_SECS}</integer>
</dict>
</plist>
EOF
}

require_root() {
  if [[ "$(id -u)" -ne 0 ]]; then
    echo "ERROR: '${1}' modifies ${PLIST_PATH} and the system launchd domain; re-run with sudo:" >&2
    echo "  sudo bash $0 ${1}" >&2
    exit 1
  fi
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

# Read one sysctl key through the (overridable) read binary. On success echo
# the value; on a read failure — missing/non-executable binary, unknown key —
# surface the command's own stderr and return non-zero so callers record a
# verification failure instead of masking a broken read as an empty observed
# value (the hidden-failure class verify_live_tunables exists to remove).
read_live_sysctl() {
  local key="$1" out status
  set +e
  out="$("${SYSCTL_BIN}" -n "${key}" 2>&1)"
  status=$?
  set -e
  if (( status != 0 )); then
    echo "ERROR: failed to read sysctl '${key}' via '${SYSCTL_BIN}' (exit ${status}): ${out}" >&2
    return 1
  fi
  printf '%s' "${out}"
}

# Assert the LIVE sysctl values match the tunables we asked launchd to apply.
# This is the authoritative success signal for `install`: bootstrap's
# RunAtLoad and the kickstart re-apply are only the means; either can fail
# without a non-zero launchctl exit (a refused daemon, a rejected kickstart),
# so success is defined by the kernel state, not by launchctl's return code.
verify_live_tunables() {
  local first hifirst msl ok=1
  # A read failure is itself a verification failure (and its cause is already
  # surfaced by read_live_sysctl) — skip the value comparison in that case
  # rather than diffing against an empty observed value.
  first="$(read_live_sysctl net.inet.ip.portrange.first)" || ok=0
  hifirst="$(read_live_sysctl net.inet.ip.portrange.hifirst)" || ok=0
  msl="$(read_live_sysctl net.inet.tcp.msl)" || ok=0
  if (( ok == 1 )); then
    if [[ "${first}" != "${PORTRANGE_FIRST}" ]]; then
      echo "ERROR: net.inet.ip.portrange.first is '${first}', expected '${PORTRANGE_FIRST}'." >&2
      ok=0
    fi
    if [[ "${hifirst}" != "${PORTRANGE_FIRST}" ]]; then
      echo "ERROR: net.inet.ip.portrange.hifirst is '${hifirst}', expected '${PORTRANGE_FIRST}'." >&2
      ok=0
    fi
    if [[ "${msl}" != "${MSL}" ]]; then
      echo "ERROR: net.inet.tcp.msl is '${msl}', expected '${MSL}'." >&2
      ok=0
    fi
  fi
  if (( ok != 1 )); then
    echo "ERROR: the net-tuning LaunchDaemon did not apply the requested sysctl tunables." >&2
    echo "  Inspect 'launchctl print ${LAUNCHD_TARGET}' and the boot log; launchd may have refused the daemon." >&2
    return 1
  fi
}

install_daemon() {
  require_root install
  validate_tunables
  render_plist > "${PLIST_PATH}"
  chown root:wheel "${PLIST_PATH}"
  chmod 644 "${PLIST_PATH}"
  launchctl_bootout_if_loaded
  launchctl bootstrap system "${PLIST_PATH}"
  # RunAtLoad already fired sysctl on bootstrap; kickstart -k re-applies on
  # a re-install without needing a reboot and keeps the op idempotent. A
  # kickstart failure is not fatal on its own (RunAtLoad may already have set
  # the tunables), but we MUST NOT swallow it silently: capture it, surface
  # it, and let verify_live_tunables make the pass/fail call from kernel state.
  local kickstart_output kickstart_status
  set +e
  kickstart_output="$(launchctl kickstart -k "${LAUNCHD_TARGET}" 2>&1)"
  kickstart_status=$?
  set -e
  if (( kickstart_status != 0 )); then
    echo "WARNING: 'launchctl kickstart -k ${LAUNCHD_TARGET}' exited ${kickstart_status}; verifying live sysctl state before reporting success." >&2
    [[ -n "${kickstart_output}" ]] && printf '%s\n' "${kickstart_output}" >&2
  fi
  verify_live_tunables
  echo "installed=${PLIST_PATH}"
  echo "portrange.first=$("${SYSCTL_BIN}" -n net.inet.ip.portrange.first)"
  echo "tcp.msl=$("${SYSCTL_BIN}" -n net.inet.tcp.msl)"
}

uninstall_daemon() {
  require_root uninstall
  launchctl_bootout_if_loaded
  rm -f "${PLIST_PATH}"
  echo "removed=${PLIST_PATH}"
  echo "note: the live sysctl values persist until reboot; reboot or run 'sysctl -w' to revert them now."
}

# Count live IPv4 TIME_WAIT sockets: the number that tells an operator how
# close the host is to EADDRNOTAVAIL. A netstat failure is reported, never
# printed as zero.
report_time_wait() {
  local out
  if ! out="$("${NETSTAT_BIN}" -an -f inet -p tcp 2>&1)"; then
    echo "ERROR: '${NETSTAT_BIN} -an -f inet -p tcp' failed while counting TIME_WAIT sockets: ${out}" >&2
    return 1
  fi
  # Captured separately: inside an echo's $(...) a failing awk is masked.
  local count
  if ! count="$(printf '%s\n' "${out}" | awk '/TIME_WAIT/ { n++ } END { print n + 0 }' 2>&1)"; then
    echo "ERROR: counting TIME_WAIT sockets in '${NETSTAT_BIN}' output failed (awk): ${count}" >&2
    return 1
  fi
  if [[ ! "${count}" =~ ^[0-9]+$ ]]; then
    echo "ERROR: TIME_WAIT count is not a non-negative integer: '${count}'" >&2
    return 1
  fi
  echo "live.time_wait=${count}"
}

status_daemon() {
  if [[ -f "${PLIST_PATH}" ]]; then
    echo "plist=${PLIST_PATH}"
  else
    echo "plist=missing"
  fi
  local first msl output status sysctl_ok=1
  if first="$(read_live_sysctl net.inet.ip.portrange.first)"; then
    echo "live.portrange.first=${first}"
  else
    sysctl_ok=0
  fi
  if msl="$(read_live_sysctl net.inet.tcp.msl)"; then
    echo "live.tcp.msl=${msl}"
  else
    sysctl_ok=0
  fi
  report_time_wait || sysctl_ok=0
  set +e
  output="$(launchctl print "${LAUNCHD_TARGET}" 2>&1)"
  status=$?
  set -e
  if [[ ${status} -eq 0 ]]; then
    printf '%s\n' "${output}" | grep -iE 'state =|last exit' | head -3
  else
    echo "(daemon not loaded — run 'sudo bash $0 install')"
  fi
  (( sysctl_ok == 1 ))
}

main() {
  local cmd="${1:-status}"
  case "${cmd}" in
    install)   install_daemon ;;
    uninstall) uninstall_daemon ;;
    status)    status_daemon ;;
    verify)    validate_tunables; verify_live_tunables ;;
    render)    validate_tunables; render_plist ;;
    *)
      echo "Usage: $0 [install|uninstall|status|verify|render]" >&2
      exit 1
      ;;
  esac
}

main "$@"
