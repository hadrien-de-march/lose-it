#!/usr/bin/env bash
# Identity and PR-state verdicts for ``gc-merged-pr-worktrees.sh``.
#
# Separated from the sweep driver because this is the layer that decides whether
# a removal is AUTHORISED. It answers three questions the driver must never guess
# at: which repository ``origin`` actually names (host parsed and compared
# exactly, never a substring); what the PR state for this branch is and which
# COMMIT that PR was about; and whether the commit checked out here is already
# contained in the base branch.
#
# Every function answers UNDETERMINED as a distinct state rather than folding an
# operational failure into a negative answer: the driver keeps the worktree on
# both, and only the counters and exit status can tell them apart.
#
# Contract for the caller: ``gc_sweep_lib.sh`` is already sourced (``warn``,
# ``scratch_file``, ``redact_url_userinfo``); ``REPO_ROOT``, ``SLUG``,
# ``DEFAULT_REF`` and ``REAP_COMMITS`` are set before the verdict functions run;
# and the decisions below record their keeps through the caller ``note_kept``.

# Emit "<path>\0<branch-or-DETACHED>\0<lock>\0" for every worktree git lists,
# excluding a BARE repository entry (it has no working tree to reclaim). The
# three functions below are that listing: capture, parse, and the driver that
# returns non-zero unless the emitted records are the WHOLE truth.
#
# The WHOLE porcelain record is parsed, not just the line naming the branch. Git
# reports an operator LOCK there, and reading only the branch line discarded it
# -- so a clean, merged, LOCKED worktree was handed to the reclaimer and deleted,
# defeating the one mechanism git gives an operator to say "not this one". The
# lock field is empty when git reports none, and carries the lock reason when git
# supplies one.
#
# NUL-delimited end to end. ``--porcelain`` alone emits a newline
# inside a worktree path RAW and unquoted -- verified with ``od -c`` against git
# 2.50.1 -- so the line-based parse split one worktree into two records and
# neither named a real path. The checkout was then never considered and the
# sweep reported itself incomplete naming two fragments instead of a path.
# Changing only the OUTPUT delimiter would have fixed nothing: the break is in
# the INPUT parse, upstream of anything the reader does.
#
# ``-z`` NUL-terminates each attribute line and separates records with an extra
# NUL, so both the path and the lock reason can carry any byte except NUL --
# which is the one byte a path cannot contain. The output is NUL-delimited for
# the same reason, and the tab-squashing ``gsub`` is gone with it: it existed
# only because tab used to be the field separator, and it silently mangled any
# lock reason an operator wrote with a tab in it.
#
# ``-z`` requires git >= 2.36. That floor is PROBED rather than inferred from
# ``git --version``: the question is whether this git accepts the option, and a
# probe answers it directly where a version-string comparison only predicts it.
# An unsupported git fails LOUD here rather than silently listing nothing --
# a canonical script that consumers run on their own machines must never
# degrade quietly, so this floor is refused loudly rather than assumed.
#
# The probe and the read are the SAME invocation, writing to ``$1``. An earlier
# shape probed with ``>/dev/null 2>&1`` and then read from a SECOND invocation
# inside a process substitution, which was wrong twice over. It discarded git's
# stderr, so every failure -- an unreadable repository, a path that is not a
# repository at all -- was reported as "this git does not accept ``-z``",
# naming a cause that was not the cause. And a process substitution's exit
# status is not the loop's or the function's, so a failure of that SECOND
# invocation left ``list_worktrees`` returning SUCCESS with an EMPTY candidate
# list: in a reclaimer that reads as "nothing to sweep", which is a silent wrong
# answer in the one tool whose job is deciding what to delete.
#
# So: one invocation, its status checked, its stderr QUOTED VERBATIM in the
# refusal so the message names git's actual complaint rather than this script's
# guess about it.
_capture_worktree_list() {
  local out="$1" err status git_version
  err="$(scratch_file)"
  git -C "$REPO_ROOT" worktree list --porcelain -z >"$out" 2>"$err"
  status=$?
  if [ "$status" -eq 0 ]; then
    rm -f "$err"
    return 0
  fi
  git_version="$(git --version 2>&1)" || git_version="\`git --version\` also failed: ${git_version}"
  printf 'gc: %s cannot list worktrees safely: `git -C %s worktree list --porcelain -z` exited %s. git reported: %s. Observed %s; note that `-z` requires git >= 2.36, and without it a worktree path containing a newline is parsed as two bogus records. Fix the cause git names above (or upgrade git if it rejected `-z`), then re-run.\n' \
    "${BASH_SOURCE[0]##*/}" "$REPO_ROOT" "$status" "$(tr '\n' ' ' <"$err")" "$git_version" >&2
  rm -f "$err"
  return 1
}

