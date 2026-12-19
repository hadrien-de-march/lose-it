#!/usr/bin/env bash
# Repack CI runner checkouts whose ``.git`` has bloated into many packs.
#
# ``actions/checkout`` fetches on every job and each fetch can leave a NEW pack
# behind, and only this sweep repacks them (``host-janitor-tick`` runs it hourly,
# hstack#3760). The working tree stays small while ``.git`` grows without bound.
#
# Measured 2026-07-28 on the shared host, one checkout of a repo whose healthy
# clone is 1.3 GB:
#
#   count: 7740          size: 71.11 MiB
#   in-pack: 4402911     packs: 84        size-pack: 16.47 GiB
#   garbage: 4           size-garbage: 980.97 MiB
#
# Four runners held ~60 GB of ``.git`` that should have been ~5 GB.
#
# CONCURRENCY, and why this does NOT use ``--prune=now``:
#
#   A liveness probe answers for the instant it ran. Nothing here schedules
#   jobs, so a worker can always start immediately AFTER the probe and overlap
#   the repack; probing again afterwards would only narrow that window, not
#   close it. Rather than infer a guarantee the probe cannot give, the
#   OPERATION itself is made safe under a concurrent writer: ``git gc
#   --no-prune`` repacks and prunes NOTHING, so an object a concurrent fetch is
#   writing right now can never be a pruning candidate. ``--prune=now`` is the
#   form git documents as raising the risk of corruption when another process
#   writes concurrently, so it is not used.
#
#   The cutoff is passed EXPLICITLY on the command line rather than left to the
#   repository: a bare ``git gc`` takes its cutoff from ``gc.pruneExpire``, and
#   a checkout configured with ``gc.pruneExpire=now`` would then perform exactly
#   the immediate prune that is being avoided here -- the hazard re-enabled by
#   configuration this sweep does not own. ``--no-prune`` is a command-line
#   flag, so no repository or global config can override it.
#
#   The busy probe remains as a SCHEDULING courtesy -- it avoids spending CPU
#   against a runner that is mid-job -- not as the safety property. So it stops
#   applying above a ceiling: a runner that is always busy would otherwise never
#   be repacked (measured 2026-10-30: 89 packs, 27 GiB, 1 GiB/min at the peak).
#
# Usage:
#   gc-bloated-ci-checkouts.sh [--apply] [--runners-root PATH]
#                              [--min-packs N] [--ceiling-packs N]
#                              [--ceiling-gb N] [--stale-minutes N]
#                              [--json] [--quiet]
#
# DRY RUN BY DEFAULT. Default threshold: 10 packs (a healthy checkout has 1-2).
# Default ceiling: 40 packs or 10 GB of ``.git``, for a checkout that is over the
# threshold (a big ``.git`` in 2 packs has nothing to gain from a repack).
# Stale leftovers go first, at any pack count, past 60 minutes: ``tmp_pack_*`` in its pack
# directory and ``*.lock``, if nothing can hold them (``drop_stale_leftovers``).
#
# Fail-loud contract: a liveness probe that ERRORS is not "idle", a pack count
# that cannot be READ is not "below threshold", a size that cannot be MEASURED
# is not 0 MB, and a scan that could not traverse the whole pool is not a
# complete scan. Each is named on stderr regardless of ``--quiet``, itemised in
# the ``--json`` ``problems`` array, and makes the exit status non-zero.
#
# Repo-agnostic: the pool root comes from the canonical
# ``resolve_runner_pool_root`` in ``host_ci_config.sh`` (which honours
# ``<PREFIX>_RUNNERS_ROOT`` and refuses a split-brain), and repositories are
# discovered by walking that root. No repository, runner or account name
# appears in this file. Diagnostics and measurement come from
# ``gc_sweep_lib.sh``, installed beside this script and shared with the
# merged-PR worktree collector.
#
# Exit codes: 0 complete sweep, 1 sweep incomplete or an action failed,
#             2 usage error, 3 environment error.

set -euo pipefail

APPLY=0
JSON=0
QUIET=0
MIN_PACKS=10
CEILING_PACKS=40
CEILING_GB=10
STALE_MINUTES=60
RUNNERS_ROOT_OVERRIDE=""
freed_kb=0

