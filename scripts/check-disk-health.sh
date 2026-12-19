#!/usr/bin/env bash
# Disk-health probe used by the own-PR daemons' poll loop.
#
# Usage:
#   check-disk-health.sh [path] [refuse_pct] [warn_pct]
#
# Defaults: path=$HOME, refuse_pct=95, warn_pct=90.
#
# Exit codes:
#   0  healthy (used_pct < warn_pct)
#   1  warn    (warn_pct <= used_pct < refuse_pct)
#   2  refuse  (used_pct >= refuse_pct)
#   3  error   (df failed or parse error)
#
# Stdout (JSON, always, even on warn/refuse): {path, used_pct, used_gb, avail_gb}.
# Stderr carries diagnostic strings on rc=3.
#
# Origin: 2026-05-22 ENOSPC incident — 902 GB used / 926 GB capacity,
# 1.9 GB free. The own-PR daemons happily spawned new sessions onto a
# filesystem that could not absorb a single git checkout. The poll loop
# now calls this helper every N cycles and refuses to launch when the
# host is critical.
#
# macOS-compatible. ``df -k <path>`` is portable; the parsed columns are
# (Filesystem, 1024-blocks, Used, Available, Capacity, …) on both BSD
# and GNU userlands. We read columns by name from the header line so
# the GNU/BSD column-order divergence between ``Available`` and ``Use%``
# doesn't bite. Capacity strips trailing ``%`` either way.

set -euo pipefail

path="${1:-$HOME}"
refuse_pct="${2:-95}"
warn_pct="${3:-90}"

# Numeric validation BEFORE df so a typo lands a clean rc=3 with a
# named error rather than a confusing arithmetic failure later.
if ! [[ "$refuse_pct" =~ ^[0-9]+$ ]] || ! [[ "$warn_pct" =~ ^[0-9]+$ ]]; then
  printf 'check-disk-health: refuse_pct and warn_pct must be integers (got refuse=%s warn=%s)\n' \
    "$refuse_pct" "$warn_pct" >&2
  exit 3
fi
if (( warn_pct >= refuse_pct )); then
  printf 'check-disk-health: warn_pct (%d) must be < refuse_pct (%d)\n' \
    "$warn_pct" "$refuse_pct" >&2
  exit 3
fi
if [[ ! -e "$path" ]]; then
  printf 'check-disk-health: path %s does not exist\n' "$path" >&2
  exit 3
fi

# ``df -Pk`` produces POSIX 6-column output on both BSD and GNU:
# Filesystem 1024-blocks Used Available Capacity Mounted-on.
# Plain ``df -k`` on macOS/APFS outputs 9 columns (adds iused/ifree/%iused),
# which shifts the negative-index reads and causes ``capacity_field`` to
# land on ``%iused`` (always 0%) instead of the real Capacity column.
df_out=""
if ! df_out="$(df -Pk "$path" 2>&1)"; then
  printf 'check-disk-health: df failed: %s\n' "$df_out" >&2
  exit 3
fi
data_row="$(printf '%s\n' "$df_out" | tail -n1)"
if [[ -z "$data_row" ]]; then
  printf 'check-disk-health: df produced no data row\n' >&2
  exit 3
fi

# Intentional word-splitting on df's whitespace-delimited columns.
# shellcheck disable=SC2206
fields=($data_row)
n="${#fields[@]}"
if (( n < 5 )); then
  printf 'check-disk-health: df row has fewer than 5 columns: %s\n' "$data_row" >&2
  exit 3
fi
# POSIX 6-column layout: Filesystem blocks used avail capacity% mount.
# Negative indexing handles any embedded space in the mount-point name.
used_kb="${fields[$((n - 4))]}"
avail_kb="${fields[$((n - 3))]}"
capacity_field="${fields[$((n - 2))]}"
used_pct="${capacity_field%\%}"

if ! [[ "$used_pct" =~ ^[0-9]+$ ]]; then
  printf 'check-disk-health: capacity column did not parse to integer (got %q from row %q)\n' \
    "$capacity_field" "$data_row" >&2
  exit 3
fi
if ! [[ "$used_kb" =~ ^[0-9]+$ ]] || ! [[ "$avail_kb" =~ ^[0-9]+$ ]]; then
  printf 'check-disk-health: blocks/avail columns did not parse to integers (used=%q avail=%q)\n' \
    "$used_kb" "$avail_kb" >&2
  exit 3
fi

# KB → GB with 1 decimal, using awk for portable float math.
# ``LC_ALL=C`` so awk emits ``10.3`` not ``10,3`` under fr_FR locales —
# the JSON spec only accepts ``.`` as decimal separator and downstream
# JSON parsers (registry event payload, dashboard) would otherwise fail
# to parse the daemon's GC events.
used_gb="$(LC_ALL=C awk -v kb="$used_kb" 'BEGIN { printf "%.1f", kb/1024/1024 }')"
avail_gb="$(LC_ALL=C awk -v kb="$avail_kb" 'BEGIN { printf "%.1f", kb/1024/1024 }')"

# Emit the JSON BEFORE deciding rc so the operator gets observable
# data on every code path (the daemon stores stdout in a registry
# event regardless of rc).
printf '{"path":"%s","used_pct":%d,"used_gb":%s,"avail_gb":%s}\n' \
  "$path" "$used_pct" "$used_gb" "$avail_gb"

if (( used_pct >= refuse_pct )); then
  exit 2
fi
if (( used_pct >= warn_pct )); then
  exit 1
fi
exit 0
