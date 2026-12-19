# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 11 of 25 (child-signals). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

_signal_live_children() {
# An unlistable $ACTIVE_DIR yields no markers, and this pass feeds ``cmd_stop``'s
# completeness: seeing nothing would report a clean stop over every session
# whose marker it could not read (found by the round-34 discovery rule, same
# class as the mark reader). It is counted stranded instead.
if ! _own_pr_dir_is_inspectable "$ACTIVE_DIR" "the in-flight child markers"; then
  printf 'ERROR: %s could not be listed, so this stop did NOT see the in-flight children; it is INCOMPLETE\n' "$ACTIVE_DIR" >&2
  stranded=$((stranded + 1))
  return 0
fi
if compgen -G "$ACTIVE_DIR/*" >/dev/null; then
  for marker in "$ACTIVE_DIR"/*; do
    [[ -f "$marker" ]] || continue
    # ``|| true`` because errexit is ACTIVE here: the top-level dispatch
    # calls ``cmd_stop`` bare, not in an OR-list, so a helper returning 1
    # aborts the whole script. Before the extraction this path was a
    # ``continue`` inside the loop and could not fail; afterwards, one
    # unreadable marker would have exited before the REMAINING markers were
    # signalled at all -- and every existing test invoked ``cmd_stop ||
    # rc=$?``, where errexit is disabled, so none of them could see it
    # (review of hstack#1592).
    _signal_one_child_marker "$marker" || true
  done
fi
}

# Give the signalled wrappers their own cleanup window, escalate to SIGKILL
# only if they overrun it, then remove each marker whose child is PROVEN dead.
# SIGKILL any wrapper still alive after its own cleanup window, counting each
# one so the caller can warn about the worktree release it just skipped.
_sigkill_overrunning_children() {
  local index=0
while (( index < ${#child_pids[@]} )); do
  if kill -0 "${child_pids[$index]}" 2>/dev/null; then
    # Reached only when the wrapper ignored SIGTERM for longer than its own
    # cleanup window. SIGKILL now takes its ``_release_child_worktree``
    # with it, so the pool slot leaks -- say so rather than reporting a
    # clean stop (review of hstack#1592).
    printf 'WARNING: PR #%s child PID %s did not exit within its own cleanup window; SIGKILLing it, which skips the worktree release\n' \
      "${child_labels[$index]}" "${child_pids[$index]}" >&2
    kill -9 "${child_pids[$index]}" 2>/dev/null || true
    killed_hard=$((killed_hard + 1))
  fi
  index=$((index + 1))
done
}

# Remove the marker of every child PROVEN dead; keep the marker of any that is
# not, because the marker is the only record that it existed.
_clear_dead_child_markers() {
  local index=0
while (( index < ${#child_pids[@]} )); do
  if kill -0 "${child_pids[$index]}" 2>/dev/null; then
    printf 'ERROR: PR #%s child PID %s is still alive after SIGTERM and SIGKILL; its marker is being KEPT\n' \
      "${child_labels[$index]}" "${child_pids[$index]}" >&2
    stranded=$((stranded + 1))
  elif [[ -n "${child_notes[$index]}" ]] && ! _own_pr_account_for_stranded_note_child "${child_markers[$index]}" "${child_notes[$index]}"; then
    # The supervisor is dead, but its STRANDED note names a claude group that
    # is not confirmed gone. The marker is that group's only handle here.
    printf 'ERROR: PR #%s marker %s carries a STRANDED note whose claude process group is not confirmed gone; the marker is KEPT and this stop is INCOMPLETE\n' \
      "${child_labels[$index]}" "${child_markers[$index]}" >&2
    stranded=$((stranded + 1))
  elif ! rm -f "${child_markers[$index]}" || [[ -e "${child_markers[$index]}" ]]; then
    printf 'ERROR: PR #%s marker %s could not be removed; a later start would trip over it\n' \
      "${child_labels[$index]}" "${child_markers[$index]}" >&2
    stranded=$((stranded + 1))
  fi
  index=$((index + 1))
done
}

_escalate_and_clear_children() {
if (( ${#child_pids[@]} > 0 )); then
  _await_children_exiting
  _sigkill_overrunning_children
  sleep 1
  _clear_dead_child_markers
  if (( killed_hard > 0 )); then
    # Reported, NOT counted as stranded. ``stranded`` means a child may still
    # be ALIVE -- it keeps the pidfile and refuses restart, which is the right
    # response to a possible second claude session and the wrong one to a
    # recoverable resource leak. The wrapper here is proven dead; what it
    # skipped is its worktree release, which ``gc`` reclaims. Blocking every
    # later start on that would turn a leaked slot into a stopped daemon.
    printf 'WARNING: %d child worktree slot(s) may be leaked, because their wrapper was SIGKILLed before it released them; run `%s gc` to reclaim\n' \
      "$killed_hard" "$(basename "$0")" >&2
  fi
fi
}

# Persist the fact that a stop left something behind, so a later start refuses.
_record_stranded_stop() {
  local reason="$1"
  mkdir -p "$STATE_DIR" 2>/dev/null || true
  if printf 'A stop left this daemon unaccounted for: %s\nInvestigate with: ps -ef | grep claude\nRemove this file once nothing is left running.\n' \
    "$reason" > "$STRANDED_FILE" 2>/dev/null; then
    printf 'recorded the stranded stop in %s; start will refuse until it is removed\n' "$STRANDED_FILE" >&2
    return 0
  fi
  # The write failed. Whatever is at that path stays there, and the start
  # guard tests ``-e``, so the obstruction refuses the start by itself: the
  # case where persistence failed must not be the case that starts beside a
  # live child. Say so anyway, because an operator who deletes the confusing
  # thing at that path is deleting the guard (review of hstack#1592).
  printf 'ERROR: could not write the stranded record %s (%s)\n' "$STRANDED_FILE" "$reason" >&2
  if [[ -e "$STRANDED_FILE" ]]; then
    printf 'whatever occupies that path will still block a start; investigate it rather than removing it blindly\n' >&2
  else
    printf 'ERROR: and nothing occupies that path, so a later start will NOT be blocked and may run beside the survivor\n' >&2
  fi
  return 1
}


# ---------------------------------------------------------------------------
# Grandchild ``claude`` observation (hstack#1633).
#
# The child termination above is driven by the SUPERVISOR markers in
# ``$ACTIVE_DIR``, and the wrapper's own ``_terminate_child_claude_for_cleanup``
# normally ends its claude. But a supervisor that is SIGKILLed never reaches
# that cleanup, so its claude survives, keeps spending and keeps mutating the
# worktree while no marker names it. The daemon RECORDS that grandchild's PID,
# so it is directly observable -- observe it instead of inferring it from the
# supervisor's state.
# ---------------------------------------------------------------------------

# rc=0 with output    -- a usable PID record
# rc=0 with no output -- no record exists, so there is no child to kill
# rc=2                -- a record EXISTS but could not be read or is malformed
#
# The third case must not collapse into the second: that turns "I cannot tell
# what this record names" into "there is no child", and the caller then reports
# a successful kill while claude is still running.
#
# Validation delegates to ``_own_pr_signalable_pid`` so this inherits the
# hardening there (leading zeros, and the 7-digit cap that stops bash's signed
# arithmetic wrapping an over-long digit string into a plausible PID).
# $1: the RECORD PATH. Records are keyed ``<pr>.<generation>`` so that a PR
# driven again does not overwrite the record of a previous generation whose
# claude is still alive (review of hstack#1633).
# Parse one record into ``_CHILD_RECORD_PID`` / ``_CHILD_RECORD_TOKEN`` /
# ``_CHILD_RECORD_MARKER``.
#
# The record is ``<pid>TAB<start instant>TAB<launch argv>``. The third field
# arrived with the round-8 review HIGH: the start instant is one-second
# precise, so it cannot tell a PID recycled INSIDE that second from the child
# that was recorded -- see ``_own_pr_identity_matches_record``.
# rc=0 parsed, rc=1 no such record, rc=2 present but unusable (and said so).
_CHILD_RECORD_PID=""
_CHILD_RECORD_TOKEN=""
_CHILD_RECORD_MARKER=""
# Only a STRANDED note carries a process group; a record never does. It is
# cleared by BOTH readers all the same, so a record read can never be judged
# against a group left behind by an earlier note.
_CHILD_RECORD_GROUP=""


# Clear all four before a read. ONE definition because both readers must clear
# the SAME set: a field one of them forgets is a field the next judgement makes
# against a value left over from an earlier record.
_own_pr_clear_child_record() {
  _CHILD_RECORD_PID=""
  _CHILD_RECORD_TOKEN=""
  _CHILD_RECORD_MARKER=""
  _CHILD_RECORD_GROUP=""
}


_own_pr_read_child_record() {
  local pid_file="$1" pr raw rest
  _own_pr_clear_child_record
  pr="$(basename "$pid_file")"
  pr="${pr%%.*}"
  if [[ ! -e "$pid_file" && ! -L "$pid_file" ]]; then
    # ABSENT only when the directory it would be in can be inspected: ``-e`` is
    # false for an unsearchable ancestor too, and the caller reads rc=1 as
    # "there is no session here", which is a clean stop over one it could not
    # see (found by the round-34 discovery rule, same class as the mark reader).
    _own_pr_dir_is_inspectable "${pid_file%/*}" "the child record ${pid_file}" || return 2
    return 1
  fi
  if ! raw="$(cat "$pid_file" 2>&1)"; then
    log_err "child-claude: PR #${pr} record ${pid_file} exists but could not be read: ${raw}"
    return 2
  fi
  rest="${raw#*$'\t'}"
  [[ "$rest" == "$raw" ]] && rest=""
  _CHILD_RECORD_TOKEN="${rest%%$'\t'*}"
  _CHILD_RECORD_MARKER="${rest#*$'\t'}"
  # No second TAB: a two-field record, written before the launch argv was part
  # of the identity. Left EMPTY rather than defaulted to the start instant,
  # because an empty marker is what makes the matcher refuse it.
  [[ "$_CHILD_RECORD_MARKER" == "$rest" ]] && _CHILD_RECORD_MARKER=""
  _CHILD_RECORD_PID="$(_own_pr_signalable_pid "${raw%%$'\t'*}")" || {
    log_err "child-claude: PR #${pr} record ${pid_file} does not hold a usable PID: ${raw}"
    return 2
  }
  if [[ -z "$_CHILD_RECORD_TOKEN" ]]; then
    log_err "child-claude: PR #${pr} record ${pid_file} carries no start token (written before hstack#1633); refusing to signal PID ${_CHILD_RECORD_PID} on a number alone"
    return 2
  fi
  return 0
}

# Does the LIVE identity ($1, ``<start instant> <command line>``) belong to the
# process the parsed record describes?
#
# TWO independent facts, because neither alone is an identity:
#
#   * the START INSTANT, as a PREFIX test -- ``ps`` prints the format in the
#     order it was given, so the recorded instant is exactly what the live
#     identity opens with, and no parse of a five-field date is needed.
#   * the LAUNCH ARGV, by CONTAINMENT. ``lstart`` is one-second precise, so a
#     PID recycled inside the second the child started presents the very same
#     instant, and the sweep would then have called the replacement ours
#     (round-8 review HIGH on hstack#1633). The arguments this daemon passed
#     are a fact the replacement cannot inherit from the number it was handed.
#
# What this identity is FOR, since hstack#1633 round 29: deciding whether a live
# pid is still the session a record or a note describes, for REPORTING it and
# for keeping that PR's writer lease alive. It is NOT what authorises a signal,
# and nothing here signals a claude session by name any more -- round 28 showed
# why no post-hoc check can: a second own-pr invocation with identical arguments
# can be handed the stale pid inside the same one-second ``lstart`` resolution,
# and there is no finer observation available on this platform. Sessions are
# ended by the lifeline instead (see OWN_PR_CHILD_WRAPPER).
#
# CONTAINMENT rather than equality, and the recorded argv is what the daemon
# LAUNCHED rather than a command line it observed, because every ``exec`` in
# the launch chain rewrites the command line while preserving the arguments:
# the backgrounded shell execs ``perl``, ``perl`` sets the process group and
# execs ``claude``, and ``claude`` on PATH is itself a shim that execs the real
# CLI. Measured on this host, ``ps`` at record-writing time reports the
# ``perl`` launcher every single time, so a recorded OBSERVATION would never
# match what a later sweep sees -- the sweep would call every live child
# "reused", delete its record and report a clean stop, which is a strictly
# worse failure than the same-second recycle above.
#
# An EMPTY marker is a two-field record from before this format. It is refused
# rather than waved through, because containment of an empty string is true of
# every process alive.
#
# THREE answers, not two (round-9 review HIGH). "The full marker is not in the
# live command line" has TWO causes that a boolean collapses into one: the PID
# now names a DIFFERENT process, or the readout of OUR process was incomplete
# or ambiguous. The consequences are not symmetric -- calling a live child
# "reused" deletes its record and reports a clean stop while claude keeps
# spending, which is the worst outcome this family has -- so the ambiguous case
# gets its own answer and is treated like a probe that could not answer.
#
# How the two are told apart: a live command line that carries the marker's
# LEADING portion but not all of it is not what a different process looks like
# -- it is what a truncated or racing readout of OURS looks like. The leading
# portion is bounded rather than "any prefix" so the test cannot be satisfied
# by a one-character coincidence; 24 characters is long enough that no
# unrelated command line carries it by accident, and short enough to still
# match a readout cut off early.
_OWN_PR_IDENTITY_LEAD_CHARS=24
# rc=0 MATCH, rc=1 MISMATCH (a genuinely different process), rc=2
# INDETERMINATE (evidence of an incomplete readout of the recorded process),
# rc=3 LEGACY -- a two-field record from before the launch argv was part of the
# identity. That is NOT a mismatch: returning 1 for it made the caller log
# "reused", DELETE the record and report a clean stop, which during an upgrade
# left a live claude running with its only tracking record gone (round-11
# review HIGH on hstack#1633). It is not a match either -- containment of an
# empty argv is true of every process alive -- so it gets its own answer and
# the caller keeps the record and fails the stop.
_own_pr_identity_matches_record() {
  local live="$1" lead
  [[ -n "$_CHILD_RECORD_MARKER" ]] || return 3
  [[ "$live" == "${_CHILD_RECORD_TOKEN} "* ]] || return 1
  [[ "$live" == *"$_CHILD_RECORD_MARKER"* ]] && return 0
  lead="${_CHILD_RECORD_MARKER:0:$_OWN_PR_IDENTITY_LEAD_CHARS}"
  [[ "$live" == *"$lead"* ]] && return 2
  return 1
}

# $1: the RECORD PATH. Prints the PID only when a LIVE process still presents
# the IDENTITY the record captured -- see _own_pr_read_child_record for the
# record format and _own_pr_identity_matches_record for why neither a number
# nor a number plus a start second is one.
#
# rc=0 with output    -- a live process matching the record
# rc=0 with no output -- nothing to kill (no record, or the process is gone,
#                        or the PID was reused and the record was retired)
# rc=2                -- the question could not be answered: the record is
#                        unreadable, ``ps`` could not answer, or the live
#                        identity is INDETERMINATE. The record is KEPT in every
#                        rc=2 case, and the caller reports the stop as
#                        incomplete rather than clean.
_own_pr_child_claude_pid() {
  local pid_file="$1" pr pid live_token token_rc=0 read_rc=0 judge_rc=0
  pr="$(basename "$pid_file")"
  pr="${pr%%.*}"
  _own_pr_read_child_record "$pid_file" || read_rc=$?
  (( read_rc == 1 )) && return 0
  (( read_rc == 0 )) || return 2
  pid="$_CHILD_RECORD_PID"
  live_token="$(_own_pr_pid_identity_token "$pid")" || token_rc=$?
  # The probe could not answer: we cannot tell a live orphan from an absent
  # one, and reporting absence would call the stop clean.
  (( token_rc == 2 )) && return 2
  # The recorded pid is confirmed ABSENT, and since hstack#1633 round 29 that
  # is the END of the session, not the start of a hunt for its descendants. The
  # recorded pid is the RESIDENT WRAPPER: it ends its child's process group and
  # reaps it before exiting, so its absence is proof that the group is gone.
  # (The old code probed "the group behind the recorded pid" here, and round 28
  # showed that probe could never establish ownership: a member's start instant
  # proves when it existed, never when it JOINED the group.)
  if (( token_rc == 1 )); then
    # ABSENT is only proof that the group is gone when the wrapper exited under
    # its own steam: it ends its child's process group and reaps it before it
    # goes. A wrapper that exited UNACCOUNTED said the opposite -- that it could
    # NOT tell -- so its absence proves nothing and the record stays
    # (agent-review HIGH on hstack#1633 round 31).
    local unaccounted_rc=0
    _own_pr_record_is_unaccounted "$pid_file" || unaccounted_rc=$?
    if (( unaccounted_rc == 0 )); then
      log_err "child-claude: PR #${pr} claude session wrapper ${pid} has exited, but it exited UNACCOUNTED -- it could not tell whether claude's process group was gone -- so its absence is NOT proof; KEEPING record ${pid_file} and reporting this stop INCOMPLETE; inspect: ps -o pid=,pgid=,lstart=,command= -g ${pid}"
      return 2
    fi
    if (( unaccounted_rc == 2 )); then
      log_err "child-claude: PR #${pr} claude session wrapper ${pid} has exited but it could not be established whether it exited UNACCOUNTED; KEEPING record ${pid_file} and reporting this stop INCOMPLETE"
      return 2
    fi
    _own_pr_retire_child_record "$pid_file" "PR #${pr}: claude session wrapper ${pid} exited under its own steam, having ended and reaped the process group it held" || return 2
    return 0
  fi
  _own_pr_judge_identity "$pid_file" "$pr" "$pid" "$live_token" || judge_rc=$?
  (( judge_rc == 3 )) && return 0
  (( judge_rc == 0 )) || return 2
  printf '%s\n' "$pid"
}

# Hold the LIVE identity $4 of pid $3 (record $1, PR $2) against the record.
# rc=0 it is our child; rc=2 KEEP the record and fail the stop (indeterminate
# readout, or a legacy two-field record); rc=3 a REUSED pid -- the record was
# retired (checked) and there is nothing to signal; rc=2 also when that
# retirement fails, so a persistent record is never reported as success.
_own_pr_judge_identity() {
  local pid_file="$1" pr="$2" pid="$3" live_token="$4" match_rc=0
  _own_pr_identity_matches_record "$live_token" || match_rc=$?
  if (( match_rc == 2 )); then
    # An INDETERMINATE identity is the probe-could-not-answer case, not the
    # reused one: the live command line carries the recorded launch argv's
    # opening but not all of it, which is what an incomplete readout of OUR
    # child looks like. Keep the record, signal nothing, and fail the stop, so
    # the next sweep looks again instead of a clean stop being reported over a
    # claude that is still spending (round-9 review HIGH).
    log_err "child-claude: PR #${pr} PID ${pid} identity is INDETERMINATE (recorded launch argv '${_CHILD_RECORD_MARKER}', live identity '${live_token}'): the live command line carries the argv's opening but not all of it, so this is an incomplete readout rather than a different process; KEEPING the record and NOT signalling it"
    return 2
  fi
  if (( match_rc == 3 )); then
    # A LEGACY two-field record names a process that is ALIVE (the probe above
    # answered) but carries no argv to hold it against. Neither signalled nor
    # deleted: KEPT, named, and the stop reported incomplete, so an operator
    # sees the upgrade-era record instead of a clean stop over a live claude.
    log_err "child-claude: PR #${pr} PID ${pid} is recorded by a LEGACY two-field record ${pid_file} (start '${_CHILD_RECORD_TOKEN}', no launch argv) and is alive (live identity '${live_token}'); a start instant alone is not an identity, so NOT signalling it and KEEPING the record -- this stop is incomplete until that process exits or the operator ends it"
    return 2
  fi
  if (( match_rc != 0 )); then
    log_err "child-claude: PR #${pr} PID ${pid} was reused (recorded start '${_CHILD_RECORD_TOKEN}' and launch argv '${_CHILD_RECORD_MARKER}', live identity '${live_token}'); NOT signalling it"
    _own_pr_retire_child_record "$pid_file" "PR #${pr}: PID ${pid} was reused" || return 2
    return 3
  fi
  return 0
}
