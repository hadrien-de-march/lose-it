#!/bin/bash
# ci-scratch-prune.sh — delete stale CI basetemp dirs from the scratch volume.
#
# WHY: a CI-private scratch volume (RAM disk or on-disk fallback, see
# ci-ramdisk.sh) fills with one pytest basetemp per lane per run. A full
# volume reds EVERY lane in seconds with `mkdtemp failed ...: No space left
# on device` and no FAILED line. A SEPARATE script so it runs BY HAND on a
# full volume and is testable without a RAM disk; invoked every tick by the
# ci-ramdisk LaunchAgent (no second agent to install and forget).
#
#   bash scripts/ci-scratch-prune.sh [scratch-root]     # default: $HOME/ci-scratch
#
# TWO PASSES: the CI-private scratch volume (broad allowlist) and the SHARED
# /tmp (one narrow glob for lanes' own `--basetemp=/tmp/pytest-<run id>-…`),
# so no lane wipes /tmp at its own start and kills a concurrent run's root.
# Override the shared root with CI_SCRATCH_PRUNE_SHARED_TMP (tests use it).
set -u

# Minimum age before deletion, rendered from `scratch.prune_after_hours`
# (default 24h) so a consumer sizes it to its longest lane. Generous on
# purpose: over-deletion is the worse error, and with no `gh` auth the age
# is the only signal this janitor has about which runs are in flight.
PRUNE_AGE_HOURS="${CI_SCRATCH_PRUNE_AGE_HOURS:-24}"

# Below this much free space, the prune reports ::warning:: instead of info —
# it means something is filling the volume faster than stale dirs free it.
PRUNE_WARN_FREE_PCT="${CI_SCRATCH_PRUNE_WARN_FREE_PCT:-25}"

# The shapes the lanes create: an ALLOWLIST, never a wildcard (the volume
# also holds caches). Broad is safe only because the scratch root is
# CI-private; the shared-/tmp pass below gets its own, much narrower list.
PRUNE_NAME_GLOBS=(
  'pytest-*'            # pytest --basetemp per lane/shard/partition
  'ci-pytest-parts.*'   # a pytest-file-partitions runner's mktemp dir
  'agent-review-*'      # agent-review CLI sandboxes (often read-only, see below)
)

# SECOND PASS: the SHARED on-disk /tmp. A lane passing
# `--basetemp=/tmp/pytest-<run id>-…` never reaches the scratch volume, so a
# CANCELLED lane leaks its tree forever. Wiping pytest's DEFAULT root
# (`pytest-of-<user>`) at lane start instead would delete the LIVE root of
# every concurrent same-user pytest run on the host.
PRUNE_SHARED_TMP="${CI_SCRATCH_PRUNE_SHARED_TMP:-/tmp}"

# The control files used to enumerate the shared tmpfs must not live ON that
# tmpfs. At 100% /tmp cannot create the list file needed to discover the
# stale directories that would free it, turning a scheduled repair into a
# successful-looking no-op.
PRUNE_CONTROL_TMPDIR="${CI_SCRATCH_PRUNE_CONTROL_TMPDIR:-${TMPDIR:-/tmp}}"

# The `[0-9]` after `pytest-` is LOAD-BEARING: it matches ONLY the
# lane-scoped `pytest-<run id>-…` form and CANNOT match `pytest-of-<user>`,
# the live default root of every local/agent pytest run. Never relax it, and
# never add a glob whose first character after `pytest-` admits a letter.
PRUNE_SHARED_TMP_NAME_GLOBS=(
  'pytest-[0-9]*'       # /tmp/pytest-<run-id>-<job>-<shard> lane basetemps
)

# Diagnostics on STDERR, data on STDOUT. Load-bearing, not style: _find_stale's
# directory list IS its stdout and the caller redirects it to a file, so a log
# line on stdout would be captured as a fake directory name AND would vanish
# from the operator's view. Under launchd both streams land in the same log.
log() { echo "$(date +%FT%T) ci-scratch-prune: $*" >&2; }

