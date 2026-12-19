#!/usr/bin/env bash
# Sweep orphan ``hstack-worktree-*.lock`` dirs from a tmpfs.
#
# Usage:
#   gc-stale-worktree-locks.sh [tmpdir] [--min-age-hours N] [--dry-run]
#
# Default tmpdir=/tmp, min-age-hours=1. A lock dir is considered an
# orphan candidate when EITHER:
#   (a) its ``slot_root_path`` file is missing entirely, OR
#   (b) the path that file names no longer exists on disk.
# Deleted only when ALSO older than --min-age-hours (race-safety: a
# freshly-created lock dir whose target directory hasn't yet been
# created is normal).
#
# Stdout (JSON):
#   {"tmpdir":"...", "examined":N, "deleted":N, "kept":N,
#    "reasons":{"target_exists":N, "fresh":N}, "dry_run":bool}
#
# Exit codes:
#   0  success (or no-op when tmpdir absent / no matching dirs)
#   4  argv error
#   5  rm -rf failure, or a lock whose metadata could not be read (that lock is
#      kept and named on stderr; JSON still emitted)
#
# Origin: 2026-05-22 — discovered 9,718 stale
# ``/tmp/loseit-worktree-*.lock`` dirs left by CI test fixtures whose
# target slot dirs had been GC'd long ago. The lock-dir mtime + the
# slot_root_path sentinel give us enough to reap without disturbing
# any actually-live operator coordination.

set -euo pipefail

# LOCKING (hstack#2981). The host-wide worktree mutation mutex is NOT held for
# the run: enumeration and classification are unlocked, and each deletion
# candidate is handed to ``--remove-one``, a re-execution of this script under
# the mutex for that one lock dir, which re-runs ``_classify`` from scratch and
# deletes only when it still answers ``delete``. A claim that re-created the
# target or touched the lock dir between the survey and the removal therefore
# keeps it. Started inside a caller's transaction, the same check-and-remove
# runs in-process under the mutex the caller already holds.

_mutation_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
_self="$_mutation_dir/$(basename "${BASH_SOURCE[0]}")"
# shellcheck source=worktree-mutation-lock.sh
source "$_mutation_dir/worktree-mutation-lock.sh"
# shellcheck source=worktree-slot-populating.sh
source "$_mutation_dir/worktree-slot-populating.sh"
# The longest one candidate's locked step may hold the mutex. UNVALIDATED: the
# 300s bound ``worktree-claim.sh clean`` uses; the step is two stats and an rm.
hold_bound="${HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS:-300}"

# Print ``target_exists``, ``fresh`` or ``delete`` for one lock dir. Returns 1, naming the
# lock and the cause on stderr, when its metadata cannot be read: unreadable is NOT absent,
# and reading it as absent would delete a live claim's lock.
# A claim still populating its slot outside the mutex (hstack#5683) is a claim in progress: kept as fresh.
_classify() {
  if _slot_populating "$1"; then printf 'fresh'; return 0; fi
  _classify_unmarked "$@"
}

_classify_unmarked() {
  local lock_dir="$1" min_age_minutes="$2" slot_target="" aged=""
  if [[ -e "$lock_dir/slot_root_path" ]]; then
    # The WHOLE file, exact bytes: ``head -n1`` would cut a path holding a newline, and a bare
    # ``$(...)`` strips EVERY trailing newline, so either finds a truncated path absent and deletes
    # a live lock. The ``x`` sentinel keeps them; then strip only the ONE terminator the writer
    # adds (``echo "$wt_path" > slot_root_path`` in worktree-claim-prepare.sh).
    if ! slot_target="$(cat -- "$lock_dir/slot_root_path" && printf x)"; then
      printf 'gc-stale-worktree-locks: %s: cannot read slot_root_path (cat failed); keeping the lock\n' "$lock_dir" >&2
      return 1
    fi
    slot_target="${slot_target%x}"
    slot_target="${slot_target%$'\n'}"
    if [[ -n "$slot_target" && -e "$slot_target" ]]; then
      printf 'target_exists'
      return 0
    fi
  fi
  # Age gate. find -mmin uses the dir's mtime as the reference; 0 means any age.
  if (( min_age_minutes > 0 )); then
    if ! aged="$(find "$lock_dir" -maxdepth 0 -mmin "+${min_age_minutes}" -print)"; then
      printf 'gc-stale-worktree-locks: %s: cannot read the lock age (find failed); keeping the lock\n' "$lock_dir" >&2
      return 1
    fi
    if [[ -z "$aged" ]]; then
      printf 'fresh'
      return 0
    fi
  fi
  printf 'delete'
}

