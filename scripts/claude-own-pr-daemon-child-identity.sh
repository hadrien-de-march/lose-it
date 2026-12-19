# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 12 of 25 (child-identity). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Retire (delete) the child record $1 because $2 -- CHECKED. ``rm -f`` used to
# run unchecked in every retiring branch, so a record that could not be
# removed was still reported as retired and the stop as complete, leaving a
# persistent record behind a "success" (round-13 review MEDIUM on hstack#1633).
# rc=1 with the path and the error named when the record is still there.
# The UNACCOUNTED gate lives HERE, at the ONE place a record is removed, and
# not at each caller. It was written at one caller -- the absent-wrapper branch
# -- and the REUSED-pid branch beside it retired the record with no such check,
# so a sweep that met a recycled number deleted an unresolved session's record
# and mark and ended its artifact-based lease hold over descendants that may
# still be running (agent-review HIGH on hstack#1633 round 39). A pid being
# reused says something about the NUMBER; it says nothing about the process
# that used to hold it.
#
# Three findings in a row have been one caller of this doing the check and
# another not, so the check moves to the thing being protected. A caller may
# still refuse earlier and say something more specific -- the absent-wrapper
# branch does -- but no caller can now retire a marked record by forgetting to
# ask.
_own_pr_retire_child_record() {
  local pid_file="$1" why="$2" err="" mark_rc=0
  _own_pr_record_is_unaccounted "$pid_file" || mark_rc=$?
  if (( mark_rc == 0 )); then
    log_err "child-claude: NOT retiring record ${pid_file} (${why}): it is marked UNACCOUNTED, which says its wrapper could not tell whether claude's process group was gone; the record, its mark and the lease hold that rests on them are KEPT and this stop is INCOMPLETE"
    return 1
  fi
  if (( mark_rc == 2 )); then
    log_err "child-claude: NOT retiring record ${pid_file} (${why}): whether it is marked UNACCOUNTED could not be established, and an unreadable answer is not proof that the checkout is free; the record is KEPT and this stop is INCOMPLETE"
    return 1
  fi
  err="$(rm -f "$pid_file" 2>&1)" || {
    log_err "child-claude: could not retire record ${pid_file} (${why}): ${err:-no diagnostic}; the record is KEPT and this stop is INCOMPLETE"
    return 1
  }
  if [[ -e "$pid_file" || -L "$pid_file" ]]; then
    log_err "child-claude: record ${pid_file} still exists after rm (${why}); the record is KEPT and this stop is INCOMPLETE"
    return 1
  fi
  _own_pr_drop_unaccounted_mark "$pid_file"
  return 0
}

