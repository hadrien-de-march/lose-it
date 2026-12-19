# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 8 of 25 (child-markers-and-keepalive). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# SIGTERM every live child session recorded in $ACTIVE_DIR, recording each
# one so the escalation pass can recheck it.
#
# Reads and writes cmd_stop's ``stranded``, ``child_pids``, ``child_labels``
# and ``child_markers`` through bash's dynamic scope, which is how the two
# passes shared them before they were separate functions.
# SIGTERM the child recorded in ONE marker, or diagnose why it cannot be.
#
# Extracted so the marker loop reads as the three decisions it makes rather
# than as one 37-line block (review of hstack#1592). Reads and writes
# cmd_stop's counters and arrays through bash's dynamic scope, exactly as the
# inline body did.
# The signalable PID a marker holds, printed on stdout.
#
# Returns non-zero when the marker cannot be read or holds something that is
# not a PID -- both of which mean the child is UNKNOWN, so both increment
# ``stranded`` and neither removes the marker. Split from the signalling
# itself so each function answers one question (review of hstack#1592).
# The signalable PID a marker holds, published in ``_marker_child_pid``.
#
# Returns non-zero when the marker cannot be read or holds something that is
# not a PID -- both of which mean the child is UNKNOWN, so both increment
# ``stranded`` and neither removes the marker. Split from the signalling so
# each function answers one question (review of hstack#1592).
#
# The answer comes back through a VARIABLE, not stdout: ``$( )`` would run
# this in a subshell and discard the ``stranded`` increments with it. The
# suite caught exactly that on the first attempt at this split.
# The supervisor pid a marker records: its FIRST line. A marker may carry a
# second ``STRANDED ...`` line (see _own_pr_mark_stranded), and every reader
# that took the WHOLE file as the pid rejected such a marker as malformed --
# the poll loop then swept it and launched a second writer for a PR whose
# first child nobody could end (round-14 review HIGH on hstack#1633).
# rc=1 and the failure LOGGED (path + error) when the marker cannot be read:
# an unreadable marker is not an empty one. Reading it as "no pid" let the poll
# sweep and ``drive_pr`` delete a marker that may still protect a live child
# (round-15 review HIGH on hstack#1633).
# What the supervisor a marker names is doing, from the first line a checked
# read already produced ($1 marker path, $2 that raw first line). THREE answers:
#
#   rc=0 ALIVE            -- a writer is on this PR; do not start another.
#   rc=1 GONE             -- proven absent; the marker may be retired.
#   rc=2 INDETERMINATE    -- the line is empty or is not a pid (a crash-truncated
#                            or corrupt marker), or the liveness probe could not
#                            answer. The marker is KEPT and nothing is launched.
#
# Only a NONEMPTY line that parsed as a pid used to trigger the protective skip,
# so a truncated marker fell through to ``rm -f`` and a second writer launched
# beside a session that was still running (agent-review HIGH on hstack#1633
# round 31).
_own_pr_marker_pid_state() {
  local marker="$1" raw="$2" pid="" alive_rc=0
  if [[ -z "${raw//[[:space:]]/}" ]]; then
    log_err "marker ${marker} is readable but its first line is EMPTY, which is what a crash-truncated write leaves; it may still protect a live session, so it is KEPT and no writer is launched"
    return 2
  fi
  pid="$(_own_pr_signalable_pid "$raw")" || pid=""
  if [[ -z "$pid" ]]; then
    log_err "marker ${marker} is readable but its first line '${raw}' is not a PID; it may still protect a live session, so it is KEPT and no writer is launched"
    return 2
  fi
  _own_pr_pid_is_alive "$pid" || alive_rc=$?
  (( alive_rc == 0 )) && return 0
  (( alive_rc == 1 )) && return 1
  log_err "marker ${marker}: could not determine whether supervisor PID ${pid} is alive; the marker is KEPT and no writer is launched"
  return 2
}

_own_pr_marker_pid() {
  _own_pr_read_marker "$1" || return 1
  printf '%s\n' "$_MARKER_PID"
}