# The two ways the record stream can be short. Both are named where they are
# observed, because both otherwise read as a complete candidate list.
#
# A record WRITE fails like any other write -- a full disk being the ordinary
# cause on a command an operator reaches for BECAUSE the disk is full. ``printf``
# reports it in its exit status, and an unchecked status hands the caller a SHORT
# list under a SUCCESSFUL return: the reader stops at the missing record and the
# sweep reports a complete pass with worktrees silently omitted.
_refuse_partial_record_write() {
  printf 'gc: %s could not WRITE the worktree candidate list (destination: this command stdout, redirected by the caller): the record for %s failed to write -- see the write error above; a full disk is the usual cause. The candidate list is INCOMPLETE, so no sweep is authorised on it. Free space and re-run.\n' \
    "${BASH_SOURCE[0]##*/}" "$1" >&2
}

# A stream that ends in the MIDDLE of an attribute -- git killed by a signal
# after a successful-looking flush, a full disk truncating the capture -- is the
# corruption an exit status cannot report. ``read -r -d ''`` assigns the
# unterminated fragment and THEN returns failure, so the loop ends and drops it:
# the sweep would see a candidate list missing every worktree after the cut, and
# act on it as if it were the whole truth.
_refuse_truncated_worktree_list() {
  printf 'gc: %s refuses a TRUNCATED worktree list from %s: the NUL-delimited stream ended mid-attribute (trailing fragment: %s). The candidate list is INCOMPLETE, and sweeping an incomplete list would treat unlisted worktrees as absent. Re-run; if it repeats, check for disk pressure or a killed git.\n' \
    "${BASH_SOURCE[0]##*/}" "$REPO_ROOT" "$(printf '%s' "$1" | tr '\n' ' ')" >&2
}

# Turns the NUL-delimited ``--porcelain -z`` stream on stdin into one
# "<path>\0<branch>\0<lock>\0" record per worktree on stdout. 1 = the record
# stream is NOT the whole truth (truncated input, or a failed write).
#
# Parsed in bash, NOT awk. ``RS = "\0"`` does not split on NUL in the awk
# this fleet has: an awk string literal ends at the NUL, so RS becomes the
# EMPTY string, which POSIX awk defines as PARAGRAPH mode. Measured on the
# CI/dev Macs (awk version 20200816, no gawk): the entire stream parses as one
# record and the sweep sees zero worktrees. Only gawk reads ``RS="\0"`` as a
# NUL separator, and requiring gawk would swap the git floor this fix removes
# for an equally hidden awk floor. ``read -r -d ''`` is in bash 3.2.
# Flush one accumulated record. A SIBLING, not a nested definition: bash locals
# are dynamically scoped, so this sees the caller's ``wt``/``br``/``lock``/
# ``bare``/``write_failed`` exactly as a nested function did — the nesting only
# cost the parser three ``unset -f`` lines and pushed it over the 30-line cap
# (review of hstack#1597).
_emit_worktree() {
  if [ -n "$wt" ] && [ "$bare" -eq 0 ] \
    && ! printf '%s\0%s\0%s\0' "$wt" "${br:-DETACHED}" "$lock"; then
    write_failed=$((write_failed + 1))
    [ "$write_failed" -eq 1 ] && _refuse_partial_record_write "$wt"
  fi
  wt=""; br=""; lock=""; bare=0
}

# git ALWAYS terminates the last record with the empty-NUL separator, so a
# stream that ends mid-record was truncated: refuse rather than emit a partial
# one and report success (review of hstack#1597).
_refuse_if_record_incomplete() {
  if [ -n "$attr" ]; then
    _refuse_truncated_worktree_list "$attr"
    return 1
  fi
  if [ -n "$wt" ]; then
    _refuse_truncated_worktree_list "worktree $wt"
    return 1
  fi
  return 0
}

_parse_worktree_records() {
  local attr="" wt="" br="" lock="" bare=0 write_failed=0
  while IFS= read -r -d '' attr; do
    case "$attr" in
      "") _emit_worktree ;;
      "worktree "*) _emit_worktree; wt="${attr#worktree }" ;;
      "branch "*) br="${attr#branch }"; br="${br#refs/heads/}" ;;
      bare) bare=1 ;;
      locked) lock="locked, no reason given" ;;
      "locked "*) lock="${attr#locked }" ;;
    esac
  done
  _refuse_if_record_incomplete || return 1
  [ "$write_failed" -eq 0 ]
}