GC_SWEEP_NAME="gc-bloated-ci-checkouts"
_self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The readability test is not redundant: ``.`` on a MISSING file exits the shell
# outright, so the ``||`` handler never runs and the operator would see only
# bash own "No such file or directory" with no hint of what needs installing.
[ -r "${_self_dir}/gc_sweep_lib.sh" ] || {
  printf '%s: cannot read the required module %s/gc_sweep_lib.sh; it is installed beside this script\n' \
    "$GC_SWEEP_NAME" "$_self_dir" >&2
  exit 3
}
# shellcheck source=/dev/null
. "${_self_dir}/gc_sweep_lib.sh" || {
  printf '%s: %s/gc_sweep_lib.sh failed while being sourced\n' \
    "$GC_SWEEP_NAME" "$_self_dir" >&2
  exit 3
}

while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --json) JSON=1 ;;
    --quiet) QUIET=1 ;;
    --min-packs) MIN_PACKS="${2:?--min-packs needs a value}"; shift ;;
    --ceiling-packs) CEILING_PACKS="${2:?--ceiling-packs needs a value}"; shift ;;
    --ceiling-gb) CEILING_GB="${2:?--ceiling-gb needs a value}"; shift ;;
    --stale-minutes) STALE_MINUTES="${2:?--stale-minutes needs a value}"; shift ;;
    --runners-root) RUNNERS_ROOT_OVERRIDE="${2:?--runners-root needs a value}"; shift ;;
    -h|--help) sed -n '2,69p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
  shift
done

require_count --min-packs "$MIN_PACKS"
require_count --ceiling-packs "$CEILING_PACKS"
require_count --ceiling-gb "$CEILING_GB"
require_count --stale-minutes "$STALE_MINUTES"
[ "$CEILING_GB" -le 1048576 ] || die "--ceiling-gb=$CEILING_GB is over 1048576 (1 PiB), which cannot be compared in KB"
CEILING_KB=$((10#$CEILING_GB * 1024 * 1024)) # 10#: a leading zero is not octal

if [ -n "$RUNNERS_ROOT_OVERRIDE" ]; then
  RUNNERS_ROOT="$RUNNERS_ROOT_OVERRIDE"
else
  # Reuse the canonical resolver rather than re-deriving the pool root: it
  # already handles the env-var prefix and REFUSES a split-brain between the
  # prefixed and legacy names. Re-implementing it here would drift.
  _cfg="${_self_dir}/host_ci_config.sh"
  [ -r "$_cfg" ] || die "cannot read the required $_cfg next to this script" 3
  _cfg_err="$(scratch_file)"
  # shellcheck source=/dev/null
  . "$_cfg" 2>"$_cfg_err" \
    || die "could not source $_cfg: $(tr '\n' ' ' <"$_cfg_err")" 3
  rm -f "$_cfg_err"
  resolve_runner_pool_root \
    || die "could not resolve the runner pool root; set <PREFIX>_RUNNERS_ROOT or pass --runners-root" 3
fi

[ -d "$RUNNERS_ROOT" ] || die "runner pool root does not exist: $RUNNERS_ROOT" 3
# CANONICALISE ONCE, at intake. Every candidate below is attributed to a runner
# by walking parents until the parent IS this root, compared as a string --
# so a root given with a TRAILING SLASH (or through a symlink) would match
# nothing, every candidate would climb to ``/`` and be skipped, and the sweep
# would exit 0 having repacked nothing at all. ``find`` is then run on the
# canonical root, so the candidate paths and the root are the same shape.
_root_err="$(scratch_file)"
RUNNERS_ROOT="$(cd "$RUNNERS_ROOT" 2>"$_root_err" && pwd -P)" \
  || die "could not canonicalise the runner pool root $RUNNERS_ROOT: $(tr '\n' ' ' <"$_root_err")" 3
rm -f "$_root_err"

considered=0
repacked=0
skipped_busy=0
skipped_probe_failed=0
skipped_unreadable=0
skipped_small=0
over_ceiling=0
leftovers_removed=0
leftovers_kept=0
unattributed=0
unmeasured=0
failed=0
scan_errors=0

# Quote every ERE metacharacter so a pool path containing one cannot turn into
# a pattern that matches nothing (or that pgrep rejects outright).
escape_ere() {
  printf '%s' "$1" | sed 's/[]\.^$*+?(){}|[]/\\&/g'
}

# 0 = a live ``Runner.Worker`` under this runner, 1 = none, 2 = UNDETERMINED.
#
# Two deliberate choices, both erring toward "assume busy":
#
#   * Match the runner DIRECTORY, not ``/bin/Runner.Worker``. The bin directory
#     is VERSIONED (``bin.2.336.0``), so a ``/bin/`` pattern would never fire
#     and this guard would silently pass under every running job.
#   * NO ``^`` anchor. The real worker is a binary whose argv[0] is its path,
#     but anything launched through a wrapper (a shell, a supervisor) puts the
#     interpreter first and an anchored pattern would miss it. An unanchored
#     match can only over-report busy, which costs a deferred repack; the
#     anchored version can under-report, which repacks under a live job.
#
# pgrep exits 0 on a match and 1 on no match, but 2 and 3 mean a syntax or
# fatal error -- a process table it could not read is NOT an idle runner, so
# anything other than 0 or 1 is reported as UNDETERMINED rather than folded
# into "no match".
runner_busy_state() {
  local pattern err rc=0
  pattern="$(escape_ere "$1")/.*Runner\.Worker"
  err="$(pgrep -f "$pattern" 2>&1 >/dev/null)" || rc=$?
  case "$rc" in
    0) return 0 ;;
    1) return 1 ;;
    *)
      warn probe-undetermined "$1" "pgrep -f liveness probe failed (rc=$rc): $(printf '%s' "$err" | tr '\n' ' ')"
      return 2
      ;;
  esac
}