# ONE checked read of marker $1 into ``_MARKER_PID`` (its first line) and
# ``_MARKER_NOTE`` (its ``STRANDED ...`` line, or empty); rc=1 with the failure
# LOGGED when it cannot be read. Every reader takes BOTH from this one read: a
# second, unchecked read between "note" and "pid" let a marker that became
# unreadable in between read as "no pid" and be removed (round-16 review HIGH
# on hstack#1633).
_MARKER_PID=""
_MARKER_NOTE=""
_own_pr_read_marker() {
  local raw="" rest="" rc=0
  _MARKER_PID=""
  _MARKER_NOTE=""
  raw="$(cat "$1" 2>&1)" || rc=$?
  if (( rc != 0 )); then
    log_err "marker ${1} exists but could not be read (rc=${rc}: ${raw:-no diagnostic})"
    return 1
  fi
  _MARKER_PID="${raw%%$'\n'*}"
  rest="${raw#*$'\n'}"
  [[ "$rest" == "$raw" ]] && return 0
  # ``|| true`` over the whole extraction turned a grep that could not RUN
  # into "no note", so a stranded marker read as ordinary state and the poll
  # loop could launch a second writer (round-17 review MEDIUM on hstack#1633).
  # grep's rc is now classified: 0 match, 1 no match (the only clean "no
  # note"), anything else is a failure that fails CLOSED like an unreadable
  # marker. The bash-only line split above replaces the ``sed`` whose failure
  # this same pipeline also swallowed.
  _MARKER_NOTE="$(grep '^STRANDED ' <<<"$rest")" || rc=$?
  if (( rc > 1 )); then
    log_err "marker ${1} could not be parsed for a STRANDED note (grep rc=${rc}: ${_MARKER_NOTE:-no diagnostic}); treating it as unreadable"
    _MARKER_PID=""
    _MARKER_NOTE=""
    return 1
  fi
  (( rc == 1 )) && _MARKER_NOTE=""
  return 0
}

# The ``STRANDED ...`` note of a marker (rc=0, possibly empty), or rc=1 with
# the failure LOGGED when the marker cannot be read -- "readable, no note" and
# "unreadable" are different answers, and only the first may be acted on as
# "nothing is stranded here" (round-15 review HIGH on hstack#1633).
_own_pr_marker_stranded_note() {
  _own_pr_read_marker "$1" || return 1
  printf '%s\n' "$_MARKER_NOTE"
}

# Append the STRANDED note to marker $1 for claude pid $2 (record $3): the
# marker stays, so the poll loop keeps treating the PR as actively written and
# refuses to launch a second writer, and says WHY when asked.
# The note carries the child's IDENTITY (start instant + launch argv) after
# the human-readable head, TAB-separated, because the record it points at may
# not exist: when record creation failed, the note is the only handle a later
# stop has, and a pid alone is not an identity (round-17 review HIGH on
# hstack#1633). ``_own_pr_note_identity`` parses it back.
# The process group the wrapper $1 is a MEMBER of, when that group is provably
# its own claude child's rather than this daemon's. rc=1 when it is not
# knowable, which is NOT the same as "there is no group" (see the caller).
#
# The wrapper does not LEAD its group: the child execs claude as a group leader
# and the wrapper then JOINS it, so the group id is the CHILD's pid -- a number
# the shell never sees. Until that join, a background child sits in the
# launching shell's own group, so a pgid equal to this daemon's says only that
# the join has not happened (or failed) and identifies nothing about claude.
_own_pr_wrapper_group_id() {
  local pid="$1" pgid="" own="" rc=0
  pgid="$(LC_ALL=C ps -o pgid= -p "$pid" 2>/dev/null)" || rc=$?
  pgid="${pgid//[[:space:]]/}"
  (( rc != 0 )) && return 1
  [[ "$pgid" =~ ^[0-9]+$ ]] || return 1
  own="$(LC_ALL=C ps -o pgid= -p $$ 2>/dev/null)" || return 1
  own="${own//[[:space:]]/}"
  [[ "$own" =~ ^[0-9]+$ ]] || return 1
  [[ "$pgid" == "$own" ]] && return 1
  printf '%s\n' "$pgid"
}