# _find_stale <root> <glob...> — print stale dirs, NUL-delimited. FAILS LOUD.
#
# The globs are ARGUMENTS, not a global, so the broad scratch allowlist can
# never leak onto /tmp. find's stderr is CAPTURED and a non-zero find fails
# the caller: a swallowed failure would read as a clean, empty pass.
_find_stale() {
  local root="$1"
  shift
  if [ "$#" -eq 0 ]; then
    log "::error:: _find_stale called with no name globs for $root — refusing to scan, an empty allowlist would make find match EVERY direct child"
    return 2
  fi
  local -a name_args=()
  local glob
  for glob in "$@"; do
    [ "${#name_args[@]}" -eq 0 ] || name_args+=(-o)
    name_args+=(-name "$glob")
  done

  # -maxdepth 1: only a lane's OWN top-level basetemp matches. -mmin: BSD
  # -mtime has day granularity. -print0: a name with a literal newline would
  # otherwise split into TWO deletion targets, one a bogus relative path.
  # find's stdout (the list) goes to fd 3, this function's stdout; only its
  # stderr is captured, so no control file is needed.
  local find_err rc=0
  { find_err="$(find "$root" -maxdepth 1 -type d \( "${name_args[@]}" \) \
       -mmin "+$(( PRUNE_AGE_HOURS * 60 ))" -print0 2>&1 1>&3 3>&-)" || rc=$?; } 3>&1
  if [ "$rc" -ne 0 ]; then
    log "::warning:: find failed (exit ${rc}) scanning $root — the janitor cannot see what to prune and the volume WILL fill: ${find_err//$'\n'/ }"
  fi
  return "$rc"
}

# _delete_all <cause-dir> <dir...> — chmod then rm, in parallel.
#
# chmod FIRST: some tests leave read-only trees a plain `rm -rf` stops on.
# Parallel: sequential rm -rf measured minutes for a few hundred dirs. NOT
# `xargs -I{}`: BSD xargs caps its replacement at 255 bytes and fails the
# WHOLE batch on a long path; positional args to `sh -c` have no such cap.
#
# Each worker CAPTURES its chmod/rm stderr: a surviving directory gets its
# own record file in <cause-dir> (path NUL cause), never interleaved with
# another worker's, so `_retry_survivors` can name EVERY failed deletion with
# its cause, past its retry cap too. An empty <cause-dir> records nothing.
# `chmod -R -- u+w`, not `-R u+w --`: BSD chmod reads a `--` after the mode
# as a FILE ("--: No such file or directory", measured on macOS).
# A worker that cannot RECORD a cause exits 1, xargs then exits non-zero, and the
# parent folds that into this function's status: a later successful retry
# must not erase the infrastructure failure.
_delete_all() {
  local cause_dir="$1"
  shift
  local -a st
  # shellcheck disable=SC2016 # the worker script expands its OWN positional args
  printf '%s\0' "$@" \
    | xargs -0 -P 6 sh -c '
        cause_dir="$1"
        shift
        status=0
        for d in "$@"; do
          err="$(chmod -R -- u+w "$d" 2>&1 1>/dev/null; rm -rf -- "$d" 2>&1 1>/dev/null)"
          [ -e "$d" ] || continue
          [ -n "$cause_dir" ] || continue
          if ! rec="$(mktemp "$cause_dir/cause.XXXXXX")" \
             || ! printf "%s\0%s" "$d" "${err:-still present after chmod+rm, which printed no stderr}" >"$rec"; then
            echo "ci-scratch-prune: ::warning:: could not record the deletion cause for $d in $cause_dir (mktemp/write error just above): ${err:-no stderr from chmod/rm}" >&2
            status=1
          fi
        done
        exit "$status"
      ' _ "$cause_dir"
  st=("${PIPESTATUS[@]}")
  if [ "${st[0]}" -ne 0 ] || [ "${st[1]}" -ne 0 ]; then
    log "::warning:: the parallel deletion batch failed (printf exit ${st[0]}, xargs exit ${st[1]}: a non-zero xargs status means a worker could not record a cause, see its line above, or xargs itself failed); this pass is NOT clean"
    return 1
  fi
}

