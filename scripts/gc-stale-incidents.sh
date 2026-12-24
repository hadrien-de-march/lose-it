#!/usr/bin/env bash
# Two-pass GC for the own-PR daemons' ``.incidents/`` archive pool.
#
# Usage:
#   gc-stale-incidents.sh <pool_dir> [--ttl-days N] [--max-gb N] [--dry-run]
#                         [--measure-budget-seconds N]
#
# Pass 1 (TTL): remove every direct child of <pool_dir> whose mtime is
# older than --ttl-days (default 10).
# Pass 2 (size cap): if the pool is PROVEN to exceed --max-gb (default 50),
# reap oldest-first until under the cap, OR until only one entry remains
# (to avoid the degenerate "everything is fresher than TTL but also bigger
# than max" case where we'd otherwise wipe an actively-written archive).
#
# PRESERVED. ``<pool>/preserved/`` (hstack#6066) may hold the ONLY copy of a dirty
# worktree's work: both passes skip it, the final delete refuses any path in it
# (stderr names it, that item fails, the sweep goes on), ``preserved_gb`` reports it.
#
# LOCKING. The worktree-mutation mutex is host-wide, so this script never measures
# while holding it. Enumeration and sizing run unlocked; the mutex is taken once
# per victim, only to re-validate the entry (inode, mtime, still a directory) and
# RENAME it into the GC-private ``<pool>/.gc-reaping/``; the slow ``rm -rf`` then
# runs unlocked. No removal can interleave with a claim's incident migration.
#
# SIZING (``gc_incidents_measure.py``). Each entry is sized once by a ``du -sk``
# bounded by --measure-budget-seconds (default 90, env
# ``HSTACK_INCIDENTS_GC_MEASURE_BUDGET_SECONDS``), cached in ``<pool>/.gc-size-cache/``
# by inode + mtime. An unsized entry makes the total only a LOWER BOUND: the size
# pass removes only while that bound alone exceeds the cap, and the run exits 6.
# ``preserved/`` is sized next, before any size removal, on the SAME deadline.
#
# Stdout (JSON):
#   {"pool":"...", "ttl_days":N, "max_gb":N, "deleted_by_ttl":N,
#    "deleted_by_size":N, "final_gb":float, "dry_run":bool,
#    "size_proven":bool, "unmeasured_entries":N, "skipped_changed":N,
#    "preserved_gb":float|null}
#   ``final_gb``: a lower bound if ``size_proven`` is false. ``preserved_gb``: null if unsized.
#
# Exit codes:
#   0  success (or no-op when pool is empty / missing)
#   4  argv error
#   5  removal failure (cleanup may be partial) or preserved folder unsized; JSON still emitted
#   6  the pool size could not be proven -- an entry was not measured, or the
#      listing/measurement itself failed (JSON still emitted; nothing was
#      removed on an unproven size)
#   7  sizes were measured and used, but ``.gc-size-cache/`` could not be
#      read or written (JSON still emitted)
#
# Origin: 2026-05-22 ENOSPC (322 GB of ``.incidents/``): the 10-day + 50 GB rule.

set -euo pipefail

_mutation_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=worktree-mutation-lock.sh
source "$_mutation_dir/worktree-mutation-lock.sh"

REAPING_DIR_NAME=".gc-reaping"
SIZE_CACHE_DIR_NAME=".gc-size-cache"
PRESERVED_DIR_NAME="preserved"