# Prints the pack count, or returns 1 when git could not answer. A repository
# whose size cannot be READ is not a small one: answering 0 there would file it
# under below-threshold and hide it from the summary forever.
pack_count() {
  local out rc=0
  out="$(git -C "$1" count-objects -v 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    warn packs-unreadable "$1" "git count-objects -v failed (rc=$rc): $(printf '%s' "$out" | tr '\n' ' ')"
    return 1
  fi
  printf '%s' "$out" | awk '/^packs:/ {print $2; found=1} END {if (!found) print "UNKNOWN"}'
}

# The runner directory owning a checkout: the ancestor whose parent IS the pool
# root. Returns 1 when the walk leaves the root, so a candidate that cannot be
# attributed to a runner is reported rather than silently dropped.
runner_dir_for() {
  local runner="$1"
  while [ "$(dirname "$runner")" != "$RUNNERS_ROOT" ]; do
    runner="$(dirname "$runner")"
    case "$runner" in
      /|.) return 1 ;;
    esac
  done
  printf '%s' "$runner"
}

packs_qualify() { # 0 = enough packs to repack, 1 = a skip was recorded
  local checkout="$1" packs="$2"
  case "$packs" in
    ''|*[!0-9]*)
      skipped_unreadable=$((skipped_unreadable + 1))
      # ``warn``, not ``log``: under --quiet --json a bare log line puts the
      # checkout and the cause on NO surface an operator or a cron job can
      # read, even though the skip already makes the sweep incomplete.
      warn packs-undetermined "$checkout" "the pack count could not be read as a number (observed: $packs), so this checkout is not assumed healthy"
      return 1
      ;;
  esac
  if [ "$packs" -lt "$MIN_PACKS" ]; then
    skipped_small=$((skipped_small + 1))
    return 1
  fi
}

