#!/usr/bin/env bash
# Shared diagnostics and measurement for the disk-hygiene sweeps.
#
# Sourced by ``gc-merged-pr-worktrees.sh`` and ``gc-bloated-ci-checkouts.sh``.
# Both need the same three properties and both got them wrong in the same way
# before this file existed, which is why they live here once rather than twice:
#
#   * ``--quiet`` suppresses ROUTINE progress ONLY. An error is never routine,
#     so ``warn`` writes to stderr regardless of the flag -- otherwise a failed
#     query is invisible on every surface an operator or a cron job can read.
#   * a machine-readable surface needs the CAUSE, not only a counter. Every
#     ``warn`` is also recorded and emitted by ``problems_json`` as a per-item
#     entry naming the affected object and the observed error.
#   * a measurement that FAILED is not a measurement of zero. ``measure_kb``
#     prints nothing and returns non-zero rather than handing back a number the
#     caller would go on to report as fact.
#
# The recorder is a FILE, not an array: the sweeps call helpers from inside
# command substitutions, so a shell-variable accumulator would silently lose
# every problem recorded in a subshell.
#
# Contract for the caller: set ``GC_SWEEP_NAME`` before sourcing (it prefixes
# fatal errors and names the scratch files), define ``QUIET`` and ``freed_kb``,
# and include ``$GC_PROBLEMS_FILE`` in its own EXIT trap.

: "${GC_SWEEP_NAME:?gc_sweep_lib.sh requires GC_SWEEP_NAME}"

log() { [ "${QUIET:-0}" -eq 1 ] || printf '%s\n' "$*" >&2; }

die() {
  printf '%s: %s\n' "$GC_SWEEP_NAME" "$1" >&2
  exit "${2:-2}"
}

# A count option, checked at intake. All-digit is NOT the same as comparable:
# ``[ N -lt M ]`` on a value outside this shell integer range does not answer
# false -- it ERRORS with rc=2, and an ``if`` reading that as false fell straight
# through into the repack path, so an unusable threshold silently REPACKED every
# candidate and exited 0. The value is therefore handed to the very operator that
# will test it, instead of being inferred from a digit count that would have to
# track the shell integer width, and refused before a single repack.
require_count() {
  local flag="$1" value="$2" err
  case "$value" in
    ''|*[!0-9]*) die "$flag must be a non-negative integer (got '$value')" ;;
  esac
  err="$(scratch_file)"
  if ! [ "$value" -ge 0 ] 2>"$err"; then
    die "$flag=$value is outside the integer range this shell can compare, so every threshold test against it would fail rather than answer, and each checkout would be repacked as if it qualified: $(tr '\n' ' ' <"$err")"
  fi
  rm -f "$err"
}

# Removes what an interrupted git left inside ``$1`` (a ``.git``) older than
# ``STALE_MINUTES``; a younger one may belong to a fetch in flight, so it stays.
#
#   * ``tmp_pack_*`` only directly in ``objects/pack``, since a branch and its
#     reflog may legitimately be named that. It goes if ``lsof`` finds nobody with
#     it open: a fetch that stalled still holds it, and one that died cannot.
#   * ``*.lock`` anywhere, since git refuses a ref name ending in ``.lock``. Its age
#     alone proves nothing, because a lock's holder need not touch it, and such a
#     lock can refuse every later fetch and gc. So it also needs its runner (``$2``)
#     to have no live worker (operator decision on hstack#3764, 2026-10-30). A job
#     starting after this check cannot be the holder: its own lock would be young.
#     An orphan that outlived its job and closed the file is the known gap.
#
# What stays is reported. The caller defines APPLY, STALE_MINUTES, runner_busy_state
# and the counters leftovers_removed, leftovers_kept, failed, scan_errors and
# skipped_probe_failed.
drop_stale_leftovers() {
  local gitdir="$1" runner="$2" locks packs err rc=0 path
  locks="$(scratch_file)"
  packs="$(scratch_file)"
  err="$(scratch_file)"
  find "$gitdir" -type f -name '*.lock' -mmin "+$STALE_MINUTES" -print0 >"$locks" 2>"$err" || rc=$?
  if [ -d "$gitdir/objects/pack" ]; then
    find "$gitdir/objects/pack" -maxdepth 1 -type f -name 'tmp_pack_*' -mmin "+$STALE_MINUTES" -print0 >"$packs" 2>>"$err" || rc=$?
  fi
  if [ "$rc" -ne 0 ]; then
    scan_errors=$((scan_errors + 1))
    warn leftovers-scan-incomplete "$gitdir" "find could not traverse all of it (rc=$rc): $(tr '\n' ' ' <"$err")"
  fi
  rm -f "$err"
  while IFS= read -r -d '' path; do remove_unless_open "$path"; done <"$packs"
  [ ! -s "$locks" ] || drop_stale_locks "$locks" "$runner"
  rm -f "$locks" "$packs"
}