# Second guard, at the final delete: 0 when <path> is the preserved folder or inside it.
_is_preserved() {
  local rel="${1#"$2"/}"
  [[ "$rel" == "$PRESERVED_DIR_NAME" || "$rel" == "$PRESERVED_DIR_NAME"/* ]]
}

# ``<mtime> <dev>:<ino>`` of one path. GNU stat uses -c; BSD stat uses -f.
_entry_identity() {
  if [[ "$(uname -s)" == "Darwin" ]]; then
    stat -f '%m %d:%i' "$1"
  else
    stat -c '%Y %d:%i' "$1"
  fi
}

# Count the pool's entries (direct child directories, GC-private dirs excluded).
_pool_entry_count() {
  find "$1" -mindepth 1 -maxdepth 1 -type d \
    ! -name "$REAPING_DIR_NAME" ! -name "$SIZE_CACHE_DIR_NAME" ! -name "$PRESERVED_DIR_NAME" | wc -l | tr -d ' '
}

# LOCKED half of one removal. Exit 0 = renamed into the reaping dir (the
# tombstone path is printed); 3 = refused, the entry is no longer the one the
# unlocked pass decided on.
_detach_one() {
  local pool="$1" name="$2" expected="$3" keep_last="$4" owner_pid="$5" entry="$1/$2" actual
  if _is_preserved "$entry" "$pool"; then
    printf 'gc-stale-incidents: %s is in the preserved folder (hstack#6066); refusing to remove it\n' "$entry" >&2
    exit 8
  fi
  if [[ -L "$entry" || ! -d "$entry" ]]; then
    printf 'gc-stale-incidents: %s is no longer a directory; not removed\n' "$entry" >&2
    exit 3
  fi
  actual="$(_entry_identity "$entry")"
  if [[ "$actual" != "$expected" ]]; then
    printf 'gc-stale-incidents: %s changed since it was selected (was %s, now %s); not removed\n' \
      "$entry" "$expected" "$actual" >&2
    exit 3
  fi
  if [[ "$keep_last" == "1" && "$(_pool_entry_count "$pool")" -le 1 ]]; then
    printf 'gc-stale-incidents: %s is now the only entry of the pool; not removed\n' "$entry" >&2
    exit 3
  fi
  mkdir -p "$pool/$REAPING_DIR_NAME"
  mv -- "$entry" "$pool/$REAPING_DIR_NAME/$name.$owner_pid"
  printf '%s\n' "$pool/$REAPING_DIR_NAME/$name.$owner_pid"
}

if [[ "${1:-}" == "--detach-one" ]]; then
  [[ $# -eq 6 ]] || { printf 'gc-stale-incidents: --detach-one is internal\n' >&2; exit 4; }
  # Re-executes this one call under the mutex, or verifies the inherited one.
  _worktree_mutation_start "$@" || exit 1
  _detach_one "$2" "$3" "$4" "$5" "$6"
  exit 0
fi

# Called inside a caller's transaction: verify it ONCE at top level (not in a
# command substitution), then detach in-process instead of re-locking.
locked_by_caller=0
if [[ -n "${HSTACK_WORKTREE_MUTATION_FD+x}" || -n "${HSTACK_WORKTREE_MUTATION_PID+x}" ]]; then
  _worktree_mutation_start "$@" || exit 1
  locked_by_caller=1
fi

pool=""
ttl_days=10
max_gb=50
dry_run=0
measure_budget="${HSTACK_INCIDENTS_GC_MEASURE_BUDGET_SECONDS:-90}"
positional=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --ttl-days)
      [[ $# -ge 2 ]] || { printf 'gc-stale-incidents: --ttl-days requires a value\n' >&2; exit 4; }
      ttl_days="$2"; shift 2 ;;
    --max-gb)
      [[ $# -ge 2 ]] || { printf 'gc-stale-incidents: --max-gb requires a value\n' >&2; exit 4; }
      max_gb="$2"; shift 2 ;;
    --measure-budget-seconds)
      [[ $# -ge 2 ]] || { printf 'gc-stale-incidents: --measure-budget-seconds requires a value\n' >&2; exit 4; }
      measure_budget="$2"; shift 2 ;;
    --dry-run) dry_run=1; shift ;;
    --*) printf 'gc-stale-incidents: unknown flag %s\n' "$1" >&2; exit 4 ;;
    *)
      if (( positional > 0 )); then
        printf 'gc-stale-incidents: extra positional argument %s\n' "$1" >&2; exit 4
      fi
      pool="$1"; positional=1; shift ;;
  esac
done
if [[ -z "$pool" ]]; then
  printf 'gc-stale-incidents: usage: gc-stale-incidents.sh <pool_dir> [--ttl-days N] [--max-gb N] [--dry-run] [--measure-budget-seconds N]\n' >&2
  exit 4
fi
if ! [[ "$ttl_days" =~ ^[0-9]+$ ]]; then
  printf 'gc-stale-incidents: --ttl-days must be a non-negative integer (got %s)\n' "$ttl_days" >&2
  exit 4
fi
if ! [[ "$max_gb" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
  printf 'gc-stale-incidents: --max-gb must be a non-negative number (got %s)\n' "$max_gb" >&2
  exit 4
fi
if ! [[ "$measure_budget" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
  printf 'gc-stale-incidents: the measure budget must be a non-negative number of seconds (got %s)\n' "$measure_budget" >&2
  exit 4
fi

dry_run_json=$([ "$dry_run" -eq 1 ] && echo true || echo false)
# GB of ``<pool>/preserved`` from one ``du`` under the run's deadline; failed or timed out is an error, never 0.
_preserved_gb() {
  local dir="$pool/$PRESERVED_DIR_NAME" out="" kb=0
  if [[ -d "$dir" ]]; then
    out="$(python3 "$_mutation_dir/gc_incidents_measure.py" --du-one "$dir" "$measure_budget" "$measure_deadline" 2>&1)" && kb="${out%%[[:space:]]*}" && [[ "$kb" =~ ^[0-9]+$ ]] || {
      printf 'gc-stale-incidents: pool %s: du failed for preserved folder %s: %s\n' "$pool" "$dir" "$out" >&2
      return 1
    }
  fi
  LC_ALL=C awk -v kb="$kb" 'BEGIN { printf "%.3f", kb/1024/1024 }'
}

emit_json() {
  printf '{"pool":"%s","ttl_days":%d,"max_gb":%s,"deleted_by_ttl":%d,"deleted_by_size":%d,"final_gb":%s,"dry_run":%s,"size_proven":%s,"unmeasured_entries":%d,"skipped_changed":%d,"preserved_gb":%s}\n' \
    "$pool" "$ttl_days" "$max_gb" "$1" "$2" "$3" "$dry_run_json" "$4" "$5" "$6" "$7"
}

if [[ ! -d "$pool" ]]; then
  # A missing pool is a no-op, so a caller can pass candidate pools unchecked.
  emit_json 0 0 0.0 true 0 0 0.000
  exit 0
fi
# Canonical (resolved) pool path, however the caller spelled it.
pool="$(cd "$pool" && pwd -P)"

deleted_by_ttl=0
deleted_by_size=0
rm_failures=0
skipped_changed=0

# Unlocked ``rm -rf`` of one GC-private tombstone, done while holding an
# exclusive flock ON the tombstone (``gc_incidents_measure.py --reap``).
#   0 removed; 1 failed; 75 another LIVE run holds the flock and is removing it.
# The kernel drops the flock with its holder; two live runs never ``rm`` one tree.
_reap_tombstone() {
  local err rc=0
  if _is_preserved "$1" "$pool"; then
    printf 'gc-stale-incidents: pool %s: %s is in the preserved folder (hstack#6066); refusing to remove it\n' "$pool" "$1" >&2
    rm_failures=$((rm_failures + 1))
    return 1
  fi
  err="$(python3 "$_mutation_dir/gc_incidents_measure.py" --reap "$1" 2>&1)" || rc=$?
  if (( rc == 0 )); then return 0; fi
  if (( rc == 75 )); then
    printf 'gc-stale-incidents: pool %s: %s is being removed by another live run; left to it\n' "$pool" "$1" >&2
    return 75
  fi
  printf 'gc-stale-incidents: pool %s: could not remove %s (rc=%d): %s\n' "$pool" "$1" "$rc" "${err//$'\n'/ }" >&2
  rm_failures=$((rm_failures + 1))
  return 1
}

# Tombstones a previous run detached but did not finish deleting.
_reap_leftover_tombstones() {
  local leftover found
  [[ -d "$pool/$REAPING_DIR_NAME" ]] || return 0
  found="$(mktemp)"
  if ! find "$pool/$REAPING_DIR_NAME" -mindepth 1 -maxdepth 1 -print0 >"$found"; then
    printf 'gc-stale-incidents: pool %s: find could not enumerate %s\n' "$pool" "$pool/$REAPING_DIR_NAME" >&2
    rm_failures=$((rm_failures + 1))
  fi
  while IFS= read -r -d '' leftover; do
    _reap_tombstone "$leftover" || true
  done <"$found"
  rm -f "$found"
}

# Remove one entry: detach under the mutex, delete outside it.
#   0 removed; 1 removal failed; 3 the entry changed and was left alone.
_remove_entry() {
  local name="$1" expected="$2" keep_last="$3" tombstone rc=0
  if _is_preserved "$pool/$name" "$pool"; then
    printf 'gc-stale-incidents: pool %s: %s is in the preserved folder (hstack#6066); refusing to remove it\n' "$pool" "$pool/$name" >&2
    rm_failures=$((rm_failures + 1))
    return 4
  fi
  if (( locked_by_caller )); then
    tombstone="$(_detach_one "$pool" "$name" "$expected" "$keep_last" "$$")" || rc=$?
  else
    tombstone="$(python3 "$_mutation_dir/worktree_mutation_lock.py" --exec "$BASH" "${BASH_SOURCE[0]}" \
      --detach-one "$pool" "$name" "$expected" "$keep_last" "$$")" || rc=$?
  fi
  if (( rc == 3 )); then skipped_changed=$((skipped_changed + 1)); return 3; fi
  if (( rc != 0 )) || [[ -z "$tombstone" ]]; then
    printf 'gc-stale-incidents: pool %s: could not detach %s (rc=%d)\n' "$pool" "$name" "$rc" >&2
    rm_failures=$((rm_failures + 1))
    return 1
  fi
  rc=0
  _reap_tombstone "$tombstone" || rc=$?
  # 75: a concurrent run's leftover pass took it and is deleting it -- gone for us.
  if (( rc == 75 )); then return 0; fi
  return "$rc"
}

# ``<mtime>\t<dev:ino>\t<name>`` for every entry, oldest first. Non-zero when
# the listing is NOT complete (``find`` failed, or a live entry could not be
# stat'ed): the caller then removes nothing. Names with a tab or newline are
# named on stderr and left alone.
_list_entries() {
  local entry name identity found rows incomplete=0
  found="$(mktemp)"; rows="$(mktemp)"
  if ! find "$pool" -mindepth 1 -maxdepth 1 -type d \
         ! -name "$REAPING_DIR_NAME" ! -name "$SIZE_CACHE_DIR_NAME" ! -name "$PRESERVED_DIR_NAME" -print0 >"$found"; then
    printf 'gc-stale-incidents: pool %s: find could not enumerate the pool\n' "$pool" >&2
    incomplete=1
  fi
  while IFS= read -r -d '' entry; do
    name="${entry##*/}"
    if [[ "$name" == *$'\t'* || "$name" == *$'\n'* ]]; then
      printf 'gc-stale-incidents: pool %s: entry with a tab/newline in its name is not managed: %q\n' "$pool" "$name" >&2
      continue
    fi
    if ! identity="$(_entry_identity "$entry")"; then
      # Gone between the listing and the stat is a removal by someone else.
      [[ -e "$entry" || -L "$entry" ]] || continue
      printf 'gc-stale-incidents: pool %s: entry %s is there but could not be stat-ed\n' "$pool" "$name" >&2
      incomplete=1
      continue
    fi
    printf '%s\t%s\t%s\n' "${identity%% *}" "${identity#* }" "$name" >>"$rows"
  done <"$found"
  sort -n "$rows" || incomplete=1
  rm -f "$found" "$rows"
  return "$incomplete"
}

_reap_leftover_tombstones

scan_failed=0
_scan_failure() {
  printf 'gc-stale-incidents: pool %s: %s; nothing is removed on this incomplete scan\n' "$pool" "$1" >&2
  scan_failed=1
}

# ----- Pass 1: TTL eviction (mtime only: no sizing, no lock while selecting) -----
# ``find -mtime +N`` keeps the selection rule this script has always had.
ttl_listing=""
if ! ttl_paths="$(find "$pool" -mindepth 1 -maxdepth 1 -type d ! -name "$PRESERVED_DIR_NAME" -mtime "+${ttl_days}")"; then
  _scan_failure "find could not select the entries older than ${ttl_days} day(s)"
elif ! ttl_listing="$(_list_entries)"; then
  ttl_listing=""
  _scan_failure "the entry listing for the TTL pass is incomplete"
fi
while IFS=$'\t' read -r e_mtime e_ident e_name; do
  [[ -n "$e_name" ]] || continue
  case $'\n'"$ttl_paths"$'\n' in *$'\n'"$pool/$e_name"$'\n'*) ;; *) continue ;; esac
  if (( dry_run )); then deleted_by_ttl=$((deleted_by_ttl + 1)); continue; fi
  if _remove_entry "$e_name" "$e_mtime $e_ident" 0; then deleted_by_ttl=$((deleted_by_ttl + 1)); fi