# 0 = repack now, 1 = a skip was recorded. Above the ceiling the probe is not even
# asked: it is a courtesy (see the header), and a repack is what the host needs.
runner_may_be_interrupted() {
  local checkout="$1" runner="$2" packs="$3" kb="$4" busy=0
  if [ "$packs" -ge "$CEILING_PACKS" ] || { [ -n "$kb" ] && [ "$kb" -ge "$CEILING_KB" ]; }; then
    over_ceiling=$((over_ceiling + 1))
    log "ABOVE THE CEILING, repacked even if its runner is busy: $checkout ($packs packs, $(size_label "$kb"))"
    return 0
  fi
  runner_busy_state "$runner" || busy=$?
  if [ "$busy" -eq 0 ]; then
    skipped_busy=$((skipped_busy + 1))
    log "SKIP  busy runner   $checkout ($packs packs)"
    return 1
  fi
  if [ "$busy" -eq 2 ]; then
    skipped_probe_failed=$((skipped_probe_failed + 1))
    log "SKIP  liveness UNDETERMINED, treated as busy: $checkout ($packs packs)"
    return 1
  fi
  return 0
}

repack() {
  local checkout="$1" gitdir="$2" packs="$3" before="$4" after err rc=0 errfile
  errfile="$(scratch_file)"
  # ``gc`` repacks; it never drops reachable history. ``--no-prune`` states the
  # cutoff on the command line so ``gc.pruneExpire`` in the checkout cannot
  # re-enable immediate pruning: see the CONCURRENCY note in the header.
  git -C "$checkout" gc --quiet --no-prune 2>"$errfile" || rc=$?
  err="$(tr '\n' ' ' <"$errfile")"
  rm -f "$errfile"
  if [ "$rc" -ne 0 ]; then
    failed=$((failed + 1))
    warn gc-failed "$checkout" "git gc refused it (rc=$rc): $err"
    return 0
  fi
  repacked=$((repacked + 1))
  # A post-GC size that cannot be measured is NOT the pre-GC size: substituting
  # it would report 0 MB reclaimed on a repack that may have freed gigabytes,
  # with nothing on any surface saying the number is made up.
  after="$(measure_kb "$gitdir")" || after=""
  # ``before`` was already counted as unmeasured by the caller, so only a failed
  # POST-gc measurement adds to the counter here.
  [ -n "$after" ] || unmeasured=$((unmeasured + 1))
  if [ -n "$before" ] && [ -n "$after" ]; then
    freed_kb=$((freed_kb + before - after))
    log "REPACKED $checkout ($packs packs, $((before / 1024)) -> $((after / 1024)) MB)"
  else
    log "REPACKED $checkout ($packs packs, reclaimed space UNKNOWN: $(size_label "$before") -> $(size_label "$after"))"
  fi
  return 0
}

consider() {
  local gitdir="$1" checkout runner packs before
  checkout="$(dirname "$gitdir")"
  runner="$(runner_dir_for "$checkout")" || {
    unattributed=$((unattributed + 1))
    warn unattributed "$checkout" "no ancestor directory has $RUNNERS_ROOT as its parent, so this candidate cannot be attributed to a runner"
    return 0
  }

  considered=$((considered + 1))
  drop_stale_leftovers "$gitdir" "$runner"
  packs="$(pack_count "$checkout")" || packs="UNKNOWN"
  packs_qualify "$checkout" "$packs" || return 0

  before="$(measure_kb "$gitdir")" || before=""
  [ -n "$before" ] || unmeasured=$((unmeasured + 1))
  runner_may_be_interrupted "$checkout" "$runner" "$packs" "$before" || return 0
  if [ "$APPLY" -eq 0 ]; then
    log "WOULD REPACK $checkout ($packs packs, $(size_label "$before"))"
    repacked=$((repacked + 1))
    return 0
  fi
  repack "$checkout" "$gitdir" "$packs" "$before"
}