drop_stale_locks() {
  local locks="$1" runner="$2" path busy=0
  runner_busy_state "$runner" || busy=$?
  [ "$busy" -ne 2 ] || skipped_probe_failed=$((skipped_probe_failed + 1))
  while IFS= read -r -d '' path; do
    case "$busy" in
      0) keep_leftover "$path" "its runner has a live worker" ;;
      1) remove_unless_open "$path" ;;
      *) keep_leftover "$path" "its runner's state could not be read" ;;
    esac
  done <"$locks"
}

remove_unless_open() {
  local path="$1" open=0
  open_state "$path" || open=$?
  case "$open" in
    0) keep_leftover "$path" "a process has it open" ;;
    1) remove_leftover "$path" ;;
    *) scan_errors=$((scan_errors + 1)); keep_leftover "$path" "whether a process has it open could not be read" ;;
  esac
}

keep_leftover() {
  leftovers_kept=$((leftovers_kept + 1))
  warn aged-leftover-kept "$1" "older than $STALE_MINUTES minutes and left in place: $2; remove it by hand if nothing holds it"
}

# 0 = a process has ``$1`` open, 1 = none, 2 = UNDETERMINED (said). lsof also exits
# 1 on an error, so only its stderr tells that from "nobody"; -w drops its warnings.
open_state() {
  local out err rc=0
  err="$(scratch_file)"
  out="$(lsof -t -w -- "$1" 2>"$err")" || rc=$?
  if [ -s "$err" ] || [ "$rc" -gt 1 ]; then
    warn open-probe-failed "$1" "lsof failed (rc=$rc): $(tr '\n' ' ' <"$err")"
    rm -f "$err"
    return 2
  fi
  rm -f "$err"
  [ -n "$out" ]
}

remove_leftover() {
  local err
  if [ "$APPLY" -eq 0 ]; then
    leftovers_removed=$((leftovers_removed + 1))
    log "WOULD REMOVE stale leftover $1"
    return 0
  fi
  err="$(scratch_file)"
  if rm -f -- "$1" 2>"$err"; then
    leftovers_removed=$((leftovers_removed + 1))
    log "REMOVED stale leftover $1"
  else
    failed=$((failed + 1))
    warn leftover-not-removed "$1" "rm failed: $(tr '\n' ' ' <"$err")"
  fi
  rm -f "$err"
}

# BSD ``mktemp`` ignores TMPDIR unless the caller supplies an explicit
# template, so every scratch file is rooted at the job temp dir BY NAME and
# a failure to create one is loud rather than an empty path.
scratch_file() {
  mktemp "${TMPDIR:-/tmp}/${GC_SWEEP_NAME}.XXXXXX" \
    || die "could not create a temporary file under ${TMPDIR:-/tmp}" 3
}

GC_PROBLEMS_FILE="$(scratch_file)"