done <<<"$ttl_listing"

# ----- Pass 2: size cap, on PROVEN sizes only -----
# The measurer must answer one row per listed entry; a crash or short answer is
# NOT an empty pool (size pass skipped, exit 6). Its exit 7 = size cache degraded.
size_listing=""; measured=""; measure_rc=0; cache_degraded=0
measure_deadline="$(python3 -c 'import sys, time; print(time.monotonic() + float(sys.argv[1]))' "$measure_budget")"
if (( scan_failed )); then
  : # The TTL pass could not scan the pool: the size pass does not run either.
elif ! size_listing="$(_list_entries)"; then
  size_listing=""
  _scan_failure "the entry listing for the size pass is incomplete"
elif [[ -n "$size_listing" ]]; then
  measured="$(printf '%s\n' "$size_listing" | python3 "$_mutation_dir/gc_incidents_measure.py" \
    "$pool" "$pool/$SIZE_CACHE_DIR_NAME" "$measure_budget" "$measure_deadline")" || measure_rc=$?
  if (( measure_rc == 7 )); then
    cache_degraded=1
  elif (( measure_rc != 0 )); then
    measured=""
    _scan_failure "gc_incidents_measure.py exited $measure_rc"
  fi
  if [[ -n "$measured" && "$(grep -c . <<<"$measured")" != "$(grep -c . <<<"$size_listing")" ]]; then
    measured=""
    _scan_failure "gc_incidents_measure.py did not answer one row per listed entry"
  fi
