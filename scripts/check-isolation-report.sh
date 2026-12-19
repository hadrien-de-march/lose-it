#!/usr/bin/env bash
# Isolation guard, locating half: WHERE each offending token appears.
#
# Sourced by `check-isolation.sh`, never executed. Split from it because that
# file reached the fleet 400-line cap when the per-file scan landed, and the
# rule there is to move code to the module it belongs in. This is the seam the
# guard already had: DECIDING that a token is foreign is one job, and walking
# the repository to say where it sits is another -- the second runs only when
# the first has already found something.
#
# The caller CHECKS this source and BLOCKS when it is missing, so splitting
# adds no silent-skip path: a guard that cannot locate its findings refuses,
# it does not report clean. It relies on the caller for `gg`, `emit`,
# `capture`, `CAPTURE_*`, `REV`, `SCAN_PATHS` and `MAX_REPORTED_SITES`, and
# that dependency is checked rather than assumed -- a missing helper would
# otherwise surface as "command not found" in the middle of a report.

for _isolation_report_dep in gg emit capture; do
  if ! declare -f "$_isolation_report_dep" >/dev/null 2>&1; then
    printf '\nISOLATION GUARD BLOCKED: check-isolation-report.sh was sourced without a `%s` helper, so it cannot report where a token appears. This is a broken install, not a clean repository.\n' "$_isolation_report_dep" >&2
    exit 2
  fi
done
unset _isolation_report_dep

# Name the file and line; a bare token forces the operator to search again.
#
# A path and a line NUMBER, never the matched record: this scan reads binary
# blobs as text on purpose, so forwarding the record leaked a segment of a
# tracked binary into stderr and CI logs (round-5). Both scans use the SAME
# boundary as the extractor -- a `[^A-Z0-9_]` class admits a lower-case
# neighbour and located a token the extractor no longer reports.
token_files() {  # <token> -> the paths carrying it, one per line
  gg -laE "(^|[^A-Za-z0-9_])${1}([^A-Za-z0-9_]|\$)" ${REV:+"$REV"} -- "${SCAN_PATHS[@]}"
}

# `-h` drops the path, so the only thing anchored at the start of a record is
# the line NUMBER: no colon inside a path can be taken for the separator, and
# the content is matched by `.*` but never printed. `LC_ALL=C` because the
# record may be arbitrary bytes and a locale-aware sed refuses those.
token_lines_in_file() {  # <token> <path> -> line numbers, one per line
  gg -hnaE "(^|[^A-Za-z0-9_])${1}([^A-Za-z0-9_]|\$)" ${REV:+"$REV"} -- "$2" \
    | LC_ALL=C sed -n 's/^\([0-9][0-9]*\):.*$/\1/p'
}

# How many files carry the token, or a refusal. The pipeline's status is READ:
# `pipefail` without `errexit` let a failing stage yield an empty string that
# `-gt` compared as zero, dropping the cap notice so a bounded report read as
# the complete one -- what that notice exists to prevent (round-1 MEDIUM).
report_token_file_count() {  # <content> -> count, or rc=1 when unknown
  local n rc=0
  n="$(printf '%s\n' "$1" | awk 'NF' | wc -l | tr -d ' ')" || rc=$?
  [ "$rc" -ne 0 ] && return 1
  [ -z "$n" ] && return 1
  printf '%s' "$n"
}

# One token's file/line locations. Split from `report_token_sites` at 36
# executable lines against the 30-line cap, along a seam it already had:
# choosing WHAT to report is one job, walking the files another (round-1).
report_token_file_lines() {  # <token> <files>
  local tok="$1" file path lines site_rc
  printf '%s\n' "$2" | while IFS= read -r file; do
    # Under `--rev`, git prefixes each name with the revision. That prefix is a
    # KNOWN string, so stripping it is exact -- unlike guessing where a path
    # ends inside `path:line:content`, which no parse gets right when a path
    # may itself contain a colon. The reported name keeps the revision.
    path="${file#${REV:+${REV}:}}"
    # The SECOND pass's status is read, not discarded: a failing per-file grep,
    # sed or paste otherwise rendered as a location with no line and no cause,
    # indistinguishable from a token sitting nowhere nameable (round-6).
    # `pipefail` is in force, so this is the first failing stage.
    site_rc=0
    # Same rule for line numbers: a trailing marker rather than a silent
    # stop, so a token on twenty lines is not reported as one on three.
    lines="$(token_lines_in_file "$tok" "$path" \
      | awk -v cap="$MAX_REPORTED_SITES" \
          'NR <= cap { print } END { if (NR > cap) print "+" NR - cap " more" }' \
      | paste -sd, -)" || site_rc=$?
    if [ "$site_rc" -ne 0 ]; then
      emit "      ${file} (line numbers unavailable: the per-file scan exited ${site_rc})"
    else
      emit "      ${file}${lines:+:${lines}}"
    fi
  done
}

report_token_sites() {  # <tokens>
  local tok total_files listed listed_rc
  for tok in $1; do
    emit "  ${tok}:"
    capture token_files "$tok"
    if [ "$CAPTURE_RC" -gt 1 ]; then
      emit "      NOTE — the location scan failed (git grep exited ${CAPTURE_RC}); the"
      emit "      finding stands, but without file and line: ${CAPTURE_ERR:-no output}"
      continue
    fi
    # A report capped with nothing said READS as the complete list: the reader
    # fixes three sites, re-runs, and is told about three more. A bounded
    # report is fine; one presented as exhaustive is not.
    if total_files="$(report_token_file_count "$CAPTURE_OUT")"; then
      if [ "$total_files" -gt "$MAX_REPORTED_SITES" ]; then
        emit "      (${total_files} files carry this token; the first ${MAX_REPORTED_SITES} are listed)"
      fi
    else
      emit "      NOTE - the file count could not be taken, so the list below may"
      emit "      be bounded without saying so."
    fi
    # The status is READ: under `pipefail` a failing awk left the loop running
    # zero times, printing a finding with no locations and no cause --
    # indistinguishable from a token that sits nowhere this scan could name.
    listed_rc=0
    listed="$(printf '%s\n' "$CAPTURE_OUT" | awk -v cap="$MAX_REPORTED_SITES" 'NF && NR <= cap')" || listed_rc=$?
    if [ "$listed_rc" -ne 0 ]; then
      emit "      NOTE - the location list could not be built (exit ${listed_rc}); the"
      emit "      finding stands, but without file and line."
      continue
    fi
    report_token_file_lines "$tok" "$listed"
  done
}
