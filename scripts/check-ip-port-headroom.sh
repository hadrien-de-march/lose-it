#!/usr/bin/env bash
# IPv4 ephemeral-port headroom probe used by the own-PR daemons' poll loop.
#
# Usage:
#   check-ip-port-headroom.sh [refuse_pct] [warn_pct]
#
# Defaults: refuse_pct=90, warn_pct=80.
#
# Exit codes:
#   0  healthy (used_pct < warn_pct)
#   1  warn    (warn_pct <= used_pct < refuse_pct)
#   2  refuse  (used_pct >= refuse_pct)
#   3  error   (sysctl/netstat failed or parse error)
#
# Stdout: one-line JSON on every path:
#   {ports_used, ports_total, headroom, used_pct, headroom_pct, time_wait, range}
# Stderr carries operator diagnostics on rc=3.
#
# Origin: hstack#1283 / hstack#1282 outage — IPv4 ephemeral-port exhaustion
# left IPv6 paths healthy, making the host look online while IPv4-only CI paths
# were dead. This helper mirrors check-disk-health.sh so daemon GC can pause new
# spawns before the host burns every local IPv4 port.

set -euo pipefail

refuse_pct="${1:-90}"
warn_pct="${2:-80}"

_emit_error_json() {
  local code="$1"
  printf '{"ports_used":0,"ports_total":0,"headroom":0,"used_pct":0.0,"headroom_pct":0.0,"time_wait":0,"range":{"first":0,"last":0},"error":"%s"}\n' "$code"
}

if ! [[ "$refuse_pct" =~ ^[0-9]+$ ]] || ! [[ "$warn_pct" =~ ^[0-9]+$ ]]; then
  printf 'check-ip-port-headroom: refuse_pct and warn_pct must be integers (got refuse=%s warn=%s)\n' \
    "$refuse_pct" "$warn_pct" >&2
  _emit_error_json "invalid_threshold"
  exit 3
fi
if (( warn_pct >= refuse_pct )); then
  printf 'check-ip-port-headroom: warn_pct (%d) must be < refuse_pct (%d)\n' \
    "$warn_pct" "$refuse_pct" >&2
  _emit_error_json "invalid_threshold_order"
  exit 3
fi
if (( refuse_pct > 100 )); then
  printf 'check-ip-port-headroom: refuse_pct (%d) must be <= 100\n' "$refuse_pct" >&2
  _emit_error_json "invalid_threshold"
  exit 3
fi

first_sysctl_detail=""
last_sysctl_detail=""
if first_sysctl_detail="$(sysctl -n net.inet.ip.portrange.first 2>&1)"; then
  first_sysctl_rc=0
  first="$first_sysctl_detail"
else
  first_sysctl_rc=$?
  first=""
fi
if last_sysctl_detail="$(sysctl -n net.inet.ip.portrange.last 2>&1)"; then
  last_sysctl_rc=0
  last="$last_sysctl_detail"
else
  last_sysctl_rc=$?
  last=""
fi

# Linux fallback keeps the helper testable and useful on non-Darwin hosts, while
# the primary production path remains macOS' net.inet.ip.portrange.* sysctls.
range_source="darwin"
range_detail_source="sysctl net.inet.ip.portrange.first/net.inet.ip.portrange.last"
proc_root="${HSTACK_PROC_ROOT:-/proc}"
linux_range_file="${proc_root}/sys/net/ipv4/ip_local_port_range"
if [[ -z "$first" || -z "$last" ]]; then
  if [[ -r "$linux_range_file" ]]; then
    if ! read -r first last < "$linux_range_file"; then
      printf 'check-ip-port-headroom: could not read Linux IPv4 ephemeral range file %s\n' \
        "$linux_range_file" >&2
      _emit_error_json "port_range_unavailable"
      exit 3
    fi
    range_source="linux"
    range_detail_source="$linux_range_file"
  else
    printf 'check-ip-port-headroom: IPv4 ephemeral range unavailable: sysctl net.inet.ip.portrange.first rc=%d output=%s; sysctl net.inet.ip.portrange.last rc=%d output=%s; Linux fallback %s is not readable\n' \
      "$first_sysctl_rc" "${first_sysctl_detail:-no output from sysctl}" \
      "$last_sysctl_rc" "${last_sysctl_detail:-no output from sysctl}" \
      "$linux_range_file" >&2
    _emit_error_json "port_range_unavailable"
    exit 3
  fi