# A remote URL with its USERINFO removed, for logging. It lives beside ``warn``
# because that is the rule it enforces: a diagnostic naming a remote must never
# carry a credential. ``origin`` legitimately holds one --
# ``https://user:TOKEN@host/owner/repo.git`` is what a token clone looks like --
# and these sweeps name the URL in stderr AND in the ``--json`` problems array,
# so an unredacted one writes the token into CI logs and operator scrollback.
# Host and path are KEPT so the diagnostic still says which remote was rejected.
#
# The authority is the segment before the first ``/``. An ``@`` AFTER it belongs
# to the path -- a repository may legitimately be named ``re@po`` -- and is left
# alone, so the host survives in the diagnostic.
#
# The exception is an authority that already looks like ``user:password``: that
# means a credential contained a raw ``/`` (RFC 3986 requires it to be
# percent-encoded, so the URL is malformed) and the split landed INSIDE the
# userinfo, leaving half a secret in front. A ``:`` followed by anything
# non-numeric is that shape; ``host:2222`` is a port and is not. Over-redacting a
# malformed URL costs context, under-redacting one leaks the secret.
# Print scheme $1 + rest $2 (which carries an ``@``) with any userinfo in the
# authority replaced by ``***``. Split out of redact_url_userinfo.
_redact_authority() {
  local scheme="$1" rest="$2" authority tail
  authority="${rest%%/*}"
  tail="${rest:${#authority}}"
  case "$authority" in
    *@*) printf '%s***@%s%s' "$scheme" "${authority##*@}" "$tail" ;;
    *:[!0-9]*|*:*[!0-9]*) printf '%s***@%s' "$scheme" "${rest##*@}" ;;
    *) printf '%s%s' "$scheme" "$rest" ;;
  esac
}

redact_url_userinfo() {
  # ``rest`` is assigned on its own line: under ``set -u`` a ``local`` statement
  # cannot read a name declared by that SAME statement, and the sweeps run with
  # ``set -euo pipefail``, so the one-line form aborted the collector outright.
  local url="$1" scheme="" rest
  rest="$url"
  case "$url" in
    *://*) scheme="${url%%://*}://"; rest="${url#*://}" ;;
  esac
  case "$rest" in
    *@*) ;;
    *) printf '%s%s' "$scheme" "$rest"; return 0 ;;
  esac
  _redact_authority "$scheme" "$rest"
}

# sed CANNOT escape a newline: its record separator is never in the pattern
# space, so a ``[[:cntrl:]]`` rule silently skips the one control character most
# likely to appear. A newline is legal in a path, in ``--slug`` and in a
# diagnostic subject, and it used to reach the --json surface raw -- splitting
# one problem object across two lines and emitting output no parser accepts.
#
# awk splits on exactly that separator, so the whole input is reassembled first
# and every character is then classified once: a backslash and a quote take
# their short escapes, anything below 0x20 (newline, tab, carriage return and
# the rest) takes \uXXXX form, and everything else passes through as its own
# bytes. The trailing X is a sentinel: awk cannot otherwise distinguish an input
# that ended with a newline from one that did not, and it is stripped before the
# classification runs.
json_escape() {
  printf '%sX' "$1" | LC_ALL=C awk '
    BEGIN { for (i = 1; i < 32; i++) ctrl = ctrl sprintf("%c", i) }
    { buf = buf sep $0; sep = "\n" }
    END {
      buf = substr(buf, 1, length(buf) - 1)
      n = length(buf)
      out = ""
      for (i = 1; i <= n; i++) {
        c = substr(buf, i, 1)
        p = index(ctrl, c)
        if (c == "\\") out = out "\\\\"
        else if (c == "\"") out = out "\\\""
        else if (p > 0) out = out "\\" sprintf("u%04x", p)
        else out = out c
      }
      printf "%s", out
    }
  '
}

# warn <kind> <subject> <detail>. Diagnostics are unconditional.
warn() {
  printf 'WARN  %s  %s: %s\n' "$1" "$2" "$3" >&2
  printf '{"kind":"%s","subject":"%s","detail":"%s"}\n' \
    "$(json_escape "$1")" "$(json_escape "$2")" "$(json_escape "$3")" \
    >>"$GC_PROBLEMS_FILE"
}

