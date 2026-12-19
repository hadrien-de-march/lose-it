# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 13 of 25 (pid-and-status). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# rc=0 alive, rc=1 confirmed ABSENT, rc=2 the probe could not answer.
#
# NOT ``kill -0``: it fails for BOTH ESRCH (gone) and EPERM (alive, not ours),
# and reading EPERM as "gone" is the unsignalable-process false success this
# file exists to avoid. And a ``ps`` that cannot RUN is not evidence of absence
# either -- treating it as such deleted live records and reported a clean stop
# (review of hstack#1633), so it gets its own answer.
_own_pr_pid_is_alive() {
  local pid="$1" out rc=0
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  out="$(ps -p "$pid" -o pid= 2>&1)" || rc=$?
  if (( rc == 0 )); then
    [[ -n "${out//[[:space:]]/}" ]] && return 0
    return 1
  fi
  # ``ps`` exits 1 with NO output for "no such process" -- the one failure that
  # genuinely means absent. Anything else (it could not execute, or it wrote a
  # diagnostic) leaves the question unanswered.
  if (( rc == 1 )) && [[ -z "${out//[[:space:]]/}" ]]; then
    return 1
  fi
  log_err "child-claude: ps could not answer whether PID ${pid} is alive (rc=${rc}): ${out}"
  return 2
}

# ACCOUNT for the claude session behind one record -- $1 is the RECORD PATH.
# Nothing is signalled here, by design (hstack#1633 round 29).
#
# The session is ended by the LIFELINE: its wrapper holds the read end and ends
# the process group of its own un-reaped child the instant the loop's write end
# closes. What this sweep does is check the outcome and say so:
#
#   rc=0 -- the recorded pid is gone (the wrapper exits only after ending and
#           reaping its child, so its absence IS the group's absence) or the pid
#           was reused; the record is retired, checked.
#   rc=1 -- the record could not be turned into an answer, OR the session is
#           still there. A survivor is one that ignored the cut or never held
#           the lifeline, and it is REPORTED, loudly, with its record kept --
#           never raced by name, because a pid is a name that may already belong
#           to another process (the same rule host-janitor-tick.sh states when
#           its own children outlive the cut).
_own_pr_account_for_recorded_child() {
  local pid_file="$1" pr claude_pid rc=0
  pr="$(basename "$pid_file")"
  pr="${pr%%.*}"
  claude_pid="$(_own_pr_child_claude_pid "$pid_file")" || rc=$?
  if (( rc != 0 )); then
    # A record we cannot read names a process we cannot reason about. Keep it
    # (so the next sweep retries) and report failure rather than success.
    return 1
  fi
  [[ -n "$claude_pid" ]] || return 0
  log_err "child-claude: PR #${pr} claude session wrapper PID ${claude_pid} (record ${pid_file}) is STILL ALIVE after the lifeline was cut; it is NOT signalled -- a pid is a name that may already belong to another process -- so the record is KEPT and this stop is INCOMPLETE; inspect it with: ps -o pid=,pgid=,lstart=,command= -p ${claude_pid}"
  return 1
}

# Recorded claude sessions this sweep could NOT account for. Its own global,
# folded into the caller's ``stranded`` so the two mechanisms never disagree
# about the total.
ORPHANED_CLAUDE_STRANDED=0

