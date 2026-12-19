#!/usr/bin/env bash
# Reap an orphaned Colima ``limactl usernet``/``hostagent`` that exhausts the
# IPv4 ephemeral-port range.
#
# When a Colima VM instance is deleted or dies uncleanly, its user-mode
# networking helpers (``limactl usernet``, ``limactl hostagent``) can keep
# running with no live instance to serve. ``usernet`` then busy-loops localhost
# TCP connections; each closes into TIME_WAIT, and within a minute the IPv4
# ephemeral-port range is exhausted — every new outbound ``connect()`` fails
# with EADDRNOTAVAIL ("Can't assign requested address"). Because IPv6 has a
# separate port pool the outage is invisible there, so it masquerades as a total
# "Wi-Fi / network is dead" failure and survives Wi-Fi<->hotspot switches
# (localhost exhaustion is network-independent).
#
# This is a REMEDIATION (a ``gc-*`` fixer), not a probe: it KILLS the orphaned
# limactl processes — but only under a gauntlet of gates so it can never touch a
# healthy/mid-startup Colima or an unrelated live Lima VM:
#   1. ``limactl`` is installed AND at least one ``limactl usernet|hostagent``
#      process is running, AND
#   2. NO Lima instance is running — neither Colima (``colima status`` exits
#      non-zero) NOR any other Lima VM (``limactl list`` reports nothing
#      ``Running``). ``usernet`` is a SHARED user-mode network daemon serving
#      EVERY Lima instance and ``hostagent`` may belong to a non-Colima VM, so
#      the gate-1 helpers are orphans only when nothing is live; guarding on
#      ``colima status`` alone would kill an unrelated running Lima VM's
#      networking/host agents (hstack#1355). If ``limactl list`` is unavailable
#      we conservatively no-op rather than risk reaping a live VM, AND
#   3. localhost (127.0.0.1) TIME_WAIT sockets exceed --localhost-tw-threshold.
# On hosts without Colima/Lima (e.g. Docker Desktop) gate 1 fails and the helper
# is a clean no-op. A live Colima or any other running Lima VM fails gate 2; a
# briefly-starting one has near-zero localhost TIME_WAIT and fails gate 3.
#
# Complements the IPv4 headroom probe (hstack#1283): that probe GATES new daemon
# spawns when ports run low; this REMOVES the churn source that drives them low.
#
# Usage:
#   gc-colima-usernet-orphan.sh [--localhost-tw-threshold N] [--dry-run]
#
# Default --localhost-tw-threshold=5000.
#
# Stdout (JSON):
#   {"limactl_present":bool,"colima_running":bool,"localhost_time_wait":N,
#    "orphan":bool,"killed":[pids],"action":"...","dry_run":bool}
#
# Exit codes:
#   0  success (killed the orphan, or a clean no-op)
#   4  argv error
#   5  kill failed — churn source survived (JSON still emitted)
#   6  helper process discovery/verification failed (JSON still emitted)
#
# Origin: 2026-07-06 — a ``limactl usernet`` orphaned by a vanished Colima
# instance churned 36k+ localhost TIME_WAIT on a CI host, exhausting the IPv4
# ephemeral range and blacking out all IPv4 egress (GitHub, APIs, the browser)
# while IPv6 stayed up. Killing the orphan restored egress immediately.

set -euo pipefail

threshold=5000
dry_run=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --localhost-tw-threshold)
      [[ $# -ge 2 ]] || { printf 'gc-colima-usernet-orphan: --localhost-tw-threshold requires a value\n' >&2; exit 4; }
      threshold="$2"; shift 2 ;;
    --dry-run) dry_run=1; shift ;;
    --*) printf 'gc-colima-usernet-orphan: unknown flag %s\n' "$1" >&2; exit 4 ;;
    *)   printf 'gc-colima-usernet-orphan: unexpected argument %s\n' "$1" >&2; exit 4 ;;
  esac
done
if ! [[ "$threshold" =~ ^[0-9]+$ ]]; then
  printf 'gc-colima-usernet-orphan: --localhost-tw-threshold must be a non-negative integer (got %s)\n' "$threshold" >&2
  exit 4
fi
dry_run_json=$([ "$dry_run" -eq 1 ] && echo true || echo false)

# emit <limactl_present> <colima_running> <tw> <orphan> <killed_csv> <action>
emit() {
  printf '{"limactl_present":%s,"colima_running":%s,"localhost_time_wait":%s,"orphan":%s,"killed":[%s],"action":"%s","dry_run":%s}\n' \
    "$1" "$2" "$3" "$4" "$5" "$6" "$dry_run_json"
}

# Gate 1a: Lima/Colima present on this host at all? (Docker Desktop hosts: no.)
if ! command -v limactl >/dev/null 2>&1; then
  emit false false 0 false "" "noop:no-limactl"
  exit 0
fi
# Gate 1b: are the usernet/hostagent helper processes running? Match the
# subcommand as well as the executable: a broad ``/limactl `` match also sees
# unrelated foreground operations such as ``limactl start`` and ``delete``.
# Those processes must never enter the remediation's signal/verification set.
limactl_helper_pattern='^([^[:space:]]*/)?limactl[[:space:]]+(usernet|hostagent)([[:space:]]|$)'
_find_helper_pids() {
  pgrep -f "$limactl_helper_pattern" 2>&1
}
if lima_pids="$(_find_helper_pids)"; then
  :
else
  pgrep_rc=$?
  if (( pgrep_rc == 1 )); then
    lima_pids=""
  else
    printf 'gc-colima-usernet-orphan: helper discovery failed: pgrep rc=%d output=%s\n' \
      "$pgrep_rc" "${lima_pids:-no output from pgrep}" >&2
    emit true false 0 false "" "error:helper-discovery-failed"
    exit 6
  fi