# _first_pass_cause <cause-dir> <victim> — print the stderr `_delete_all`
# recorded for <victim>, newlines flattened so it stays on one log line.
_first_pass_cause() {
  local rec rec_path rec_cause
  [ -n "$1" ] || { printf '%s' "first-pass cause unrecorded (no cause control directory)"; return 0; }
  for rec in "$1"/cause.*; do
    [ -f "$rec" ] || continue
    rec_path="" rec_cause=""
    # The cause is the record's last field and carries no trailing NUL, so
    # its read reaches EOF and returns non-zero AFTER filling the variable.
    { IFS= read -r -d '' rec_path; IFS= read -r -d '' rec_cause; } <"$rec" \
      || [ -n "$rec_cause" ] || { printf '%s' "first-pass cause unreadable ($rec, error just above)"; return 0; }
    if [ "$rec_path" = "$2" ]; then
      printf '%s' "$(printf '%s' "$rec_cause" | tr '\n' ' ')"
      return 0
    fi
  done
  printf '%s' "first-pass cause unrecorded (no record for this path in $1)"
}

# _retry_one <root> <cause-dir> <victim> — one more chmod+rm on a survivor.
# The retry can genuinely succeed (a transient lock clearing between the
# first attempt and this one), so the outcome is RECHECKED, not assumed.
# Returns 0 when the victim is gone, 1 when it is still present.
_retry_one() {
  local root="$1" cause_dir="$2" victim="$3" retry_err
  retry_err="$(chmod -R -- u+w "$victim" 2>&1 1>/dev/null; rm -rf -- "$victim" 2>&1 1>/dev/null)"
  if [ -e "$victim" ]; then
    log "::warning:: could NOT delete $victim in $root — retry: ${retry_err:-still present after a chmod+rm retry, no stderr on the retry either}; first pass: $(_first_pass_cause "$cause_dir" "$victim")"
    return 1
  fi
  log "removed $victim in $root on a retry (transient lock or permission cleared between passes)"
}