# The candidate list is materialised BEFORE the sweep and BOTH its exit status
# and its stderr are kept: an unreadable subtree must not become a partial scan
# presented as a complete success.
#
# There is NO DEPTH CAP, deliberately. A ``-maxdepth 6`` walk omitted any
# checkout nested deeper -- an ``actions/checkout`` step with ``path:
# sources/project`` puts ``.git`` one level past it -- and find still exited 0,
# so the sweep reported a COMPLETE pass over a pool it had only partly seen. A
# cap that silently truncates has to be either detected and disclosed or
# removed, and here it can simply be removed: nothing depends on the depth, and
# find does not follow symlinks unless asked to, so no cap is holding the walk
# inside the pool either.
#
# ``-prune`` on the match is what pays for that. It stops the walk AT each
# ``.git`` instead of descending through its object database, which is where the
# bulk of the entries in a bloated checkout live -- so the uncapped walk visits
# FEWER directories than the capped one did, while covering all of them.
#
# The candidate list is NUL-delimited on BOTH sides. A newline is a legal
# character in a path, and -print made one candidate arrive as two fragments
# that name nothing: the real checkout was never considered while the run
# counted two unattributable candidates instead. NUL is the one byte a path
# cannot contain, so it is the only separator that cannot be produced by the
# data. ``IFS=`` keeps read from trimming whitespace at either end of a path,
# which is legal there too.
CANDIDATES="$(scratch_file)"
FIND_ERR="$(scratch_file)"
trap 'rm -f "$CANDIDATES" "$FIND_ERR" "$GC_PROBLEMS_FILE"' EXIT
find_rc=0
find "$RUNNERS_ROOT" -type d -name .git -prune -print0 >"$CANDIDATES" 2>"$FIND_ERR" || find_rc=$?
if [ "$find_rc" -ne 0 ]; then
  scan_errors=1
  warn scan-incomplete "$RUNNERS_ROOT" "find could not traverse all of it (rc=$find_rc): $(tr '\n' ' ' <"$FIND_ERR")"
fi

while IFS= read -r -d '' gitdir; do
  [ -n "$gitdir" ] || continue
  consider "$gitdir"
done <"$CANDIDATES"

incomplete=$((failed + skipped_probe_failed + skipped_unreadable + unattributed + unmeasured + scan_errors))

if [ "$JSON" -eq 1 ]; then
  # ``runners_root`` is the only free-text field in this object -- it comes from
  # --runners-root or the env-var resolver -- so it goes through json_escape like
  # every ``problems`` field does. A pool path containing a quote or a backslash
  # is a legal path and would otherwise emit JSON no consumer can parse. Every
  # other field here is an integer or a literal boolean.
  printf '{"runners_root":"%s","applied":%s,"considered":%d,"repacked":%d,' \
    "$(json_escape "$RUNNERS_ROOT")" "$([ "$APPLY" -eq 1 ] && printf true || printf false)" \
    "$considered" "$repacked"
  printf '"freed_mb":%d,"skipped_busy":%d,"skipped_probe_failed":%d,' \
    "$((freed_kb / 1024))" "$skipped_busy" "$skipped_probe_failed"
  printf '"skipped_below_threshold":%d,"skipped_unreadable":%d,' \
    "$skipped_small" "$skipped_unreadable"
  printf '"over_ceiling":%d,"leftovers_removed":%d,"leftovers_kept":%d,' "$over_ceiling" "$leftovers_removed" "$leftovers_kept"
  printf '"unattributed":%d,"unmeasured":%d,' "$unattributed" "$unmeasured"
  printf '"failed":%d,"scan_errors":%d,"incomplete":%d,"problems":[%s]}\n' \
    "$failed" "$scan_errors" "$incomplete" "$(problems_json)"
else
  log ""
  log "$([ "$APPLY" -eq 1 ] && printf 'repacked' || printf 'would repack') $repacked of $considered checkout(s), $((freed_kb / 1024)) MB"
  log "skipped: busy=$skipped_busy probe-undetermined=$skipped_probe_failed unreadable=$skipped_unreadable below-threshold=$skipped_small"
  log "above the ceiling: $over_ceiling; stale leftovers: $leftovers_removed, kept: $leftovers_kept"
  log "problems: gc-failed=$failed unattributed=$unattributed unmeasured=$unmeasured scan-errors=$scan_errors"
  [ "$APPLY" -eq 1 ] || log "DRY RUN — re-run with --apply to repack."
fi

if [ "$incomplete" -gt 0 ]; then
  printf 'INCOMPLETE: %d checkout(s) could not be seen, measured or repacked; this sweep did NOT do everything (exit 1)\n' \
    "$incomplete" >&2
  exit 1
fi
exit 0
