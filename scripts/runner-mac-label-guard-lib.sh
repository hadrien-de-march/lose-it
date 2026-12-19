# shellcheck shell=bash
# Sourced by provision-runner-host.sh (through provision-runner-host-lib.sh) and by hstack's own
# scripts/self-heal-runners.sh. A macOS runner registration never carries a universal-pool label.
#
# OPERATOR DECISION 2026-11-29 ~18:00 Paris, "Drop all now" (DECIDED on hstack#4715, comment 7259435607): every
# Mac runner registration lost pool-light, pool-cx23 and pool-gate through the runner API. A label removed
# through the API comes back when the runner re-registers with it, so every path that registers a Mac runner
# refuses a `pool-*` label here, naming it, rather than handing it to config.sh. The universal pool (pool-light,
# pool-cx23, pool-gate, pool-guest, pool-review and any later kind) is served by Linux boxes alone. The Mac
# review labels (`review`, `fast-review`) are not pool labels and stay.
#
# GitHub matches runner labels case-insensitively, so `POOL-light` is refused too.

# mac_pool_labels LABELS -- print each `pool-*` label of the comma-separated LABELS, one per line, trimmed.
# The fields are cut from the whole argument, one comma at a time: a newline inside LABELS (`review,<LF>pool-light`)
# is whitespace around a field, never the end of the input, so no label after it escapes the check (hstack#5443).
mac_pool_labels() {
  local label remaining="$1,"
  while [ -n "$remaining" ]; do
    label="${remaining%%,*}"
    remaining="${remaining#*,}"
    label="${label#"${label%%[![:space:]]*}"}"
    label="${label%"${label##*[![:space:]]}"}"
    case "$label" in
      [Pp][Oo][Oo][Ll]-*) printf '%s\n' "$label" ;;
    esac
  done
}

# refuse_mac_pool_labels LABELS SOURCE -- return 0 when LABELS holds no pool label. Otherwise print ONE error on
# stderr naming every pool label and SOURCE (where the labels came from), and return 1.
refuse_mac_pool_labels() {
  local found="" label
  while IFS= read -r label; do
    [ -n "$label" ] || continue
    found="${found:+${found}, }${label}"
  done < <(mac_pool_labels "$1")
  [ -n "$found" ] || return 0
  printf 'ERROR: %s gives a macOS runner registration the universal-pool label(s) %s. No Mac runner carries a pool-* label (operator decision 2026-11-29, "Drop all now", DECIDED on hstack#4715 comment 7259435607): the pool is served by Linux boxes only. Drop those labels and keep the Mac ones (for example review, fast-review).\n' "$2" "$found" >&2
  return 1
}