fi

if ! [[ "$first" =~ ^[0-9]+$ ]] || ! [[ "$last" =~ ^[0-9]+$ ]]; then
  printf 'check-ip-port-headroom: %s IPv4 ephemeral range is not numeric (first=%q last=%q source=%s)\n' \
    "$range_source" "$first" "$last" "$range_detail_source" >&2
  _emit_error_json "port_range_unavailable"
  exit 3
fi
if (( last < first )); then
  printf 'check-ip-port-headroom: invalid IPv4 ephemeral range first=%d last=%d\n' \
    "$first" "$last" >&2
  _emit_error_json "invalid_port_range"
  exit 3
fi

netstat_out=""
if [[ "$range_source" == "linux" ]]; then
  netstat_args=(-an -t)
else
  netstat_args=(-an -f inet -p tcp)
fi
if ! netstat_out="$(netstat "${netstat_args[@]}" 2>&1)"; then
  printf 'check-ip-port-headroom: netstat failed: %s\n' "$netstat_out" >&2
  _emit_error_json "netstat_failed"
  exit 3
fi

parsed="$(
  printf '%s\n' "$netstat_out" | LC_ALL=C awk -v first="$first" -v last="$last" '
    function local_port(addr, parts, n, port) {
      if (addr ~ /^[0-9.]+:[0-9]+$/) {
        n = split(addr, parts, ":")
      } else {
        n = split(addr, parts, ".")
      }
      port = parts[n]
      if (port ~ /^[0-9]+$/) {
        return port + 0
      }
      return -1
    }
    BEGIN {
      used = 0
      time_wait = 0
      total = last - first + 1
    }
    ($1 == "tcp" || $1 == "tcp4") && NF >= 5 {
      port = local_port($4)
      if (port >= first && port <= last) {
        seen[port] = 1
        if ($NF == "TIME_WAIT") {
          time_wait += 1
        }
      }
    }
    END {
      for (port in seen) {
        used += 1
      }
      headroom = total - used
      used_pct = (total > 0) ? (used * 100.0 / total) : 0.0
      headroom_pct = (total > 0) ? (headroom * 100.0 / total) : 0.0
      printf "%d %d %d %.1f %.1f %d\n", used, total, headroom, used_pct, headroom_pct, time_wait
    }
  '
)" || {
  printf 'check-ip-port-headroom: awk parse failed\n' >&2
  _emit_error_json "parse_failed"
  exit 3
}

read -r ports_used ports_total headroom used_pct headroom_pct time_wait <<< "$parsed"
if ! [[ "$ports_used" =~ ^[0-9]+$ ]] || ! [[ "$ports_total" =~ ^[0-9]+$ ]] || ! [[ "$headroom" =~ ^-?[0-9]+$ ]] || ! [[ "$time_wait" =~ ^[0-9]+$ ]]; then
  printf 'check-ip-port-headroom: parser produced malformed counters: %s\n' "$parsed" >&2
  _emit_error_json "parse_failed"
  exit 3
fi

printf '{"ports_used":%d,"ports_total":%d,"headroom":%d,"used_pct":%s,"headroom_pct":%s,"time_wait":%d,"range":{"first":%d,"last":%d}}\n' \
  "$ports_used" "$ports_total" "$headroom" "$used_pct" "$headroom_pct" "$time_wait" "$first" "$last"

if (( ports_used * 100 >= refuse_pct * ports_total )); then
  exit 2
fi
if (( ports_used * 100 >= warn_pct * ports_total )); then
  exit 1
fi
exit 0