fi
preserved_gb="$(_preserved_gb)" || preserved_gb=null  # the summary still prints: entries may be gone already

known_kb=0; unmeasured=0; remaining=0
m_mtimes=(); m_idents=(); m_kbs=(); m_names=()
while IFS=$'\t' read -r e_mtime e_ident e_kb e_name; do
  [[ -n "$e_name" ]] || continue
  m_mtimes+=("$e_mtime"); m_idents+=("$e_ident"); m_kbs+=("$e_kb"); m_names+=("$e_name")
  remaining=$((remaining + 1))
  if [[ "$e_kb" == "?" ]]; then unmeasured=$((unmeasured + 1)); else known_kb=$((known_kb + e_kb)); fi
done <<<"$measured"

_known_exceeds_cap() {
  LC_ALL=C awk -v kb="$known_kb" -v m="$max_gb" 'BEGIN { exit (kb/1024/1024 > m) ? 0 : 1 }'
}

idx=0
changed_unsized=0
while (( remaining > 1 )) && _known_exceeds_cap; do
  if (( ! dry_run )); then
    rc=0
    _remove_entry "${m_names[$idx]}" "${m_mtimes[$idx]} ${m_idents[$idx]}" 1 || rc=$?
    if (( rc == 1 )); then break; fi
    if (( rc == 0 )); then deleted_by_size=$((deleted_by_size + 1)); fi
  else
    deleted_by_size=$((deleted_by_size + 1))
  fi
  # A changed entry that is still there has a size nobody measured.
  if (( ! dry_run )) && (( rc == 3 )) && [[ -d "$pool/${m_names[$idx]}" ]]; then changed_unsized=$((changed_unsized + 1)); fi
  if [[ "${m_kbs[$idx]}" == "?" ]]; then unmeasured=$((unmeasured - 1)); else known_kb=$((known_kb - m_kbs[idx])); fi
  remaining=$((remaining - 1))
  idx=$((idx + 1))