list_worktrees() {
  local raw rc=0
  raw="$(scratch_file)"
  if ! _capture_worktree_list "$raw"; then
    rm -f "$raw"
    return 1
  fi
  # A plain redirect, NOT a pipe: a pipeline would run the parser in a SUBSHELL
  # and hide its exit status behind the reader's, which is the same class of
  # loss the process substitution above was removed for.
  _parse_worktree_records <"$raw" || rc=$?
  rm -f "$raw"
  return "$rc"
}

# There is deliberately NO second read of the lock state here. An earlier shape
# re-read it as the last act before a manual delete, because the candidate
# snapshot predates the PR queries and the ``du`` traversal. That re-read stopped
# being load-bearing when the removal became a plain ``git worktree remove``: git
# refuses a locked worktree even under ``--force``, so the operator veto is
# enforced BY the removal and the refusal is counted and named. A check that no
# longer authorises anything would only invite it to be trusted again.

# Splits a remote URL into "<host><TAB><path>" for scp, ssh and https forms.
# Userinfo and port are dropped and the host lowercased, so the caller can
# compare the host as a WHOLE STRING.
split_origin_host_path() {
  local url="$1" hostport
  case "$url" in
    *://*)
      url="${url#*://}"
      hostport="${url%%/*}"
      if [ "$hostport" = "$url" ]; then url=""; else url="${url#*/}"; fi
      ;;
    *:*)
      hostport="${url%%:*}"
      url="${url#*:}"
      ;;
    *) return 1 ;;
  esac
  hostport="${hostport##*@}"
  printf '%s\t%s\n' \
    "$(printf '%s' "${hostport%%:*}" | tr '[:upper:]' '[:lower:]')" "$url"
}

# ``owner/name`` from a GITHUB remote in any form (ssh, scp, https, with or
# without .git). The URL is PARSED and the host compared EXACTLY: a substring
# test accepts a lookalike such as ``notgithub.com`` or ``github.com.evil.test``
# and would hand ``gh`` an owner/name pair it resolves against a DIFFERENT
# repository, letting a foreign PR list authorise removals here. A non-github.com
# origin is REFUSED; --slug makes the mapping a decision, not an inference.
# Print the owner/name of github.com origin URL $1 ($2 = its redacted form, the
# only one ever logged); warn and return 1 otherwise. Split out of derive_slug.
_github_slug_from_url() {
  local url="$1" safe_url="$2" parsed host rest
  parsed="$(split_origin_host_path "$url")" || {
    warn origin-not-github "$safe_url" "origin is not a github.com remote (no host could be parsed); PR state cannot be resolved"
    return 1
  }
  host="${parsed%%$'\t'*}"
  rest="${parsed#*$'\t'}"
  if [ "$host" != "github.com" ]; then
    warn origin-not-github "$safe_url" "origin is not a github.com remote (observed host: $host); PR state cannot be resolved"
    return 1
  fi
  rest="${rest#/}"
  case "${rest%/}" in
    */*/*) warn origin-path "$safe_url" "origin path is not a plain owner/name (observed: $rest)"; return 1 ;;
    ?*/?*) printf '%s\n' "${rest%/}" ;;
    *) warn origin-path "$safe_url" "origin path is not a plain owner/name (observed: $rest)"; return 1 ;;
  esac
}

derive_slug() {
  local url safe_url rc=0 errfile
  errfile="$(scratch_file)"
  # An ABSENT origin, an unreadable config file and a parse error fail here with
  # different diagnostics; discarding them left one message for three causes.
  url="$(git -C "$REPO_ROOT" remote get-url origin 2>"$errfile")" || rc=$?
  if [ "$rc" -ne 0 ]; then
    warn origin-unreadable "$REPO_ROOT" \
      "git remote get-url origin failed (rc=$rc): $(tr '\n' ' ' <"$errfile")"
    rm -f "$errfile"
    return 1
  fi
  rm -f "$errfile"
  url="${url%.git}"
  # EVERY diagnostic below names the REDACTED form; the raw URL is only parsed,
  # never logged, so no site is left where a credential could reach a log.
  safe_url="$(redact_url_userinfo "$url")"
  _github_slug_from_url "$url" "$safe_url"
}