# _retry_survivors <root> <attempted> <cause-dir> <survivor...> — retry up
# to `retry_cap` survivors, but REPORT every one by path and cause: the cap
# bounds the retries, never the reporting. Returns 0 iff all cleared.
_retry_survivors() {
  local root="$1" attempted="$2" cause_dir="$3"
  shift 3
  local -a survivors=("$@")
  local removed=$(( attempted - ${#survivors[@]} ))
  local tried=0 retry_cap=10 still_stuck=0
  local victim
  for victim in "${survivors[@]}"; do
    if [ "$tried" -lt "$retry_cap" ]; then
      tried=$(( tried + 1 ))
      _retry_one "$root" "$cause_dir" "$victim" || still_stuck=$(( still_stuck + 1 ))
      continue
    fi
    still_stuck=$(( still_stuck + 1 ))
    log "::warning:: could NOT delete $victim in $root — not retried (retry cap ${retry_cap} reached); first pass: $(_first_pass_cause "$cause_dir" "$victim")"
  done
  if [ "$still_stuck" -eq 0 ]; then
    log "removed $((removed + ${#survivors[@]})) dir(s) older than ${PRUNE_AGE_HOURS}h in $root (all ${#survivors[@]} initial survivor(s) cleared on retry)"
    return 0
  fi
  log "::warning:: could NOT delete ${still_stuck} of ${attempted} stale dir(s) in $root (removed $((removed + ${#survivors[@]} - still_stuck))); the volume will keep filling until this is resolved — check permissions and whether a process still holds them open (see the per-directory causes just above)."
  return 1
}

# _free_pct_of <root> — print the free-space percentage of <root>'s volume,
# or fail, logging df's exit status and stderr (or its unparseable output),
# rather than print a guess.
_free_pct_of() {
  local out rc=0 pct
  out="$(df -P "$1" 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    log "::warning:: df -P $1 failed (exit ${rc}), free-space check skipped: ${out//$'\n'/ }"
    return 1
  fi
  pct="$(printf '%s\n' "$out" | awk '$5 ~ /^[0-9]+%$/ {sub(/%/,"",$5); print 100-$5; exit}')"
  case "$pct" in
    '' | *[!0-9]*)
      log "::warning:: df -P $1 exited 0 but its output carries no parseable capacity column, free-space check skipped: $(printf '%s' "$out" | tr '\n' ' ')"
      return 1
      ;;
  esac
  printf '%s\n' "$pct"
}

# _report_free_space <root> <removed> — the CLEAN-PASS report: how many were
# removed and whether the volume is dangerously close to full. Low free space
# is a measured STATE, not a failure of this pass: it is a ::warning::, and
# returns 0 — a non-zero status would mark the agent failed on every tick of
# a busy but healthy host. A free-space check that could not RUN returns 1.
_report_free_space() {
  local root="$1" removed="$2" free_pct
  if ! free_pct="$(_free_pct_of "$root")"; then
    log "removed ${removed} dir(s) older than ${PRUNE_AGE_HOURS}h (free-space check FAILED, not a clean pass)"
    return 1
  fi
  if [ "$free_pct" -lt "$PRUNE_WARN_FREE_PCT" ]; then
    # Root-agnostic wording: this reports for the scratch volume AND for the
    # shared /tmp, and a full boot volume is just as lane-fatal.
    log "::warning:: removed ${removed} dir(s) older than ${PRUNE_AGE_HOURS}h but only ${free_pct}% of $root is free — a full temp volume reds every lane in seconds with 'No space left on device' and no FAILED line. Something is filling it faster than this prunes."
  else
    log "removed ${removed} dir(s) older than ${PRUNE_AGE_HOURS}h (${free_pct}% free)"
  fi
}

# _report <root> <attempted> <cause-dir> <survivor...> — say what was
# DELETED, verified.
#
# Counting what was FOUND rather than what was REMOVED is how a janitor logs
# "pruned N" at a nearly-full volume forever. The janitor written to end that
# defect class is not allowed to have it.
_report() {
  local root="$1" attempted="$2" cause_dir="$3"
  shift 3
  if [ "$#" -gt 0 ]; then
    _retry_survivors "$root" "$attempted" "$cause_dir" "$@"
    return $?
  fi
  _report_free_space "$root" "$attempted"
}

# _make_cause_dir — print a fresh per-pass cause control directory (never on
# the volume being pruned), or log path, exit status and stderr and fail.
# `2>&1` is safe: a succeeding mktemp prints only the path. The template is
# spelled literally in the call so a static GNU-mktemp portability scan can see
# its XXXXXX (a variable hides it).
_make_cause_dir() {
  local template="${PRUNE_CONTROL_TMPDIR}/ci-scratch-prune-causes.XXXXXX" out rc=0
  out="$(mktemp -d "${PRUNE_CONTROL_TMPDIR}/ci-scratch-prune-causes.XXXXXX" 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    log "::warning:: could not create the deletion-cause control directory $template (mktemp -d exit ${rc}): ${out:-no stderr}; failed deletions are still reported by path but without their first-pass cause, and this pass is NOT clean"
    return 1
  fi
  printf '%s\n' "$out"
}

# _drop <path> — remove a control file or directory, or log its path, rm's
# exit status and stderr and fail: a leaked control path grows every tick.
_drop() {
  local out rc=0
  out="$(rm -rf -- "$1" 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ] || [ -e "$1" ]; then
    log "::warning:: could not remove the control path $1 (rm -rf exit ${rc}): ${out:-no stderr, yet it is still present}; this pass is NOT clean"
    return 1
  fi
}

# _delete_and_report <root> <stale...> — delete every stale dir, then report
# what survived, each survivor with its own recorded first-pass cause. Fails
# when any step failed: a survivor, a failed report, or a control directory
# that could not be created or removed.
_delete_and_report() {
  local root="$1"
  shift
  local cause_dir rc=0
  cause_dir="$(_make_cause_dir)" || { rc=1; cause_dir=""; }
  _delete_all "$cause_dir" "$@" || rc=1

  local -a survivors=()
  local dir
  for dir in "$@"; do
    [ -e "$dir" ] && survivors+=("$dir")
  done
  # `"${survivors[@]}"` on an EMPTY array is `unbound variable` under `set -u`
  # on bash 3.2 (the fleet's `/bin/bash`): guard it rather than drop `set -u`.
  if [ "${#survivors[@]}" -eq 0 ]; then
    _report "$root" "$#" "$cause_dir" || rc=1
  else
    _report "$root" "$#" "$cause_dir" "${survivors[@]}" || rc=1
  fi
  if [ -n "$cause_dir" ]; then
    _drop "$cause_dir" || rc=1
  fi
  return "$rc"
}

# _prune_dir <dir> <glob...> — one pass over one directory. Returns non-zero
# on a discovery failure or an undeletable victim; the caller aggregates
# across passes so one failing root cannot hide the other's result.
_prune_dir() {
  local root="$1"
  shift
  [ -d "$root" ] || return 0

  # Via a temp FILE, not `< <(_find_stale ...)`: a process substitution's
  # exit status is NOT the status of the enclosing `while`, so a failed
  # discovery would yield an empty list and this function would return 0 in
  # silence — the janitor reporting a clean pass while the volume filled.
  local list_file
  list_file="$(mktemp "${PRUNE_CONTROL_TMPDIR}/ci-scratch-prune-list.XXXXXX")" || {
    log "::warning:: could not create the stale-list control file in ${PRUNE_CONTROL_TMPDIR}; refusing to claim a clean prune"
    return 1
  }
  if ! _find_stale "$root" "$@" >"$list_file"; then
    _drop "$list_file"
    return 1
  fi

  local -a stale=()
  local dir
  # -d '' reads NUL-delimited records (bash 3.2 supports `read -d ''`),
  # matching `_find_stale`'s `-print0` — a directory name containing a
  # literal newline must never split into two records.
  local rc=0
  while IFS= read -r -d '' dir; do
    if [ -n "$dir" ]; then stale+=("$dir"); fi
  done <"$list_file" || { log "::warning:: could not read the stale-list control file $list_file (error just above)"; rc=1; }
  _drop "$list_file" || rc=1

  # Silent when there is nothing to do: a janitor that logs every tick gets muted.
  [ "${#stale[@]}" -eq 0 ] && return "$rc"

  _delete_and_report "$root" "${stale[@]}" || rc=1
  return "$rc"
}

prune_stale_scratch() {
  local rc=0

  # Pass 1 — the CI-private scratch volume / on-disk fallback.
  _prune_dir "$1/tmp" "${PRUNE_NAME_GLOBS[@]}" || rc=1

  # Pass 2 — the SHARED on-disk /tmp, narrow allowlist only. Skipped when it
  # resolves to the same directory as pass 1 (the on-disk fallback root can
  # be under /private/tmp), so a victim is never counted or reported twice.
  local shared="$PRUNE_SHARED_TMP"
  if [ -d "$shared" ]; then
    local shared_real scratch_real
    # macOS's `/tmp` is ITSELF a symlink to `/private/tmp`, and BSD `find`
    # does not descend into a symlinked starting operand: resolving the real
    # path first is what makes this pass find anything AT ALL on macOS.
    if ! shared_real="$(cd "$shared" && pwd -P)"; then
      log "::warning:: could not resolve the real path of shared root $shared (cd's error is just above); skipping the shared-/tmp pruning pass this tick"
      return 1
    fi
    if [ -d "$1/tmp" ]; then
      if ! scratch_real="$(cd "$1/tmp" && pwd -P)"; then
        log "::warning:: could not resolve the real path of $1/tmp (cd's error is just above); comparing the shared root against the unresolved path, and this pass is NOT clean"
        scratch_real="$1/tmp"
        rc=1
      fi
    else
      scratch_real=""
    fi
    if [ "$shared_real" = "$scratch_real" ]; then
      return "$rc"
    fi
    _prune_dir "$shared_real" "${PRUNE_SHARED_TMP_NAME_GLOBS[@]}" || rc=1
  fi

  return "$rc"
}

# Only run when EXECUTED, so tests (and ci-ramdisk.sh) can source the
# function without triggering a prune. `$0` differs from BASH_SOURCE[0]
# under `source`.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  prune_stale_scratch "${1:-$HOME/ci-scratch}"
fi