fi
lima_pids="$(printf '%s' "$lima_pids" | tr '\n' ' ')"
lima_pids="${lima_pids#"${lima_pids%%[![:space:]]*}"}"
lima_pids="${lima_pids%"${lima_pids##*[![:space:]]}"}"
if [[ -z "$lima_pids" ]]; then
  emit true false 0 false "" "noop:no-limactl-procs"
  exit 0
fi

# Gate 2: is a Colima instance actually running? ``colima status`` exits 0 only
# when an instance is up. A non-zero exit (stopped / no instance / colima
# absent) IS the orphan signal, not an error to surface — so we interpret the
# exit code rather than treating stderr as a failure.
colima_running=false
if command -v colima >/dev/null 2>&1 && colima status >/dev/null 2>&1; then
  colima_running=true
fi
if [[ "$colima_running" == true ]]; then
  emit true true 0 false "" "noop:colima-running"
  exit 0
fi

# Gate 2b: is ANY Lima instance (Colima or otherwise) running? The gate-1
# helpers we matched — the SHARED ``usernet`` daemon and per-instance
# ``hostagent`` — legitimately serve a live non-Colima Lima VM too, so they are
# orphans only when NO Lima instance is up. ``colima status`` alone (gate 2)
# cannot see a non-Colima VM, and reaping here would black out that VM's
# networking/host agents (hstack#1355). A failed ``limactl list`` (unexpected —
# limactl is present per gate 1a) means we cannot confirm the helpers are
# orphaned, so we conservatively no-op rather than risk killing a live VM. Colima
# keeps its instances in its own Lima home, which a bare ``limactl list`` does not
# read, so both homes are asked (hstack#3770).
lima_list_error_file="$(mktemp "${TMPDIR:-/tmp}/gc-colima-usernet-orphan.XXXXXX")"
for lima_home in "${LIMA_HOME:-$HOME/.lima}" "${COLIMA_HOME:-$HOME/.colima}/_lima"; do
  if lima_status_list="$(LIMA_HOME="$lima_home" limactl list --format '{{.Status}}' 2>"$lima_list_error_file")"; then
    if printf '%s\n' "$lima_status_list" | grep -qiw 'running'; then
      rm -f "$lima_list_error_file"
      emit true false 0 false "" "noop:lima-instance-running"
      exit 0
    fi
  else
    lima_list_error="$(tr '\n' ' ' < "$lima_list_error_file")"
    rm -f "$lima_list_error_file"
    printf 'gc-colima-usernet-orphan: noop:lima-list-unavailable: limactl list failed in %s: %s\n' \
      "$lima_home" "${lima_list_error:-no stderr from limactl}" >&2
    emit true false 0 false "" "noop:lima-list-unavailable"
    exit 0
  fi
done
rm -f "$lima_list_error_file"

# Gate 3: localhost TIME_WAIT churn. Only a spinning usernet parks thousands of
# 127.0.0.1 TIME_WAIT sockets; a stopped/idle host stays near zero.
tw="$(netstat -an -p tcp | awk '$NF=="TIME_WAIT" && $4 ~ /^127\.0\.0\.1\./' | wc -l | tr -d ' ')"
tw="${tw:-0}"
if (( tw <= threshold )); then
  emit true false "$tw" false "" "noop:below-threshold"
  exit 0
fi

# All three gates passed → orphaned, churning usernet with no live Colima. Reap.
killed_csv="$(printf '%s' "$lima_pids" | tr ' ' '\n' | grep -E '^[0-9]+$' | paste -sd, -)"
if (( dry_run == 1 )); then
  emit true false "$tw" true "$killed_csv" "dry-run:would-kill"
  exit 0
fi
# ``kill``'s own rc is unreliable here: some pids may exit between pgrep and kill
# (benign race). We ignore it and judge success on the observable post-state.
# lima_pids is a space-separated pid list we built ourselves, so word-splitting
# is intentional.
# shellcheck disable=SC2086
kill $lima_pids >/dev/null 2>&1 || true
# Give the signal a moment to take effect before judging: usernet runs a short
# shutdown, and a just-signalled process can briefly linger in the table. Only
# a helper that genuinely SURVIVES the reap is a loud failure.
remaining_pids=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if remaining_pids="$(_find_helper_pids)"; then
    :
  else
    pgrep_rc=$?
    if (( pgrep_rc == 1 )); then
      remaining_pids=""
      break
    fi
    printf 'gc-colima-usernet-orphan: helper verification failed: pgrep rc=%d output=%s\n' \
      "$pgrep_rc" "${remaining_pids:-no output from pgrep}" >&2
    emit true false "$tw" true "$killed_csv" "error:helper-verification-failed"
    exit 6
  fi
  [[ -z "$remaining_pids" ]] && break
  sleep 0.2
done
if [[ -n "$remaining_pids" ]]; then
  if remaining_pids="$(_find_helper_pids)"; then
    :
  else
    pgrep_rc=$?
    if (( pgrep_rc == 1 )); then
      remaining_pids=""
    else
      printf 'gc-colima-usernet-orphan: helper verification failed: pgrep rc=%d output=%s\n' \
        "$pgrep_rc" "${remaining_pids:-no output from pgrep}" >&2
      emit true false "$tw" true "$killed_csv" "error:helper-verification-failed"
      exit 6
    fi
  fi
fi
if [[ -n "$remaining_pids" ]]; then
  emit true false "$tw" true "$killed_csv" "error:kill-failed"
  exit 5
fi
emit true false "$tw" true "$killed_csv" "killed-orphaned-usernet"
exit 0