# Whether a PID names a live process.
#
# NOT ``kill -0``: it fails for BOTH ESRCH (the process is gone) and EPERM (it
# exists but is not ours to signal), and reading the EPERM failure as "gone" is
# the unsignalable-process false success this file exists to avoid. ``ps``
# answers existence regardless of signalling permission.
# One ``ps`` probe of a live process, normalised into a token. $2 is the ``ps``
# output format, $3 names what was asked for in the failure log.
#
# ONE implementation behind both tokens below, because the NORMALISATION is
# load-bearing across them: a token is only ever compared against another token
# produced here, so the whitespace squashing and the pinned locale/time zone
# have to be one fact rather than two copies that can drift apart.
# rc=0 with a token, rc=1 the process is confirmed ABSENT, rc=2 the probe could
# not answer. Three states for the same reason ``_own_pr_pid_is_alive`` has
# them: discarding ps's status and diagnostic made "ps could not run" read as
# "the process is gone", and the caller then reported a clean stop for a live
# orphan (review of hstack#1633).
_own_pr_pid_ps_token() {
  local pid="$1" fmt="$2" what="$3" out rc=0
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  # ``LC_ALL=C TZ=UTC`` FORCED on both the write and the read. ``lstart`` is
  # rendered in the caller's locale and time zone, so a record written by
  # launchd (C/UTC) and read from an operator terminal (fr_FR/CEST) described
  # the same live process with different bytes -- the reader then called the
  # PID REUSED, deleted the record, and reported a clean stop with claude still
  # running (review of hstack#1633). This host does switch locale in practice:
  # its ps and bash emit French. Pinning both sides here makes the token depend
  # on the process, not on who is looking at it.
  #
  # ``-ww`` asks for UNLIMITED output width EXPLICITLY. Every caller reads this
  # through ``$( )``, so ps's stdout is a pipe and BSD ps already prints the
  # full command column: measured on this host, a 6000-character command line
  # comes back at 6000 characters, and ``COLUMNS`` changes nothing. But that is
  # an INCIDENTAL property of how the caller happens to capture the output, and
  # the identity match below is only sound on a COMPLETE readout -- a truncated
  # one used to read as "this PID is not ours", which deletes the record and
  # reports a clean stop while claude keeps spending. A guarantee that severe
  # should be stated in the command, not inherited from the caller's plumbing
  # (round-9 review HIGH on hstack#1633).
  out="$(LC_ALL=C TZ=UTC ps -ww -p "$pid" -o "$fmt" 2>&1)" || rc=$?
  if (( rc == 0 )); then
    # ps returned 0, so the process EXISTS. Nothing decided after this point
    # may report it absent -- not a failed normalization, not an empty result.
    #
    # The pipeline had no status check, and callers capture this function
    # through an OR-list, which suppresses errexit INSIDE it. A missing or
    # failing tr/sed therefore yielded an empty token that the old
    # ``[[ -n "$out" ]] || return 1`` reported as "this PID is not there",
    # retiring a LIVE wrapper record and reporting a clean stop while claude
    # kept spending (agent-review HIGH on hstack#1633 round 37).
    #
    # ``set -o pipefail`` is global here, so the assignment status IS the
    # pipeline status and a failing tr is visible even with errexit suppressed.
    local norm_rc=0 normalized=""
    normalized="$(printf '%s' "$out" | tr -s '[:space:]' ' ' | sed 's/^ //; s/ $//')" || norm_rc=$?
    if (( norm_rc != 0 )) || [[ -z "$normalized" ]]; then
      log_err "child-claude: ps READ the ${what} of PID ${pid} but the readout could not be normalized (rc=${norm_rc}, ${#out} raw chars); this pid is NOT reported absent"
      return 2
    fi
    printf '%s' "$normalized"
    return 0
  fi
  if (( rc == 1 )) && [[ -z "${out//[[:space:]]/}" ]]; then
    return 1
  fi
  log_err "child-claude: ps could not read the ${what} of PID ${pid} (rc=${rc}): ${out}"
  return 2
}

# The start time of a live process, or empty.
#
# ``lstart`` rather than ``etime``: elapsed time moves, a start instant does
# not, so a token recorded now still compares equal minutes later.
#
# ONE use, WRITE-side: the start-instant field of a child record. It used to
# ALSO key the record's filename (``<pr>.<pid>.<start second>``), which is how
# a supervisor pid recycled inside one second minted another drive's path --
# a filename key now comes from ``_own_pr_new_child_record_path`` instead.
_own_pr_pid_start_token() {
  _own_pr_pid_ps_token "$1" 'lstart=' 'start time'
}

# --- the UNACCOUNTED mark: what a wrapper's exit status could not say -------
#
# ``_own_pr_child_claude_pid`` reads an absent recorded pid as "the session is
# over", and that inference is sound ONLY because the wrapper ends its child's
# process group and reaps it before exiting. It does NOT hold when the wrapper
# exited $OWN_PR_CHILD_UNACCOUNTED: a readiness timeout or a failed group join
# can leave descendants behind (agent-review HIGH on hstack#1633 round 31). The
# supervisor is the only process that ever sees that status, so it writes it
# down here and the reader asks.
#
# Residual, stated: a wrapper SIGKILLed by something outside this daemon leaves
# no status for anyone to record. Nothing here signals a wrapper with SIGKILL --
# that is an invariant the sweep test pins -- so the remaining case is an
# operator doing it by hand, and the record it leaves is indistinguishable from
# a clean exit. That is the one gap this mark cannot close.

# Where the UNACCOUNTED mark for record $1 lives. rc=1 with the cause named when
# the path cannot be resolved -- the caller then treats the question as
# unanswerable rather than answered "no".
_own_pr_unaccounted_mark_path() {
  local key="$1" dir="${CHILD_CLAUDE_UNACCOUNTED_DIR:-}" err=""
  if [[ -z "$key" || -z "$dir" ]]; then
    log_err "child-claude: CHILD_CLAUDE_UNACCOUNTED_DIR is unset (or no record was named), so a wrapper that could not account for its process group cannot be recorded as such"
    return 1
  fi
  if ! err="$(mkdir -p "$dir" 2>&1)"; then
    log_err "child-claude: could not create ${dir} for the unaccounted marks (${err:-no diagnostic})"
    return 1
  fi
  printf '%s/%s' "$dir" "${key##*/}"
}