# The MAIN checkout of the repository, or 1 having WARNED.
# ``rev-parse --show-toplevel`` answers for the worktree it is RUN IN, so given a
# LINKED worktree as REPO_ROOT it names THAT worktree and the real main checkout
# stays in the candidate list -- removable by the dry run, handed to the reclaimer
# under --apply. ``git worktree list`` names the MAIN worktree first whichever
# worktree asks, so git itself answers the question. Bare-ness is likewise taken
# from git, not inferred from the SHAPE of a path: testing whether the common
# directory ends in ``/.git`` treats a checkout using a SEPARATE git directory as
# bare, leaving the primary empty -- and an empty primary matches no path, so
# ``--reap-merged-commits`` could authorise deleting the actual primary checkout.
#
# An empty answer therefore means "no main working tree" (bare) and nothing else.
# Any INABILITY to establish the main checkout is a REFUSAL (return 1) rather
# than an empty primary: deleting the primary is the worst outcome possible.
# The FIRST worktree record git reports (the primary checkout), or the literal
# ``BARE`` when the repository has no working tree. Parsed in bash from the
# ``-z`` stream for the same reason ``_parse_worktree_records`` is: this awk
# cannot use NUL as a record separator.
# Result of the last ``_first_worktree_or_bare``: the primary checkout path, or
# the literal ``BARE``.
#
# Returned through a GLOBAL, never through stdout. ``$( )`` strips every
# trailing newline from what it captures, so a primary checkout whose path ENDS
# in a newline came back one byte short -- and a path ending in a newline is the
# precise case this whole change exists to carry intact, so the round-1 fix
# destroyed its own subject on the way out (review of hstack#1597).
FIRST_WORKTREE=""

# Reads through ``_capture_worktree_list``, the SAME checked helper the
# candidate scan uses. Running the command inline here meant a git without
# ``-z`` failed at this call -- which happens FIRST -- and the operator was told
# "git named no main working tree" instead of the version/requirement/remedy
# that helper prints. One command must not have two error stories, least of all
# when the worse one is the one that fires (review of hstack#1597).
#
# The helper also keeps stderr OUT of the NUL data stream, which is why no
# errfile argument is needed any more: with ``2>&1`` a warning printed by a
# SUCCESSFUL git lands mid-record and is parsed as worktree bytes.
# Fill the CALLER's ``first`` (the first worktree path) and ``bare`` from the
# NUL-separated porcelain listing in file $1, stopping at the first record
# boundary. Split out of _first_worktree_or_bare.
_scan_first_worktree() {
  local attr
  while IFS= read -r -d '' attr; do
    case "$attr" in
      "") break ;;
      "worktree "*)
        if [ -n "$first" ]; then break; fi
        first="${attr#worktree }"
        ;;
      bare) bare=1 ;;
    esac
  done <"$1"
}

_first_worktree_or_bare() {
  local first="" bare=0 raw
  FIRST_WORKTREE=""
  raw="$(scratch_file)"
  # Captured to a FILE first, not read from a process substitution. This loop
  # BREAKS at the first record boundary, and breaking out of a ``while read``
  # fed by ``< <(git ...)`` leaves git blocked writing into a pipe nobody
  # drains -- the script then hangs until the caller's timeout, which is
  # exactly what four gc tests hit.
  if ! _capture_worktree_list "$raw"; then
    rm -f "$raw"
    return 1
  fi
  _scan_first_worktree "$raw"
  rm -f "$raw"
  if [ "$bare" -eq 1 ]; then
    FIRST_WORKTREE="BARE"
    return 0
  fi
  [ -n "$first" ] || return 1
  FIRST_WORKTREE="$first"
}

# The rest of this library lives in sibling parts (size cap, #1489), sourced here in their original order
# so every assignment and definition happens exactly as before. Every part is checked before any loads: a
# missing one stops the caller instead of leaving it half-defined. The directory is found without dirname
# (test harnesses source this file under a PATH holding only the tools they stub) and made absolute.
GC_WORKTREE_VERDICT_DIR="${BASH_SOURCE[0]%/*}"
[[ "$GC_WORKTREE_VERDICT_DIR" != "${BASH_SOURCE[0]}" ]] || GC_WORKTREE_VERDICT_DIR=.
[[ "$GC_WORKTREE_VERDICT_DIR" == /* ]] || GC_WORKTREE_VERDICT_DIR="$PWD/$GC_WORKTREE_VERDICT_DIR"
for _gc_worktree_verdict_part in pr commit; do
  if [[ ! -f "$GC_WORKTREE_VERDICT_DIR/gc_worktree_verdict-$_gc_worktree_verdict_part.sh" ]]; then
    printf 'gc_worktree_verdict: required part %s is missing; refusing to load partially\n' \
      "$GC_WORKTREE_VERDICT_DIR/gc_worktree_verdict-$_gc_worktree_verdict_part.sh" >&2
    exit 1
  fi
done
# shellcheck source=gc_worktree_verdict-pr.sh
source "$GC_WORKTREE_VERDICT_DIR/gc_worktree_verdict-pr.sh"
# shellcheck source=gc_worktree_verdict-commit.sh
source "$GC_WORKTREE_VERDICT_DIR/gc_worktree_verdict-commit.sh"
unset _gc_worktree_verdict_part