# claim_is_making <path> <git lock reason>: 0 when the folder of this registration is not on disk only because the claim
# that makes it still runs. ``worktree-claim-stage.sh`` registers a slot at its final place, locks it with its own process
# number and moves the folder there at the end, minutes later. The caller then keeps the tree by that lock. A killed claim
# leaves the same mark and no process: 1, so what it left behind is still reported. A process list that cannot be read is
# no proof of a dead claim: 0, with the failed look recorded as a problem. The claim is the script that bash runs, its
# first argument: ps joins the arguments with spaces, so a claim started by a path with a space in it is not recognised.
claim_is_making() {
  local path="$1" pid="${2#worktree-claim staging pid }" now rc=0
  local program='^([^ ]*/)?bash ([^- ][^ ]*/)?worktree-claim\.sh( |$)'
  [ "$pid" != "$2" ] || return 1
  pid="${pid%%:*}"
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
  now="$(ps -ww -o command= -p "$pid" 2>&1)" || rc=$?
  if [ "$rc" -gt 1 ] || { [ "$rc" -eq 1 ] && [ -n "$now" ]; }; then
    warn claim-unread "$path" "ps -p $pid, the claim that marked it, ended with $rc: ${now:-no output}; kept"
    return 0
  fi
  [[ "$now" =~ $program ]] || [ -d "$path" ]  # The claim may have moved the folder in and ended since the listing.
}

# Every recorded problem as the BODY of a JSON array, so the --json surface
# carries the cause per item instead of only how many there were.
problems_json() {
  awk 'NR > 1 {printf ","} {printf "%s", $0}' "$GC_PROBLEMS_FILE"
}

# How many problems were recorded. A sweep derives its INCOMPLETE verdict from
# this rather than adding up a hand-listed set of counters: a hand-listed set
# omits a recorder sooner or later, and the omitted one then emits a JSON problem
# alongside exit 0 -- a sweep that could not see everything reporting success.
problems_count() {
  awk 'END {print NR + 0}' "$GC_PROBLEMS_FILE"
}

# The tool that sizes a path: the bytes it OWNS (APFS private size on macOS, so a clone is not counted twice;
# `du -sk` elsewhere). It sits beside this library. HSTACK_SIZE_READER=du forces the plain `du`.
GC_SIZE_READER_DIR="${BASH_SOURCE[0]%/*}"
[ "$GC_SIZE_READER_DIR" != "${BASH_SOURCE[0]}" ] || GC_SIZE_READER_DIR=.
GC_SIZE_READER="$GC_SIZE_READER_DIR/worktree_private_size.py"

# Prints the size of a path in KiB, as the bytes it OWNS (hstack#4316), or returns 1 having WARNED. The
# empty answer is deliberate: a coerced 0 reads as "nothing to reclaim here" on
# every surface and hides the failed measurement completely.
measure_kb() {
  local out errfile rc=0
  errfile="$(scratch_file)"
  out="$(python3 "$GC_SIZE_READER" "$1" 2>"$errfile")" || rc=$?
  if [ "$rc" -ne 0 ]; then
    warn size-unmeasured "$1" "$GC_SIZE_READER failed (rc=$rc): $(tr '\n' ' ' <"$errfile")"
    rm -f "$errfile"
    return 1
  fi
  rm -f "$errfile"
  out="$(printf '%s' "$out" | awk 'NR == 1 {print $1}')"
  case "$out" in
    ''|*[!0-9]*)
      warn size-unmeasured "$1" "$GC_SIZE_READER produced no numeric size (observed: $out)"
      return 1
      ;;
  esac
  printf '%s' "$out"
}

# An UNKNOWN (empty) size is left OUT of the running total rather than
# contributing a fabricated zero, and reads as UNKNOWN in the log line.
add_freed() {
  [ -n "$1" ] && freed_kb=$((freed_kb + $1))
  return 0
}

size_label() {
  if [ -n "$1" ]; then
    printf '%s MB' "$(($1 / 1024))"
  else
    printf 'size UNKNOWN'
  fi
}