# Record that the wrapper behind record $1 exited without being able to account
# for claude's process group ($2 says why). rc=1 with the cause named.
_own_pr_mark_record_unaccounted() {
  local pid_file="$1" why="$2" mark="" err=""
  mark="$(_own_pr_unaccounted_mark_path "$pid_file")" || return 1
  # ``2>&1`` BEFORE ``> "$mark"``, and the order is the whole point: written the
  # other way round, stdout goes to the file FIRST and stderr then follows it
  # there, so the diagnostic is appended to the MARK instead of reaching ``err``
  # -- the log line below always said "no diagnostic" and the mark carried the
  # error text (shellcheck SC2328, which this PR introduced).
  if ! err="$(printf '%s\n' "$why" 2>&1 > "$mark")"; then
    log_err "child-claude: could not mark record ${pid_file} as UNACCOUNTED at ${mark} (${err:-no diagnostic}); a later stop may read its wrapper's exit as proof that claude's process group is gone"
    return 1
  fi
  return 0
}

# Is record $1 marked UNACCOUNTED? rc=0 yes, rc=1 no, rc=2 the question could
# not be answered -- three answers, because "I could not look" is not "no".
_own_pr_record_is_unaccounted() {
  local pid_file="$1" mark=""
  mark="$(_own_pr_unaccounted_mark_path "$pid_file")" || return 2
  [[ -e "$mark" || -L "$mark" ]] && return 0
  # ``-e`` is false for BOTH "there is no mark" and "I was not allowed to look":
  # an unsearchable directory above it answers exactly like an absent file, and
  # reading that as absence let the caller retire the record and launch another
  # writer onto a checkout an unaccounted session may still hold (agent-review
  # HIGH on hstack#1633 round 33). So absence is only reported when the
  # directory it would be in can actually be inspected.
  _own_pr_dir_is_inspectable "${mark%/*}" "the UNACCOUNTED mark of ${pid_file}" || return 2
  # Inspectable and empty is still not proof, and the remaining case is the one
  # a readable-but-NOT-WRITABLE mark directory produces: the write failed, the
  # reader can look, and it truthfully finds nothing -- so an UNACCOUNTED
  # session reads as an ordinary one and the caller picks the pid keep-alive
  # for a wrapper that has already exited (agent-review HIGH on hstack#1633).
  #
  # That case leaves a trace somewhere ELSE, and it leaves it deliberately: a
  # failed mark write escalates to the daemon-wide stranded record, which lives
  # outside the mark directory and so is writable when the mark is not. Its
  # presence means some stop could not be accounted for, and a missing mark
  # under it is INDETERMINATE rather than absent. Answering 2 here routes the
  # caller to the artifact keep-alive, which is the path that does not depend
  # on a pid being alive.
  if [[ -n "${STRANDED_FILE:-}" && -e "${STRANDED_FILE}" ]]; then
    log_err "child-claude: ${pid_file} carries no UNACCOUNTED mark, but ${STRANDED_FILE} records a stop this daemon could not account for -- so the absent mark is INDETERMINATE, not absence"
    return 2
  fi
  return 1
}

# Can $1 actually be looked into ($2 names what for)? rc=0 yes, rc=1 no, with
# the cause logged. ``ls`` rather than ``-r``/``-x``: the shell tests answer for
# the CALLER's permissions in the abstract, while an actual read is what the
# reader is about to rely on, and its error text is the diagnostic.
_own_pr_dir_is_inspectable() {
  local dir="$1" what="$2" err=""
  if ! err="$(ls -d -- "$dir" 2>&1)" || ! err="$(ls -- "$dir" 2>&1 >/dev/null)"; then
    log_err "child-claude: could not inspect ${dir} while looking for ${what} (${err:-no diagnostic}); that is INDETERMINATE, not absence"
    return 1
  fi
  return 0
}