# An internal entry point is not authorisation: ``--remove-one`` takes any argv, so the path itself must
# prove it is a claim lock before anything is deleted. Accept only an absolute path with no ``.``/``..``
# component, a real directory (not a symlink) whose name is ``hstack-worktree-*.lock``. Returns 1 naming
# the rejected path on stderr.
_lock_path_is_valid() {
  local lock_dir="$1" why=""
  if [[ "$lock_dir" != /* ]]; then
    why="not an absolute path"
  elif [[ "/$lock_dir/" == */../* || "/$lock_dir/" == */./* ]]; then
    why="has a . or .. component"
  elif [[ -L "$lock_dir" ]]; then
    why="is a symlink"
  elif [[ -e "$lock_dir" && ! -d "$lock_dir" ]]; then
    why="is not a directory"
  elif [[ "$(basename -- "$lock_dir")" != hstack-worktree-*.lock ]]; then
    why="is not named hstack-worktree-*.lock"
  fi
  [[ -z "$why" ]] && return 0
  printf 'gc-stale-worktree-locks: refusing to remove %s: it %s, so it is not a claim lock\n' "$lock_dir" "$why" >&2
  return 1
}

# Re-validate and remove ONE lock dir; the caller holds the mutex. Removes ONLY on an explicit
# ``delete`` verdict. Exit 0 deleted, 3 kept (target now exists), 6 kept (now fresh),
# 7 already gone, 5 rm failed, 8 kept (metadata unreadable or no verdict), 9 refused (not a claim lock).
_remove_one() {
  local lock_dir="$1" min_age_minutes="$2" verdict
  _lock_path_is_valid "$lock_dir" || return 9
  [[ -e "$lock_dir" ]] || return 7
  verdict="$(_classify "$lock_dir" "$min_age_minutes")" || return 8
  case "$verdict" in
    target_exists) return 3 ;;
    fresh) return 6 ;;
    delete) ;;
    *) printf 'gc-stale-worktree-locks: %s: unexpected verdict %q; keeping the lock\n' "$lock_dir" "$verdict" >&2; return 8 ;;
  esac
  rm -rf -- "$lock_dir" || return 5
}

if [[ "${1:-}" == "--remove-one" ]]; then
  [[ $# -eq 3 && "$3" =~ ^[0-9]+$ ]] || { printf 'gc-stale-worktree-locks: --remove-one is internal\n' >&2; exit 4; }
  # Re-executes this one call under the mutex, or verifies the inherited one.
  _worktree_mutation_start "$@" || exit 1
  rc=0
  _remove_one "$2" "$3" || rc=$?
  exit "$rc"
fi

# Invoked from inside a caller's transaction: verify it ONCE, then remove in-process.
locked_by_caller=0
if [[ -n "${HSTACK_WORKTREE_MUTATION_FD+x}" || -n "${HSTACK_WORKTREE_MUTATION_PID+x}" ]]; then
  _worktree_mutation_start "$@" || exit 1
  locked_by_caller=1
fi

tmpdir=""
min_age_hours=1
dry_run=0
positional=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --min-age-hours)
      [[ $# -ge 2 ]] || { printf 'gc-stale-worktree-locks: --min-age-hours requires a value\n' >&2; exit 4; }
      min_age_hours="$2"; shift 2 ;;
    --dry-run) dry_run=1; shift ;;
    --*) printf 'gc-stale-worktree-locks: unknown flag %s\n' "$1" >&2; exit 4 ;;
    *)
      if (( positional > 0 )); then
        printf 'gc-stale-worktree-locks: extra positional argument %s\n' "$1" >&2; exit 4
      fi
      tmpdir="$1"; positional=1; shift ;;
  esac
done
tmpdir="${tmpdir:-/tmp}"
if ! [[ "$min_age_hours" =~ ^[0-9]+$ ]]; then
  printf 'gc-stale-worktree-locks: --min-age-hours must be a non-negative integer (got %s)\n' "$min_age_hours" >&2
  exit 4
fi
if ! [[ "$hold_bound" =~ ^[1-9][0-9]*$ ]]; then
  printf 'gc-stale-worktree-locks: HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS must be a positive whole number of seconds (got %s)\n' "$hold_bound" >&2
  exit 4
fi
dry_run_json=$([ "$dry_run" -eq 1 ] && echo true || echo false)

if [[ ! -d "$tmpdir" ]]; then
  printf '{"tmpdir":"%s","examined":0,"deleted":0,"kept":0,"reasons":{"target_exists":0,"fresh":0},"dry_run":%s}\n' \
    "$tmpdir" "$dry_run_json"
  exit 0
fi

# Candidates are built as "$tmpdir/<name>", and the locked step accepts only an
# absolute path, so a relative tmpdir is resolved here, once, to its physical path.
# The ``x`` sentinel keeps a directory name that ends in a newline; pwd adds exactly one more.
if ! tmpdir_abs="$(cd -- "$tmpdir" && pwd -P && printf x)" || [[ "$tmpdir_abs" == x ]]; then
  printf 'gc-stale-worktree-locks: cannot resolve the lock directory %s to an absolute path\n' "$tmpdir" >&2
  exit 4
fi
tmpdir_abs="${tmpdir_abs%x}"
tmpdir_abs="${tmpdir_abs%$'\n'}"
tmpdir_given="$tmpdir"
tmpdir="$tmpdir_abs"

# ``-mmin +<N>`` is portable BSD/GNU; convert hours → minutes so a 0
# means "any age", matching --min-age-hours=0 semantics.
min_age_minutes=$((min_age_hours * 60))

examined=0
deleted=0
kept_target_exists=0
kept_fresh=0
rm_failures=0

# Remove one surveyed candidate under the mutex; fold the re-validated verdict into the counters.
_remove_candidate() {
  local rc=0
  if (( locked_by_caller )); then
    _remove_one "$1" "$min_age_minutes" || rc=$?
  else
    python3 "$_mutation_dir/worktree_mutation_lock.py" --exec-bounded "$hold_bound" \
      "$BASH" "$_self" --remove-one "$1" "$min_age_minutes" || rc=$?
  fi
  case "$rc" in
    0) deleted=$((deleted + 1)) ;;
    3) kept_target_exists=$((kept_target_exists + 1)) ;;
    6) kept_fresh=$((kept_fresh + 1)) ;;
    7) ;;
    *)
      printf 'gc-stale-worktree-locks: %s: the locked removal step ended with status %d (5 = rm failed, 8 = metadata unreadable, 9 = not a claim lock, 124 = hold bound hit)\n' "$1" "$rc" >&2
      rm_failures=$((rm_failures + 1))
      ;;
  esac
}

# Enumerate candidates. The pattern is fixed; ``find`` keeps it tidy.
candidates=()
while IFS= read -r -d '' candidate; do
  candidates+=("$candidate")
done < <(find "$tmpdir" -mindepth 1 -maxdepth 1 -type d -name 'hstack-worktree-*.lock' -print0 2>/dev/null || true)

for lock_dir in "${candidates[@]}"; do
  examined=$((examined + 1))
  if ! verdict="$(_classify "$lock_dir" "$min_age_minutes")"; then
    rm_failures=$((rm_failures + 1))
    continue
  fi
  case "$verdict" in
    target_exists) kept_target_exists=$((kept_target_exists + 1)); continue ;;
    fresh) kept_fresh=$((kept_fresh + 1)); continue ;;
    delete) ;;
    *)
      printf 'gc-stale-worktree-locks: %s: unexpected verdict %q; keeping the lock\n' "$lock_dir" "$verdict" >&2
      rm_failures=$((rm_failures + 1))
      continue
      ;;
  esac
  if (( dry_run )); then
    deleted=$((deleted + 1))
    continue
  fi
  _remove_candidate "$lock_dir"
done

printf '{"tmpdir":"%s","examined":%d,"deleted":%d,"kept":%d,"reasons":{"target_exists":%d,"fresh":%d},"dry_run":%s}\n' \
  "$tmpdir_given" "$examined" "$deleted" "$((kept_target_exists + kept_fresh))" "$kept_target_exists" "$kept_fresh" "$dry_run_json"

if (( rm_failures > 0 )); then exit 5; fi
exit 0