# Account for every recorded claude whose supervisor marker is ALREADY gone.
#
# The marker passes cannot see these: the marker was swept by the dead-marker
# reaper, or the supervisor was SIGKILLed before one was written. Such a session
# is exactly the spend the switch promises to cut -- and the lifeline cuts it,
# because the wrapper holding it is a child of the loop's process tree and
# holds the read end regardless of what happened to its supervisor. This sweep
# checks that it worked.
_terminate_orphaned_claude_children() {
  local rec pr
  ORPHANED_CLAUDE_STRANDED=0
  if [[ ! -d "$CHILD_CLAUDE_PID_DIR" ]]; then
    # A record directory that is not there is nothing to sweep ONLY if that can
    # be established: an unsearchable one answers the same way, and the sweep would
    # then report a clean stop having looked at nothing (found by the round-34
    # discovery rule).
    _own_pr_dir_is_inspectable "${CHILD_CLAUDE_PID_DIR%/*}" "the child-record directory" || {
      ORPHANED_CLAUDE_STRANDED=1
      return 0
    }
    return 0
  fi
  if ! _own_pr_dir_is_inspectable "$CHILD_CLAUDE_PID_DIR" "recorded claude sessions"; then
    log_err "child-claude: the child-record directory could not be listed, so this sweep saw NO sessions and cannot report a clean stop"
    ORPHANED_CLAUDE_STRANDED=1
    return 0
  fi
  for rec in "$CHILD_CLAUDE_PID_DIR"/*; do
    [[ -e "$rec" || -L "$rec" ]] || continue
    # ``<pr>.<pid>.<nonce>``: several records can name the SAME pr, one
    # per supervisor, and each is swept on its own. Only the leading ``<pr>``
    # is read here, which is why the two later fields may grow without
    # touching this.
    pr="$(basename "$rec")"
    pr="${pr%%.*}"
    # A PR that still HAS a marker was handled by the marker passes.
    if [[ -f "$ACTIVE_DIR/$pr" ]]; then
      continue
    fi
    if ! _own_pr_account_for_recorded_child "$rec"; then
      ORPHANED_CLAUDE_STRANDED=$((ORPHANED_CLAUDE_STRANDED + 1))
    fi
  done
  return 0
}

# Terminate every in-flight child for the KILL-SWITCH path, which has no
# ``cmd_stop`` frame around it.
#
# Built on the same helpers ``cmd_stop`` uses rather than a second
# implementation: the locals below are the frame they append into, so the
# switch and the stop can never drift in what they count as stranded.
TERMINATED_STRANDED_CHILDREN=0
_terminate_active_children() {
  local stranded=0 killed_hard=0
  local child_pids=() child_labels=() child_markers=() child_notes=()
  # THE CUT, first. Every claude session started by this loop holds the read end
  # of the lifeline; ending the holder that owns the write end delivers EOF to
  # all of them at once and each wrapper ends the group of its own un-reaped
  # child. The passes below then account for what is left -- they signal no
  # claude session, they report the ones the lifeline could not reach.
  _own_pr_cut_lifeline
  _own_pr_drop_lifeline_write_end
  _signal_live_children
  _escalate_and_clear_children
  _terminate_orphaned_claude_children
  TERMINATED_STRANDED_CHILDREN=$(( stranded + ORPHANED_CLAUDE_STRANDED ))
  return 0
}

cmd_stop() {
  local __r__stop_without_pidfile='' __r__stop_clear_records='' __r__stop_daemon_process=''
  _stop_without_pidfile
  [[ -z "$__r__stop_without_pidfile" ]] || return "$__r__stop_without_pidfile"
  # EVERY step below is checked explicitly, because this function is invoked as
  # ``cmd_stop || rc=$?`` and bash disables errexit for the whole of a function
  # called in an OR-list. A failing ``cat`` or ``kill`` therefore does NOT abort
  # it: without these checks the function fell through to removing the pidfile
  # and returned success, and ``cmd_restart`` started a second daemon beside a
  # live one -- the race this whole block exists to prevent (review of
  # hstack#1592).
  local pid=""
  _stop_daemon_process
  [[ -z "$__r__stop_daemon_process" ]] || return "$__r__stop_daemon_process"
  # Kill child claude sessions BEFORE clearing markers — otherwise the
  # markers' PIDs are lost and an in-flight ``claude -p /own-pr`` keeps
  # running, the next ``start`` cycle re-spawns a duplicate, and two
  # concurrent claude sessions race on the same PR (review feedback on
  # hstack#492 cycle-1 HIGH).
  # STRANDED means the child is still ALIVE, not that a kill syscall failed.
  # Reading it off the syscall answered the wrong question: ``kill`` succeeds
  # the moment SIGTERM is DELIVERED, so a child that traps it, or handles it
  # slowly, left stranded=0 and this function reported success while an
  # in-flight ``claude -p /own-pr`` kept operating on the PR -- and
  # ``cmd_restart`` then started a second daemon beside it, which is the race
  # this whole block exists to prevent. The recheck could not catch it either,
  # because the first pass removed every marker before the wait, so the second
  # pass had nothing left to look at (round-1 review of hstack#1592).
  #
  # The PIDs are therefore held in a variable across the wait, and liveness is
  # observed directly with ``kill -0`` after SIGKILL.
  local stranded=0 killed_hard=0
  local child_pids=()
  local child_labels=()
  local child_markers=()
  # Parallel to the three above: the STRANDED note of each queued marker, so
  # the clearing pass can refuse to retire a marker whose claude group lives.
  local child_notes=()
  _signal_live_children
  _escalate_and_clear_children
  # A recorded claude can OUTLIVE its supervisor marker (SIGKILLed supervisor,
  # or the marker swept first); the marker passes above are blind to that case
  # by construction (hstack#1633).
  _terminate_orphaned_claude_children
  stranded=$(( stranded + ORPHANED_CLAUDE_STRANDED ))
  # The pidfile is REMOVED LAST, and only when nothing survived. Removing it
  # first meant the FIRST restart refused on the stranded status while a SECOND
  # restart found no pidfile at all, reported "not running", and started a
  # daemon beside the live child -- the very race this block exists to prevent
  # (review of hstack#1592). While a child survives, the pidfile is the record
  # that something is still out there, so it is kept deliberately.
  if (( stranded > 0 )); then
    printf 'ERROR: %d child claude session(s) survived or could not be read — investigate ps -ef | grep claude\n' "$stranded" >&2
    _record_stranded_stop "$stranded child claude session(s) survived or could not be read"
    printf 'stopped PID %s, but children survive\n' "$pid"
    # NOT a warning any more. A surviving child is an in-flight ``claude -p
    # /own-pr``; the caller must decide, and ``restart`` must not start beside
    # it (hstack#1592 review).
    return "$CMD_STOP_STRANDED"
  fi
  _stop_clear_records
  [[ -z "$__r__stop_clear_records" ]] || return "$__r__stop_clear_records"
  printf 'stopped PID %s\n' "$pid"
}

# Read the daemon PID and end that process, recording a stranded stop when either fails
# Split out of cmd_stop for the size cap (#1489) and called in place, so it runs in cmd_stop's scope.
_stop_daemon_process() {
  # The record is written on THIS path too. An unreadable pidfile means a
  # daemon may be running and this stop cannot prove otherwise, which is the
  # definition of stranded -- but it returned 3 without leaving anything
  # behind, so the NEXT start saw an unusable PID, treated it as dead, and
  # launched a second daemon (review of hstack#1592).
  if ! pid="$(_read_daemon_pid)"; then
    _record_stranded_stop "an unreadable or malformed pidfile"
    __r__stop_daemon_process="$CMD_STOP_STRANDED"
    return 0
  fi
  if ! _terminate_daemon_process "$pid"; then
    _record_stranded_stop "daemon PID $pid could not be signalled or survived SIGKILL"
    __r__stop_daemon_process="$CMD_STOP_STRANDED"
    return 0
  fi
  return 0
}


# Clear the stranded record and the pidfile, each verified gone
# Split out of cmd_stop for the size cap (#1489) and called in place, so it runs in cmd_stop's scope.
_stop_clear_records() {
  # A clean stop clears any earlier stranded record: nothing survived this
  # time, so leaving it would wedge every later start on a resolved problem.
  # CHECKED, because a silent failure here reports a clean stop while every
  # later start is refused with nothing explaining why (review of hstack#1592).
  if ! rm -f "$STRANDED_FILE" || [[ -e "$STRANDED_FILE" ]]; then
    printf 'ERROR: could not clear the stranded record %s; later starts will keep refusing until it is removed by hand\n' \
      "$STRANDED_FILE" >&2
    __r__stop_clear_records="$CMD_STOP_STRANDED"
    return 0
  fi
  if ! rm -f "$PIDFILE" || [[ -e "$PIDFILE" ]]; then
    printf 'ERROR: could not remove the pidfile %s; the next start would read a stale PID\n' "$PIDFILE" >&2
    __r__stop_clear_records="$CMD_STOP_PIDFILE_UNREMOVED"
    return 0
  fi
  return 0
}


# No pidfile: still end recorded children, and report stranded ones
# Split out of cmd_stop for the size cap (#1489) and called in place, so it runs in cmd_stop's scope.
_stop_without_pidfile() {
  if [[ ! -f "$PIDFILE" ]]; then
    # No pidfile is the EXPECTED absence, but it is NOT proof that nothing is
    # running: the loop removes its own pidfile on the way out, and a
    # background drive_pr/claude it spawned can outlive it. Returning here
    # reported "not running" over live spend and worktree mutation, without
    # ever consulting the persistent child records (review of hstack#1633).
    # The FULL sweep, not the orphan one. ``_terminate_orphaned_claude_children``
    # deliberately skips a record whose supervisor marker still exists -- a
    # supervisor that is alive owns its own child -- so a surviving background
    # ``drive_pr`` left BOTH itself and its claude untouched while this branch
    # printed "not running" and returned 0 over live spend and worktree
    # mutation (review round 6 of hstack#1633).
    _terminate_active_children
    if (( TERMINATED_STRANDED_CHILDREN > 0 )); then
      printf 'ERROR: no daemon pidfile, but %d recorded child process(es) could not be accounted for — investigate ps -ef | grep claude\n' \
        "$TERMINATED_STRANDED_CHILDREN" >&2
      # The record, so the NEXT start refuses rather than launching beside the
      # survivor. Returning the stranded status without persisting anything
      # left no guard at all on a path that has no pidfile to leave behind.
      _record_stranded_stop "no daemon pidfile, and ${TERMINATED_STRANDED_CHILDREN} recorded child process(es) could not be confirmed dead"
      __r__stop_without_pidfile="$CMD_STOP_STRANDED"
      return 0
    fi
    echo "not running"
    __r__stop_without_pidfile="$CMD_STOP_NOT_RUNNING"
    return 0
  fi
  return 0
}


cmd_restart() {
  local restart_args=()
  if [[ -f "$STATE_DIR/ultramerge" ]]; then
    restart_args+=(--ultramerge)
  fi
  # The status is READ, not discarded. ``cmd_stop || true`` threw away the one
  # signal that says the old daemon is still partly alive, so a failed stop
  # went straight on to start a second one — two claude sessions racing on the
  # same PR, which is the exact failure ``cmd_stop`` kills children to avoid
  # (hstack#1592 review). "not running" is success and proceeds.
  local stop_rc=0
  cmd_stop || stop_rc=$?
  if (( stop_rc != 0 )); then
    printf 'REFUSING to restart: stop did not complete (rc=%s). Resolve the surviving processes or the pidfile above, then run start.\n' "$stop_rc" >&2
    return "$stop_rc"
  fi
  # ``${arr+"${arr[@]}"}``: without the ultramerge state file — the COMMON case —
  # ``restart_args`` is still empty, and bash 3.2 under ``set -u`` treats
  # expanding an empty array as an unbound variable (hstack#1325), so a bare
  # ``"${restart_args[@]}"`` aborts ``restart`` right after ``cmd_stop`` has
  # already killed the daemon. That is this PR's own headline symptom — the
  # daemon not starting under ``/bin/bash`` — one layer below the parse error.
  cmd_start ${restart_args+"${restart_args[@]}"}
}

cmd_status() {
  local stranded_status=0
  # Line 1 is the executor identity. NEVER reorder — operators scan for
  # this prefix to distinguish claude-vs-codex daemons (hstack#484).
  echo "executor: claude"
  printf 'repo: %s\n' "$REPO"
  printf 'state: %s\n' "$STATE_DIR"
  _status_report_stranded
  if [[ -f "$STATE_DIR/ultramerge" ]]; then
    echo 'mode: ULTRAMERGE (HIGH findings deferred via Rule 3 — see own-pr.md)'
  fi
  if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    printf 'status: running PID %s\n' "$(cat "$PIDFILE")"
    echo "active PRs:"
    _status_list_active_prs
    echo "watchset:"
    if [[ -s "$WATCHFILE" ]]; then sed 's/^/  /' "$WATCHFILE"; else echo "  (empty — drives every open PR)"; fi
    echo "peers:"
    _status_list_peers
    echo "last 10 log lines:"
    tail -10 "$LOGFILE" 2>/dev/null | sed 's/^/  /' || echo "  (no log yet)"
  else
    echo "status: not running"
    rm -f "$PIDFILE"
  fi
  return "$stranded_status"
}

# List the peer daemons the registry knows about
# Split out of cmd_status for the size cap (#1489) and called in place, so it runs in cmd_status's scope.
_status_list_peers() {
  # Surface other live daemons sharing this daemon's identity
  # (executor/repo/instance) so an operator catches accidental
  # duplicate launches without grepping the registry by hand. Failures
  # are swallowed — peers block is informational, never the reason
  # cmd_status exits non-zero.
  local _peers_out
  if _peers_out="$(_registry_safe_call list-peers \
        --executor=claude \
        --repo-prefix="${ENV_VAR_PREFIX_LOWER}" \
        --instance="" \
        --exclude-pid="$(cat "$PIDFILE" 2>/dev/null || echo 0)" 2>/dev/null)"; then
    if [[ -n "$_peers_out" ]]; then
      printf '%s\n' "$_peers_out" | sed 's/^/  /'
    else
      echo "  (none)"
    fi
  else
    echo "  (registry unavailable)"
  fi
  return 0
}


# List the active PR markers, flagging unreadable ones
# Split out of cmd_status for the size cap (#1489) and called in place, so it runs in cmd_status's scope.
_status_list_active_prs() {
  if compgen -G "$ACTIVE_DIR/*" >/dev/null; then
    for marker in "$ACTIVE_DIR"/*; do
      if _own_pr_read_marker "$marker"; then
        printf '  #%s (PID %s)%s\n' "$(basename "$marker")" "$_MARKER_PID" "${_MARKER_NOTE:+ $_MARKER_NOTE}"
      else
        # An unreadable marker is an INCOMPLETE answer, not a placeholder:
        # the status exits non-zero and names it (round-16 review MEDIUM).
        printf '  #%s (marker %s could not be read -- status INCOMPLETE)\n' "$(basename "$marker")" "$marker" >&2
        stranded_status=1
      fi
    done
  else
    echo "  (none)"
  fi
  return 0
}