# Does PR $1 have ANY record marked UNACCOUNTED? rc=0 yes, rc=1 no, rc=2 the
# question could not be answered.
#
# The marks are keyed by record basename (``<pr>.<pid>.<nonce>``), so this is a
# per-PR question the LAUNCH side can ask. It has to exist because the lease
# keep-alive below dies with the daemon that started it: after a restart the
# lease expires on its TTL and nothing but this file on disk stands between a
# fresh drive and a checkout that may still be occupied.
_own_pr_pr_has_unaccounted_record() {
  local pr="$1" dir="${CHILD_CLAUDE_UNACCOUNTED_DIR:-}" err="" mark=""
  if [[ -z "$dir" ]]; then
    log_err "child-claude: CHILD_CLAUDE_UNACCOUNTED_DIR is unset, so it cannot be established whether PR #${pr} has an UNACCOUNTED session"
    return 2
  fi
  if ! err="$(mkdir -p "$dir" 2>&1)"; then
    log_err "child-claude: could not reach ${dir} to see whether PR #${pr} has an UNACCOUNTED session (${err:-no diagnostic})"
    return 2
  fi
  _own_pr_dir_is_inspectable "$dir" "PR #${pr}'s UNACCOUNTED marks" || return 2
  _own_pr_dir_is_inspectable "${CHILD_CLAUDE_PID_DIR:-}" "PR #${pr}'s child records" || return 2
  local record=""
  for mark in "$dir/${pr}."*; do
    [[ -e "$mark" || -L "$mark" ]] || continue
    # A mark whose RECORD is gone is inert, and saying so is what keeps a
    # failed mark-removal from wedging this PR for ever (agent-review MEDIUM on
    # hstack#1633 round 33). It is sound because a record is only retired once
    # the session behind it was PROVEN over -- ``_own_pr_child_claude_pid``
    # refuses to retire a marked record precisely so that this can be trusted.
    record="${CHILD_CLAUDE_PID_DIR}/${mark##*/}"
    if [[ ! -e "$record" && ! -L "$record" ]]; then
      log_err "child-claude: PR #${pr}: IGNORING the UNACCOUNTED mark ${mark} -- the record it belongs to (${record}) is gone, so that session was proven over; delete the mark to silence this"
      continue
    fi
    return 0
  done
  return 1
}

# Drop the UNACCOUNTED mark of a retired record -- best effort, and it says so:
# the record it belonged to is gone and every later record carries a fresh
# nonce, so nothing reads this path again.
_own_pr_drop_unaccounted_mark() {
  local mark="" err=""
  mark="$(_own_pr_unaccounted_mark_path "$1")" || return 0
  [[ -e "$mark" || -L "$mark" ]] || return 0
  err="$(rm -f "$mark" 2>&1)" || log_err "child-claude: could not remove the retired record's unaccounted mark ${mark} (${err:-no diagnostic}); it is inert -- every record path carries a fresh nonce, and the per-PR reader IGNORES a mark whose record is gone, so this cannot wedge the PR -- but delete it when convenient"
  return 0
}

