# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 10 of 25 (stranded-children). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# One INDETERMINATE pass of the keep-alive (PR $1, pid $2). rc=0 keep beating,
# rc=1 the bound is spent and the keep-alive must stop.
#
# Keeping the lease while the answer is merely unreadable is the protective
# side: dropping it on a transient read lets a peer writer into a checkout a
# stranded session still holds (round-31 review HIGH). Bounding that is the
# OTHER protective side: renewing for ever on a pid nobody can identify is one
# stranded child blocking every later writer (round-27 review HIGH). Both are
# real; the bound is what tells them apart.
_own_pr_stranded_unknown_pass_ok() {
  local pr="$1" pid="$2"
  # 10# forces base TEN, and the EFFECTIVE bound is what the operator is shown.
  # Bash reads a leading-zero literal as octal, so ``08`` -- a whole number of
  # passes to everyone except bash arithmetic, and one the digit-only
  # validation accepts -- made the comparison fail outright, take its false
  # branch, and renew the writer lease FOR EVER: the exact never-stops failure
  # this bound exists to end (agent-review HIGH on hstack#1633 round 43). The
  # rule was already written down beside the same fix to
  # ``_child_stop_grace_seconds`` -- "it lives wherever a validated digit
  # string meets $(( ))" -- and the next knob repeated it anyway, so it is now
  # enumerated over the whole script by a test rather than remembered.
  local limit=$(( 10#$OWN_PR_STRANDED_IDENTITY_UNKNOWN_LIMIT ))
  _OWN_PR_STRANDED_UNKNOWN_PASSES=$(( _OWN_PR_STRANDED_UNKNOWN_PASSES + 1 ))
  if (( _OWN_PR_STRANDED_UNKNOWN_PASSES > limit )); then
    log_err "drive_pr: PR #${pr} stranded claude session ${pid} has been unidentifiable for ${_OWN_PR_STRANDED_UNKNOWN_PASSES} consecutive passes (limit ${limit}); keep-alive ends and the lease expires by its TTL -- inspect what holds that pid before another writer takes this PR"
    return 1
  fi
  log_err "drive_pr: PR #${pr} keeping the writer lease alive while the identity of stranded claude session ${pid} is unreadable (pass ${_OWN_PR_STRANDED_UNKNOWN_PASSES} of ${limit})"
  return 0
}

# Is pid $1 (PR $2) still the stranded child this lease is held for?
# rc=0 PROVEN ours, rc=1 PROVEN not ours (gone, or a different process), rc=2
# INDETERMINATE with the cause named.
#
# Two review findings pull on this one lever in OPPOSITE directions, and the
# third value is what settles them rather than another flip:
#
#   * round 27: renewing on a pid we cannot identify is how one stranded child
#     holds a PR's writer lease for ever and blocks every later writer;
#   * round 31: ending the keep-alive on a TRANSIENT or partial read lets the
#     lease expire while the stranded session still holds the checkout, and a
#     peer writer then acquires the PR.
#
# Both are true of a BOOLEAN. With three values the caller can keep beating
# while the answer is merely unreadable and stop once it has stayed unreadable
# for a bounded number of passes -- see _own_pr_keep_lease_while_child_lives.
#
# An INDETERMINATE identity match (the live command line carries the recorded
# argv's opening but not all of it) is evidence of an incomplete readout of OUR
# process, not of a different one; a LEGACY record carries no argv to judge by.
# Neither is a mismatch, and neither used to be told apart from one.
_own_pr_stranded_child_is_still_ours() {
  local pid="$1" pr="$2" live="" rc=0 match_rc=0
  live="$(_own_pr_pid_identity_token "$pid")" || rc=$?
  if (( rc == 1 )); then
    return 1
  fi
  if (( rc != 0 )); then
    log_err "drive_pr: PR #${pr} could not read the identity of stranded claude session ${pid}; that is INDETERMINATE, not a mismatch"
    return 2
  fi
  _own_pr_identity_matches_record "$live" || match_rc=$?
  (( match_rc == 0 )) && return 0
  if (( match_rc == 2 )); then
    log_err "drive_pr: PR #${pr} pid ${pid} presents the recorded argv's opening but not all of it (live identity '${live}'); that is an incomplete readout of OUR session, not a different process"
    return 2
  fi
  if (( match_rc == 3 )); then
    log_err "drive_pr: PR #${pr} pid ${pid} is recorded by a LEGACY record with no launch argv, so its identity cannot be judged (live identity '${live}')"
    return 2
  fi
  log_err "drive_pr: PR #${pr} pid ${pid} is alive but is no longer the stranded claude session this lease was held for (live identity '${live}'); the keep-alive stops rather than renewing this PR's lease from a recycled number"
  return 1
}

# ONE heartbeat of the stranded-child lease for PR $1 (token $2). rc=0 beat;
# rc=1 TRANSIENT failure, logged with the script's rc and stderr, the caller
# retries at the next interval; rc=2 the lease is AUTHORITATIVELY not ours --
# released, expired, or taken over by another token -- so beating is over.
#
# The lease script's contract (``pr_writer_lease.main``): ``LeaseNotOwned``
# -- raised by ``_require_owned_lease_path`` as either ``no active PR writer
# lease at ...`` or ``lease token mismatch at ...`` -- exits 1, and so do
# OSError / TimeoutError; there is no distinct exit code for "not the holder",
# so the message text is the discriminator the contract offers.
_own_pr_stranded_heartbeat_once() {
  local pr="$1" token="$2" out="" rc=0
  out="$(python3 "$LEASE_SCRIPT" heartbeat "$pr" --repo-root "$DRIVE_REPO_PATH" --token "$token" 2>&1)" || rc=$?
  (( rc == 0 )) && return 0
  if [[ "$out" == *"no active PR writer lease"* || "$out" == *"lease token mismatch"* ]]; then
    log_err "drive_pr: PR #${pr} stranded-child lease keep-alive STOPPING: the lease is no longer ours (rc=${rc}: ${out}); a peer may now acquire this PR while the stranded group lives -- end that group"
    return 2
  fi
  log_err "drive_pr: PR #${pr} stranded-child lease heartbeat failed transiently (rc=${rc}: ${out:-no output}); retrying at the next interval"
  return 1
}

# Everything a STRANDED child must leave behind so the PR still reads as
# actively written: a child record (written NOW if none exists -- the record
# may have failed to be created before the child became stranded -- or a loud
# refusal, never a claim that one is kept), the STRANDED note on the marker,
# and the writer lease kept alive while the group lives. The worktree slot is
# also kept (the caller never releases it on this path). $1 pr, $2 marker,
# $3 claude pid, $4 record path, $5 start token, $6 launch argv, $7 lease
# token, $8 worktree slot.
_own_pr_cleanup_stranded_child() {
  local pr="$1" marker="$2" claude_pid="$3" record="$4" token="$5" argv="$6" lease="$7" slot="$8"
  # $9: the supervisor SAW exit 144. Carried rather than re-read, so the choice
  # below survives both the mark and the stranded record failing to write.
  local known_unaccounted="${9:-0}"
  if [[ -e "$record" || -L "$record" ]]; then
    log_err "drive_pr: PR #${pr} claude PID ${claude_pid} is STRANDED; record ${record} is KEPT"
  elif [[ -n "$claude_pid" ]] && _own_pr_create_child_record "$record" "$claude_pid" "$token" "$argv"; then
    log_err "drive_pr: PR #${pr} claude PID ${claude_pid} is STRANDED; it had NO record yet, so one was written now at ${record}"
  else
    log_err "drive_pr: PR #${pr} claude PID '${claude_pid}' is STRANDED and has NO child record (none existed and none could be written at ${record}); a later stop cannot find it by record -- the STRANDED marker is the only handle"
  fi
  log_err "drive_pr: PR #${pr}: NOT releasing worktree slot '${slot}', NOT releasing the writer lease, KEEPING marker ${marker} with a STRANDED note"
  local rc=0
  # The note is the guard ORDINARY POLLING reads: without it the marker is a
  # plain pid line, the next poll finds that pid dead, removes the marker as
  # stale, and once the writer lease expires a second writer launches beside a
  # session that is still running (agent-review MEDIUM on hstack#1633 round 30).
  # ``|| true`` used to discard exactly that failure.
  if ! _own_pr_mark_stranded "$marker" "$claude_pid" "$record" "$token" "$argv"; then
    rc=1
    # The daemon-wide stranded record is the durable fallback, and ``drive_pr``
    # now refuses to launch ANY writer while it exists -- so the protection
    # survives a marker this drive could not write, at the price of holding the
    # whole daemon until an operator has looked.
    if _record_stranded_stop "PR #${pr}: claude session ${claude_pid} is STRANDED and its marker ${marker} could not be marked (record ${record})"; then
      log_err "drive_pr: PR #${pr}: the STRANDED note could not be written, so the daemon-wide stranded record ${STRANDED_FILE} was written instead; no writer will be launched until an operator removes it"
    else
      log_err "drive_pr: PR #${pr}: NEITHER the STRANDED note nor the daemon-wide stranded record could be written; NOTHING on disk now stops a second writer from launching beside claude session ${claude_pid} -- end that session by hand and inspect ${marker} and ${STRANDED_FILE}"
    fi
  fi
  # WHICH keep-alive depends on what the record says: an UNACCOUNTED session has
  # no live pid to watch (that is what exit 144 means), so its lease is held on
  # the artifact instead.
  if ! _own_pr_start_stranded_lease_keep_alive "$pr" "$lease" "$claude_pid" "$record" "$token" "$argv" \
      "$known_unaccounted"; then
    rc=1
  fi
  return "$rc"
}

# The IDENTITY a STRANDED note carries, loaded into the ``_CHILD_RECORD_*``
# variables the record matcher already uses, so a note is judged by exactly
# the same rule as a record. Fields are TAB-separated after the human-readable
# head: ``STRANDED claude_pid=<pid> record=<path> since=<ts>\t<start>\t<argv>``.
# rc=1 when the note carries no usable pid.
_own_pr_note_identity() {
  local note="$1" rest=""
  _own_pr_clear_child_record
  local head="${note%%$'\t'*}"
  # Read BEFORE the head is consumed by the pid parse below. A note written
  # before this field existed simply has no ``group=``, and stays empty.
  if [[ "$head" == *" group="* ]]; then
    _CHILD_RECORD_GROUP="${head##* group=}"
    _CHILD_RECORD_GROUP="${_CHILD_RECORD_GROUP%% *}"
  fi
  head="${head#*claude_pid=}"
  _CHILD_RECORD_PID="$(_own_pr_signalable_pid "${head%% *}")" || return 1
  rest="${note#*$'\t'}"
  [[ "$rest" == "$note" ]] && return 0
  _CHILD_RECORD_TOKEN="${rest%%$'\t'*}"
  _CHILD_RECORD_MARKER="${rest#*$'\t'}"
  [[ "$_CHILD_RECORD_MARKER" == "$rest" ]] && _CHILD_RECORD_MARKER=""
  return 0
}

# ACCOUNT for the claude session a STRANDED note names. Nothing is signalled
# here either: the note is a HANDLE, not a licence to kill by number.
#
# A STRANDED note is written when a supervisor could not end its own session on
# the way out, and it carries that session's identity (start instant + launch
# argv) after the human-readable head, because the record it points at may not
# exist -- when record creation failed, the note is the only handle a later stop
# has (round-17 review HIGH on hstack#1633).
#
# rc=0 the session is over (the marker may be retired); rc=1 it is still there,
# or the question could not be answered -- KEEP the marker, stop INCOMPLETE.
# A LIVE pid whose identity does NOT match the note is somebody else's process
# that happens to hold that number, which is precisely why it is not signalled.
# Whether a process group still holds members. 0 = yes, 1 = no, 2 = the
# process table could not be read (which is NOT an empty group).
#
# The WHOLE table is read (``-A -o pid=,pgid=``) and filtered here, never
# ``ps -g <pgid>``: BSD ps reads ``-g`` as a process GROUP, procps (Linux) as a
# session/group NAME, so on Linux a live group read as empty and a stop was
# reported finished while descendants still ran. ``-A`` with ``-o`` means the
# same on both, and an empty table is impossible (ps itself is in it).
_own_pr_group_has_members() {
  local pgid="$1" out="" rc=0 members="" filter_rc=0
  out="$(LC_ALL=C TZ=UTC ps -A -o pid=,pgid= 2>&1)" || rc=$?
  if (( rc != 0 )) || [[ -z "${out//[[:space:]]/}" ]]; then
    log_err "child-claude: could not read the process table for group ${pgid} (rc=${rc}): ${out}"
    return 2
  fi
  # Checked explicitly: callers reach this through an OR-list, where errexit
  # is off, and a failed filter must never read as an empty group (rc=1).
  members="$(awk -v g="$pgid" '$2 == g { print $1 }' <<<"$out")" || filter_rc=$?
  if (( filter_rc != 0 )); then
    log_err "child-claude: could not filter the process table for group ${pgid} (awk rc=${filter_rc}); that is NOT an empty group"
    return 2
  fi
  [[ -z "$members" ]] || return 0
  return 1
}

# A wrapper named by a STRANDED note that is no longer running has NOT thereby
# been shown to be finished. Exit 144 means "claude exited and I could not
# account for its process group", so the wrapper going away leaves the group
# question exactly as open as it was. This file already applies that rule where
# an UNACCOUNTED record is read directly -- absence is not proof, keep the
# record, report the stop INCOMPLETE -- and this path now applies it too
# (agent-review HIGH on hstack#1633 round 37).
#
# 0 = the session is genuinely over; 1 = it may not be, so the caller keeps the
# marker and reports the stop incomplete.
_own_pr_stranded_wrapper_is_finished() {
  local pr="$1" marker="$2" pid="$3" group="$4" group_rc=0 why=""
  # The group is the one the NOTE recorded, never the wrapper's own pid: the
  # wrapper joins its child's group and so is not its leader, which made
  # ``ps -g <wrapper pid>`` select a group that as a rule does not exist --
  # answering "empty" for every session and retiring markers over live
  # descendants, the exact false clean stop this PR exists to remove
  # (agent-review HIGH on hstack#1633).
  if [[ ! "$group" =~ ^[0-9]+$ ]]; then
    if [[ "$group" == "unknown" ]]; then
      why="no usable process group (the wrapper had not joined its claude group, or was already gone, when the note was written)"
    else
      why="no process group at all (a note written before the group was recorded)"
    fi
    printf 'ERROR: PR #%s marker %s names a STRANDED wrapper PID %s that has exited, and the note carries %s, so there is no group to ask about and its descendants cannot be shown gone. The marker is KEPT and this stop is INCOMPLETE; inspect by hand: ps -Ao pid=,pgid=,lstart=,command=\n' \
      "$pr" "$marker" "$pid" "$why" >&2
    return 1
  fi
  _own_pr_group_has_members "$group" || group_rc=$?
  if (( group_rc == 0 )); then
    printf 'ERROR: PR #%s marker %s names a STRANDED wrapper PID %s that has exited, but its process group %s STILL HOLDS members -- a stranded session exits without having accounted for that group, so the wrapper being gone proves nothing about it. The marker is KEPT and this stop is INCOMPLETE; inspect: ps -o pid=,pgid=,lstart=,command= -g %s\n' \
      "$pr" "$marker" "$pid" "$group" "$group" >&2
    return 1
  fi
  if (( group_rc == 2 )); then
    printf 'ERROR: PR #%s marker %s names a STRANDED wrapper PID %s that has exited, but the process table could not be read, so its group %s cannot be shown empty. The marker is KEPT and this stop is INCOMPLETE; inspect: ps -o pid=,pgid=,lstart=,command= -g %s\n' \
      "$pr" "$marker" "$pid" "$group" "$group" >&2
    return 1
  fi
  return 0
}

_own_pr_account_for_stranded_note_child() {
  local marker="$1" note="$2" pr token_rc=0 live_token=""
  pr="$(basename "$marker")"
  _own_pr_note_identity "$note" || {
    printf 'ERROR: PR #%s marker %s carries a STRANDED note with no usable claude PID (%s); its child is UNKNOWN and is being treated as alive\n' \
      "$pr" "$marker" "$note" >&2
    return 1
  }
  live_token="$(_own_pr_pid_identity_token "$_CHILD_RECORD_PID")" || token_rc=$?
  (( token_rc == 2 )) && return 1
  # The wrapper pid is gone. For an ORDINARY exit that ends the matter, because
  # the wrapper reaps its claude before exiting -- but a STRANDED note is
  # written for a session that did NOT account for its process group, so here
  # the group has to be observed empty before the session is called over.
  # ``return`` with no argument carries the helper status out unchanged.
  (( token_rc == 1 )) && { _own_pr_stranded_wrapper_is_finished "$pr" "$marker" "$_CHILD_RECORD_PID" "$_CHILD_RECORD_GROUP"; return; }
  local match_rc=0
  _own_pr_identity_matches_record "$live_token" || match_rc=$?
  if (( match_rc == 2 || match_rc == 3 )); then
    # INDETERMINATE (a partial readout of OUR session) and LEGACY (no argv to
    # judge by) are not a mismatch. Both keep the marker, and both say which
    # one it was rather than accusing the pid of being somebody else.
    printf 'ERROR: PR #%s STRANDED claude PID %s is alive but its identity could not be judged (%s; live: %s); it is NOT signalled and marker %s is KEPT -- this stop is INCOMPLETE\n' \
      "$pr" "$_CHILD_RECORD_PID" \
      "$( (( match_rc == 2 )) && printf 'an incomplete readout of the recorded argv' || printf 'a LEGACY note with no launch argv')" \
      "$live_token" "$marker" >&2
    return 1
  fi
  if (( match_rc != 0 )); then
    printf 'ERROR: PR #%s STRANDED claude PID %s is alive but its identity does not match the note (live: %s); it is NOT signalled -- the number may belong to another process now -- and marker %s is KEPT\n' \
      "$pr" "$_CHILD_RECORD_PID" "$live_token" "$marker" >&2
    return 1
  fi
  printf 'ERROR: PR #%s STRANDED claude session wrapper %s is STILL ALIVE after the lifeline was cut; it is NOT signalled, marker %s is KEPT and this stop is INCOMPLETE; inspect it with: ps -o pid=,pgid=,lstart=,command= -p %s\n' \
    "$pr" "$_CHILD_RECORD_PID" "$marker" "$_CHILD_RECORD_PID" >&2
  return 1
}

_child_pid_from_marker() {
  local marker="$1"
  _marker_child_pid=""
  _marker_stranded_note=""
  local cpid="" read_rc=0
  # DIRECT, not ``$( )``: the note is a second answer of the same single read,
  # and a command substitution would discard it with the subshell.
  _own_pr_read_marker "$marker" || read_rc=$?
  cpid="$_MARKER_PID"
  _marker_stranded_note="$_MARKER_NOTE"
  if (( read_rc != 0 )); then
    # UNREADABLE is not ABSENT. Turning a permission or I/O failure into
    # "no child" reported a clean stop while an in-flight ``claude -p
    # /own-pr`` kept running, and deleting the marker destroyed the only
    # record that it had ever existed (review of hstack#1592). The marker
    # is KEPT so the next stop can try again.
    printf 'ERROR: PR #%s marker %s exists but could not be read (rc=%s); its child is UNKNOWN and is being treated as alive\n' \
      "$(basename "$marker")" "$marker" "$read_rc" >&2
    stranded=$((stranded + 1))
    return 1
  fi
  local raw_cpid="$cpid"
  cpid="$(_own_pr_signalable_pid "$cpid")" || cpid=""
  if [[ -z "$cpid" ]]; then
    # An EMPTY or malformed marker is reachable: the writer truncates the
    # file before writing the PID, so a stop landing in that window read a
    # blank marker, deleted it, and left an UNTRACKED child alive while the
    # pidfile was removed and a restart started a second daemon (review
    # round 2 of hstack#1592). Unknown is treated as alive, and the marker
    # is KEPT.
    # The RAW value, for the same reason the pidfile refusal quotes its
    # raw value: the validator returns an empty string on rejection, so
    # printing it told the operator the marker was empty when it actually
    # held something malformed (review of hstack#1592).
    printf 'ERROR: PR #%s marker %s holds %s, which is not a PID; its child is UNKNOWN and is being treated as alive\n' \
      "$(basename "$marker")" "$marker" "${raw_cpid:-<empty>}" >&2
    stranded=$((stranded + 1))
    return 1
  fi
    _marker_child_pid="$cpid"
}


_signal_one_child_marker() {
  local marker="$1"
  local cpid="" note=""
  _child_pid_from_marker "$marker" || return
  cpid="$_marker_child_pid"
  note="$_marker_stranded_note"
  if kill -0 "$cpid" 2>/dev/null; then
    printf 'killing PR #%s child claude session PID %s\n' "$(basename "$marker")" "$cpid"
    kill "$cpid" 2>/dev/null || true
    child_pids+=("$cpid")
    child_labels+=("$(basename "$marker")")
    child_markers+=("$marker")
    # The NOTE travels with the marker. A live supervisor used to make the pass
    # forget an already-present STRANDED note entirely: only the supervisor was
    # queued, and the marker was removed once IT died -- discarding the only
    # handle on a claude group when record creation had failed, and reporting a
    # clean stop over it (round-27 review HIGH on hstack#1633). The marker now
    # goes only once the group the note names is confirmed gone.
    child_notes+=("$note")
    # NOT removed here. The liveness check for this child happens after the
    # SIGKILL pass below, and deleting its marker first meant the NEXT stop
    # saw a dead daemon and no marker, removed the pidfile, and let restart
    # start a daemon beside a survivor. The marker is the record; it goes
    # only once the child is proven dead (review of hstack#1592).
    return
  fi
  # The supervisor is dead. If it left a STRANDED note, the child it names is
  # what the stop is actually for -- and the marker goes only once that group
  # is confirmed gone (round-17 review HIGH on hstack#1633).
  if [[ -n "$note" ]] && ! _own_pr_account_for_stranded_note_child "$marker" "$note"; then
    stranded=$((stranded + 1))
    return
  fi
  # CHECKED, because errexit is off for the whole of this function when it
  # is called as ``cmd_stop || rc=$?``. An undeletable marker used to slip
  # through: the stop removed the pidfile and reported success, restart
  # launched, and the NEW daemon then aborted on the stale marker it found.
  # A marker that will not go is an unfinished stop, not a finished one
  # (review of hstack#1592).
  if ! rm -f "$marker" || [[ -e "$marker" ]]; then
    printf 'ERROR: PR #%s marker %s could not be removed; a later start would trip over it\n' \
      "$(basename "$marker")" "$marker" >&2
    stranded=$((stranded + 1))
  fi
}