_own_pr_mark_stranded() {
  local marker="$1" claude_pid="$2" record="$3" token="${4:-}" argv="${5:-}" err="" group=""
  # Read WHILE the session is still there: once the wrapper is gone the group it
  # joined can no longer be asked for, and the group is the only handle on
  # descendants that outlive it (agent-review HIGH on hstack#1633). ``unknown``
  # is written explicitly rather than omitted, so a later reader can tell a note
  # that could not establish the group from one written before this field
  # existed -- both keep the marker, and each says which it was.
  group="$(_own_pr_wrapper_group_id "$claude_pid")" || group="unknown"
  if ! err="$(printf 'STRANDED claude_pid=%s record=%s since=%s group=%s\t%s\t%s\n' "$claude_pid" "$record" "$(date -u +%FT%TZ)" "$group" "$token" "$argv" 2>&1 >>"$marker")"; then
    log_err "drive_pr: could not write the STRANDED note into ${marker}: ${err:-no diagnostic}; the next poll may not see this PR as stranded"
    return 1
  fi
  return 0
}

# Keep the PR-writer lease for PR $1 (token $2) heartbeating from a DETACHED
# loop for as long as the stranded session $3 is still there. A stranded child
# still holds the checkout, so the cross-worktree exclusion must outlive the
# supervisor that could not end it; releasing it let the next poll (or a peer
# daemon) launch a second writer onto a PR still being mutated (round-14 review
# HIGH on hstack#1633). The lease then expires by its own TTL once the session
# is gone and this loop stops beating.
#
# "Still there" is an IDENTITY, not a process group and not a bare pid (round-27
# and round-28 review HIGHs). The pid is the resident wrapper's; it is watched
# through the same start-instant + launch-argv identity every other reader uses,
# so a recycled number stops the keep-alive instead of renewing this PR's lease
# for ever from whatever now holds it. When the identity stops matching -- or
# cannot be read -- the loop says so and STOPS renewing, and the lease expires
# by its TTL, which is the correct outcome and not a failure.
#
# The loop does NOT stop on a transient heartbeat failure -- one ``|| exit``
# abandoned the lease on the first hiccup, it then expired while the child
# lived, and a peer could acquire the PR (round-15 review HIGH). It stops when
# the session is gone, when its identity no longer matches, or when the lease is
# AUTHORITATIVELY not ours (see _own_pr_stranded_heartbeat_once). Its stderr
# goes to the daemon log, never to /dev/null.
# Args: $1 pr, $2 lease token, $3 the session pid, $4 its start instant,
# $5 its launch argv.
# The first thing every detached keep-alive does: say it is RUNNING, then run
# its loop ($4..).
#
# Readiness deliberately means "this child is executing", not "a heartbeat has
# landed". By the time this line runs, the subshell forked, its stderr
# redirection succeeded and this function resolved -- which is precisely the
# failure the launcher used to report success through ("if startup or log
# redirection fails, the child exits immediately while the caller reports that
# the lease is being kept alive"). The other way a child dies early -- an
# unusable sleep interval under 'set -e' -- is refused BEFORE the fork by
# ``_own_pr_lease_heartbeat_interval``, so between them nothing that exits early
# is reported as a live keep-alive.
#
# It deliberately does NOT beat first. That would be a stronger signal, and it
# would also add a heartbeat to every keep-alive, moving counts that several
# tests pin as a proxy for loop passes. A guard whose introduction requires
# re-tuning the bounds it protects is the wrong shape; and a lease that has
# stopped being ours is already reported, loudly, by the loop itself.
_own_pr_lease_keepalive_child() {
  local ready="$1" pr="$2" token="$3"
  shift 3
  _OWN_PR_KEEPALIVE_SIGNALLED=0
  _OWN_PR_KEEPALIVE_READY="$ready"
  "$@"
}