# Mint the record path for ONE drive of PR $1 under supervisor pid $2:
# ``$CHILD_CLAUDE_PID_DIR/<pr>.<pid>.<16 hex>``. Every key this file has tried
# to DERIVE from the supervisor -- its pid (round 7), its pid plus start
# second (round 8) -- could be derived again by a later supervisor handed the
# same pid inside the same second, and that drive's unconditional ``rm -f`` of
# "its" path deleted a surviving orphan's only record, after which a stop
# reported clean over a claude still spending (round-10 review HIGH on
# hstack#1633). 64 bits from ``/dev/urandom`` are not a property of the
# supervisor at all, so no later drive can land on them; the pid stays in the
# name as a human-readable hint and nothing parses past the leading ``<pr>``.
_own_pr_new_child_record_path() {
  local pr="$1" pid="$2" nonce=""
  local od_out="" od_rc=0
  od_out="$(od -An -N8 -tx1 /dev/urandom 2>&1)" || od_rc=$?
  nonce="$(printf '%s' "$od_out" | tr -d ' \n')"
  if (( od_rc != 0 )) || [[ ${#nonce} -ne 16 ]]; then
    # Fall back to a key no two drives of this shell share, and SAY WHY: a
    # silent fixed fallback would be the derivable key all over again, and a
    # degrade message that hides od's own error sends nobody to the cause
    # (round-14 review MEDIUM on hstack#1633).
    nonce=""
    log_err "child-claude: /dev/urandom could not supply a record nonce (od rc=${od_rc}: ${od_out:-no output}); using \$RANDOM and the clock for PR #${pr} supervisor ${pid}"
    nonce="$(printf '%04x%04x%04x%08x' "$RANDOM" "$RANDOM" "$RANDOM" "$(date +%s)")"
  fi
  printf '%s/%s.%s.%s' "$CHILD_CLAUDE_PID_DIR" "$pr" "$pid" "$nonce"
}

# Create the record at $1 for claude pid $2 (start token $3, launch argv $4).
# CREATE, not write: under ``set -C`` the ``>`` redirection refuses a path that
# already exists, so even a re-minted path fails loudly here instead of
# silently replacing another drive's record. rc=1 with the failure named when
# the record exists or the directory cannot be written.
_own_pr_create_child_record() {
  local pid_file="$1" pid="$2" token="$3" marker="$4" err=""
  if ! err="$( (set -C; printf '%s\t%s\t%s\n' "$pid" "$token" "$marker" > "$pid_file") 2>&1 )"; then
    log_err "child-claude: could not CREATE record ${pid_file} for PID ${pid}: ${err:-a record already exists at that path}"
    return 1
  fi
  return 0
}

# Wait for claude pid $1 -- UNLESS it is stranded ($2 == 1: it survived SIGTERM
# and SIGKILL, so ``wait`` could block for ever on a process nothing can end).
# ``drive_pr`` used to log "NOT waiting on it" and then wait unconditionally,
# so an unsignalable or stuck child wedged the supervisor despite the log
# (round-11 review HIGH on hstack#1633). A stranded child is logged with its
# record path -- the record is KEPT so a later stop can still find it -- and
# rc=1 is returned without waiting. Runs in the caller's shell (no subshell),
# because ``wait`` only reaches a child of the shell that calls it.
_own_pr_await_child_or_strand() {
  local pid="$1" stranded="$2" pr="$3" record="$4"
  if (( stranded == 1 )); then
    log_err "drive_pr: PR #${pr} claude PID ${pid} is STRANDED (survived SIGTERM and SIGKILL); NOT waiting on it; record ${record} is KEPT for a later stop"
    return 1
  fi
  wait "$pid"
}

# Remove the record at $1 -- but ONLY if it names $2, this drive's own claude
# pid. The path is per-drive, so nothing else should ever be there; the content
# check is what makes that an invariant rather than an assumption, because a
# record this drive did not write describes a child it must not erase from
# every later stop's view (round-10 review HIGH on hstack#1633). rc=1 and the
# record KEPT when it names another pid OR when it cannot be read -- a read
# failure used to become an empty first field and the record was then deleted
# with no diagnostic, losing the audit and the later-stop handle (round-11
# review MEDIUM); an absent or empty record is nothing to keep.
_own_pr_drop_own_child_record() {
  local pid_file="$1" own_pid="$2" first="" err=""
  [[ -n "$pid_file" ]] || return 0
  [[ -e "$pid_file" || -L "$pid_file" ]] || return 0
  if ! first="$(head -n 1 "$pid_file" 2>&1)"; then
    err="$first"
    log_err "child-claude: NOT deleting record ${pid_file}: it exists but could not be read (${err:-no diagnostic}); keeping it as an integrity failure for the next sweep"
    return 1
  fi
  first="${first%%$'\t'*}"
  if [[ -n "$first" && "$first" != "$own_pid" ]]; then
    log_err "child-claude: NOT deleting record ${pid_file}: it names PID '${first}', not this drive's claude PID '${own_pid}'"
    return 1
  fi
  _own_pr_retire_child_record "$pid_file" "this drive's own record for claude PID ${own_pid}"
}

# What a live process presents to the READ side: its start instant AND its
# command line, from ONE ``ps`` call so both halves describe the same
# observation. ``_own_pr_identity_matches_record`` holds it against the record
# and owns the rule; this only observes.
#
# The start instant alone was NOT an identity -- see that function for the
# same-second PID recycle it could not rule out (round-8 review HIGH on
# hstack#1633).
#
# The PARENT pid deliberately stays OUT of the observation, though it would
# also distinguish a replacement: ORPHANED claude sessions are exactly what
# these records exist to reach, and orphaning REWRITES the parent to init -- so
# an identity carrying it would stop matching at precisely the moment the
# record became worth acting on.
_own_pr_pid_identity_token() {
  _own_pr_pid_ps_token "$1" 'lstart=,command=' 'identity'
}