done

unmeasured=$((unmeasured + changed_unsized))
if (( scan_failed )); then
  # Nothing was sized: every entry still there is unmeasured (best-effort count).
  unmeasured="$(_pool_entry_count "$pool")" || unmeasured=0
fi
final_gb="$(LC_ALL=C awk -v kb="$known_kb" 'BEGIN { printf "%.3f", kb/1024/1024 }')"
size_proven=true
if (( unmeasured > 0 || scan_failed )); then
  size_proven=false
  printf 'gc-stale-incidents: pool %s: SIZE NOT PROVEN -- %d entr(ies) could not be measured (budget %ss); %s GB is only a LOWER BOUND and nothing was removed on an unproven size. The size cache fills across runs; a pool that stays unproven needs an operator.\n' \
    "$pool" "$unmeasured" "$measure_budget" "$final_gb" >&2
fi
emit_json "$deleted_by_ttl" "$deleted_by_size" "$final_gb" "$size_proven" "$unmeasured" "$skipped_changed" "$preserved_gb"

if (( rm_failures > 0 )) || [[ "$preserved_gb" == null ]]; then exit 5; fi
if [[ "$size_proven" == false ]]; then exit 6; fi
if (( cache_degraded )); then
  printf 'gc-stale-incidents: pool %s: the size cache %s could not be maintained; sizes were measured, but every run pays the full scan until it is repaired.\n' \
    "$pool" "$pool/$SIZE_CACHE_DIR_NAME" >&2
  exit 7
fi
exit 0