# Wait for $1 to appear, or for the child $2 to die first. rc=0 the keep-alive
# is proven beating, rc=1 it is not -- and the caller must then say so rather
# than report a lease it does not have.
_own_pr_wait_for_ready() {
  local ready="$1" child="$2" subject="$3" polls=0
  # The bound is a POLL COUNT, not seconds: comparing a number of polls against
  # a bound expressed in seconds is how a "30s" wait quietly becomes a 6s one.
  # 150 x 0.2s = 30s, generous rather than tuned -- the child only has to fork,
  # redirect and make one heartbeat call.
  #
  # Read HERE rather than from a top-level constant so this function depends on
  # nothing but its arguments: a caller that sources only the functions it needs
  # would otherwise hit "unbound variable" under 'set -u' at exactly the moment
  # a keep-alive was meant to start.
  local limit="${OWN_PR_LEASE_READY_POLLS:-150}"
  local gap="${OWN_PR_LEASE_READY_POLL:-0.2}"
  # VALIDATED before it reaches arithmetic. An override that is not a positive
  # whole number aborted the daemon inside (( )) at the very moment a keep-alive
  # was starting, instead of producing the refusal this function exists for
  # (agent-review MEDIUM on hstack#1633 round 36) -- the same defect the
  # heartbeat interval had, at the knob introduced to fix it.
  if [[ ! "$limit" =~ ^[0-9]+$ ]] || (( 10#$limit < 1 )); then
    log_err "${subject}: OWN_PR_LEASE_READY_POLLS='${limit}' is not a positive whole number of polls; falling back to 150"
    limit=150
  fi
  # NORMALISED, not merely validated through ``10#`` once. The check above
  # spelled base ten and the bound below did not, so ``08`` passed validation
  # and then made every ``(( polls >= limit ))`` error out and take its false
  # branch -- and this wait loops for ever instead of timing out on a child
  # that never reports itself running (agent-review HIGH on hstack#1633
  # round 44).
  limit=$(( 10#$limit ))
  if [[ ! "$gap" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    log_err "${subject}: OWN_PR_LEASE_READY_POLL='${gap}' is not a number of seconds; falling back to 0.2"
    gap="0.2"
  fi
  while :; do
    [[ -f "$ready" ]] && return 0
    # A dead child with no readiness file is the failure this wait exists for.
    # Checked AFTER the file so a child that signalled and exited in the same
    # instant still counts as ready.
    if ! kill -0 "$child" 2>/dev/null; then
      [[ -f "$ready" ]] && return 0
      log_err "${subject} (PID ${child}) exited before it started running"
      return 1
    fi
    if (( polls >= limit )); then
      log_err "${subject} (PID ${child}) did not report itself running within ${limit} polls of ${gap}s"
      return 1
    fi
    sleep "$gap"
    polls=$(( polls + 1 ))
  done
}

# Say, once, that this keep-alive is running. ``_OWN_PR_KEEPALIVE_SIGNALLED``
# is the loop's own bookkeeping: the loops call this on every pass because the
# first pass is the only one that can be the first, and re-creating the file
# each time would be a write per heartbeat for no reader.
# $2 is the STATE this keep-alive is reporting, and it defaults to the healthy
# one. ``unaccounted`` says "I am running and beating, and what I am holding is
# an artifact I cannot vouch for": the launcher must KEEP me and still report
# the session as failed. Reporting that by staying silent instead made
# ``_own_pr_keepalive_confirm`` time out and KILL this keeper, so the lease
# expired by TTL and a peer writer could take the checkout -- the outcome the
# keeper exists to prevent, produced by the code meant to preserve it
# (agent-review HIGH on hstack#1633 round 39). Silence cannot be a message to a
# reader whose only failure mode is silence.
_own_pr_keepalive_signal_ready() {
  local ready="${1:-}" state="${2:-holding}"
  # An empty path means this loop was not started by a launcher that wants a
  # readiness signal -- a direct call, or a caller that predates it. Nothing to
  # tell, and NOT an error: under 'set -euo pipefail' an unbound read here would
  # kill the very keep-alive this round exists to keep running.
  [ -n "$ready" ] || return 0
  if (( ${_OWN_PR_KEEPALIVE_SIGNALLED:-0} )); then
    return 0
  fi
  # The diagnostic is KEPT and the failure is REPORTED. Discarding both, then
  # returning success, left a child that could not signal readiness running
  # untracked while its launcher timed out and could start a fallback keep-alive
  # beside it (agent-review MEDIUM on hstack#1633 round 39).
  local _ready_err=""
  # The GROUP is what gets 2>&1: writing ``$(: >"$ready" 2>&1)`` sends stderr
  # into the file as well, capturing nothing (shellcheck SC2328).
  _ready_err="$( { printf '%s\n' "$state" >"$ready"; } 2>&1 )" || {
    # REMOVE what the failed write left. The redirection truncates the file
    # before ``printf`` can fail, so a failure leaves an EMPTY readiness file --
    # and the launcher's wait answers on the file EXISTING. Leaving it there
    # signals readiness on behalf of a child that is about to exit
    # (agent-review HIGH on hstack#1633 round 40).
    rm -f "$ready" 2>/dev/null || true
    log_err "drive_pr: a lease keep-alive could not write its readiness file ${ready} (${_ready_err:-no diagnostic}); the partial file is removed and it is reporting failure so the child exits rather than running untracked"
    return 1
  }
  # Set only AFTER the write succeeds, so a failed attempt does not suppress a
  # later one through the already-signalled guard above.
  _OWN_PR_KEEPALIVE_SIGNALLED=1
  return 0
}

# Everything both launchers must do BEFORE forking a keep-alive: refuse an
# unusable heartbeat interval, and reserve a path the child will create to say
# it is running. Sets ``_KEEPALIVE_INTERVAL`` and ``_KEEPALIVE_READY``; rc=1
# with $2 naming what will go unguarded.
#
# One definition because the two launchers must not drift on what "started"
# means -- and inlining it put one of them over the 30-line limit.
# Clear a readiness path, KEEPING the reason it could not be cleared.
#
# The verdict stays ABSENCE rather than rm's status -- a caller that races us
# to remove the path is a success here, not an error, and that is why the
# checks below test `-e`. What `2>/dev/null` threw away was the only text that
# tells a permissions denial from an I/O error or a read-only filesystem, so
# the refusals could name the path and the consequence but never the CAUSE,
# leaving an operator with one sentence for three different remedies
# (agent-review MEDIUM on hstack#1633 round 45).
#
# Both readiness paths clear through here, so neither can drift back to a
# silent `rm`. Sets `_OWN_PR_READY_RM_ERR` to rm's output, flattened to one
# line, empty when it said nothing.
_own_pr_clear_readiness_path() {
  local path="$1" err=""
  err="$(rm -f "$path" 2>&1)" || true
  _OWN_PR_READY_RM_ERR="$(printf '%s' "$err" | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
  [[ -e "$path" ]] && return 1
  return 0
}

_own_pr_keepalive_prepare() {
  local pr="$1" _consequence="$2"
  _KEEPALIVE_INTERVAL=""
  _KEEPALIVE_READY=""
  _KEEPALIVE_INTERVAL="$(_own_pr_lease_heartbeat_interval)" || {
    log_err "drive_pr: PR #${pr} holds a writer lease token but the heartbeat interval is unusable; the lease is NOT being kept alive and will expire ${_consequence}"
    return 1
  }
  local _mk_err=""
  _mk_err="$(mktemp 2>&1)" || {
    log_err "drive_pr: PR #${pr} could not create the keep-alive readiness file (${_mk_err:-no diagnostic}); the lease is NOT being kept alive ${_consequence}"
    return 1
  }
  _KEEPALIVE_READY="$_mk_err"
  # Reserved, not held: the CHILD creates it, and its existence is the signal.
  # So it must be GONE before the fork. ``mktemp`` created it, and an unlink
  # that failed would leave the wait satisfied on its first look -- reporting a
  # keep-alive running whether or not one ever started, which is the whole
  # failure this handshake exists to catch (agent-review MEDIUM on hstack#1633
  # round 35).
  #
  # Checked by ABSENCE rather than by rm's status: what matters is the state of
  # the path, and a caller that races us to remove it is a success here, not an
  # error.
  if ! _own_pr_clear_readiness_path "$_KEEPALIVE_READY"; then
    log_err "drive_pr: PR #${pr} could not clear the keep-alive readiness path ${_KEEPALIVE_READY} (rm said: ${_OWN_PR_READY_RM_ERR:-<no output>}); refusing to fork a guard whose readiness could not be told apart from a stale file. The lease is NOT being kept alive ${_consequence}"
    _KEEPALIVE_READY=""
    return 1
  fi
  return 0
}
