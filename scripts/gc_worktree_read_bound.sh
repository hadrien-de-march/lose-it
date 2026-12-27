#!/usr/bin/env bash
# Sourced by gc-merged-pr-worktrees.sh: a time limit on every external read of the sweep (hstack#7502).
#
# The sweep reads its deadline only BETWEEN worktrees, so a read that hung inside one held the whole sweep, and any
# lock its caller held. Measured on a shared Mac at load 590 (2026-12-24): one ``git status --untracked-files=all``
# ran 45 minutes and got no CPU at all in a 20 s sample; the same read takes 14 s on that host otherwise.
#
# The functions below stand in for ``git``, ``gh``, ``lsof``, the three python readers and the read of the path
# cursor in every module of the sweep. Each call runs for at most GC_READ_LIMIT_SECONDS under ``with_timeout``
# (ci-heartbeat-bound.sh: its own process group, SIGTERM then SIGKILL), so its children stop with it, and a cut one
# says so on stderr and answers 142, which every caller takes as a failed read, never as an empty answer.
#
# OUTSIDE a worktree that is all: a cut list of the registrations to examine ends the sweep before anything on it is
# examined (exit 3); a cut read of a cursor or an offset is a named problem, and that cursor or offset stays as it is.
#
# INSIDE one (GC_READ_PATH names it) a cut read is also written to GC_READS_CUT_FILE, and that worktree is KEPT:
# ``note_kept`` files it as not-judged, ``dispose`` and the locked step never remove it, and gc_read_scope_end names
# it with each read and its seconds. A FILE, not a variable: most reads run inside a command substitution, and the
# locked step is another process, which inherits the exported path. While the worktree is still being judged
# (GC_READ_JUDGING), its other reads are then not started, so it costs one cut read and not one per question. Once
# its removal has started, each read runs again with the whole limit.
#
# NEVER cut: ``git worktree move`` and ``git worktree remove`` (a move or a delete stopped part way is the damage
# gc_worktree_tombstone.sh exists to prevent), any other ``git worktree`` action but ``list``, and any python program
# that is not one of the readers (the mutation mutex, the event log, the write of the path cursor).
# STDIN: inside a command substitution a command under with_timeout gets an EMPTY stdin, which ``git hash-object``
# and ``python3 -`` would take for their whole input. Both are therefore given it as an argument.
# NOT covered: what the shell itself reads (a directory test, the claim-pid file), since there is no child to stop,
# and the small tools that never walk a worktree (``ps`` on one pid, ``ls``, ``awk`` and ``tr`` on a lock, a list or
# the offset of the default rotation).
#
# The limit: HSTACK_WORKTREE_GC_READ_LIMIT_SECONDS when set, else ``worktrees.gc_read_limit_seconds`` of the main
# checkout's ``.hstack.yaml``, else 120. The reads that find the main checkout come before that file can be read, so
# without the variable they run under 120. No other script sources this file, so none of them changes.

# The locked step inherits the two exported values; every sweep sets its own in gc_read_bound_start.
GC_READ_LIMIT_SECONDS="${GC_READ_LIMIT_SECONDS:-120}"
GC_READS_CUT_FILE="${GC_READS_CUT_FILE:-}"
GC_READ_PATH=""
GC_READ_JUDGING=0
# Five digits at most (gc_recent_activity.py MAX_READ_LIMIT_SECONDS): over a day is no limit any more.
GC_READ_LIMIT_PATTERN='^[1-9][0-9]{0,4}$'
# with_timeout's status for a command it stopped.
GC_READ_CUT_STATUS=142
skipped_not_judged=0
# The tombstones this sweep counted as not judged (gc_tombstone_not_judged).
GC_CUT_TOMBSTONES=()

# 0 having taken the limit from the variable, 1 when it is not set; a malformed value stops the sweep (exit 2).
gc_read_limit_from_variable() {
  [ -n "${HSTACK_WORKTREE_GC_READ_LIMIT_SECONDS+set}" ] || return 1  # set but empty is malformed, not absent
  [[ "$HSTACK_WORKTREE_GC_READ_LIMIT_SECONDS" =~ $GC_READ_LIMIT_PATTERN ]] \
    || die "HSTACK_WORKTREE_GC_READ_LIMIT_SECONDS must be a whole number of seconds from 1 to 99999, got '$HSTACK_WORKTREE_GC_READ_LIMIT_SECONDS'" 2
  GC_READ_LIMIT_SECONDS="$HSTACK_WORKTREE_GC_READ_LIMIT_SECONDS"
}
gc_read_limit_from_variable || :  # not set: 120 until gc_read_bound_start knows the main checkout

# gc_read_bound_start <main checkout>: resolve the limit once per sweep; a malformed value stops the sweep (exit 2).
gc_read_bound_start() {
  local config="$1/.hstack.yaml" value=120 rc=0
  if ! gc_read_limit_from_variable; then
    if [ -e "$config" ]; then
      value="$(python3 "$_self_dir/gc_recent_activity.py" read-limit --config "$config" 2>&1)" || rc=$?
      [ "$rc" -eq 0 ] && [[ "$value" =~ $GC_READ_LIMIT_PATTERN ]] \
        || die "cannot resolve worktrees.gc_read_limit_seconds (rc=$rc): $value; no worktree was examined" 2
    fi
    GC_READ_LIMIT_SECONDS="$value"
  fi
  GC_READS_CUT_FILE="$(scratch_file)"
  export GC_READ_LIMIT_SECONDS GC_READS_CUT_FILE
}

# gc_bounded_read <what> <command...>: run one read under the limit. 142 = cut, or not started because an earlier
# read of the worktree being judged was cut.
gc_bounded_read() {
  local what="$1" rc=0
  shift
  if [ "$GC_READ_JUDGING" -eq 1 ] && [ -s "$GC_READS_CUT_FILE" ]; then
    printf '%s was not started: an earlier read of this worktree was cut\n' "$what" >&2
    return "$GC_READ_CUT_STATUS"
  fi
  # ``env`` finds the program on PATH, never the function of the same name below.
  with_timeout "$GC_READ_LIMIT_SECONDS" env "$@" || rc=$?
  [ "$rc" -ne "$GC_READ_CUT_STATUS" ] || gc_record_cut_read "$what"
  return "$rc"
}

# The line on stderr reaches the caller's own diagnostic; outside a worktree it is the whole record. Inside one, a cut
# that cannot be RECORDED (a full disk) ends the sweep: nothing after it could know that this worktree was not judged.
# ``$$`` is the sweep's own shell in any subshell; in the locked step it is that step's shell, which then gives no
# verdict, so its worktree stays (locked-step-failed).
gc_record_cut_read() {
  local said="$1 passed $GC_READ_LIMIT_SECONDS s and was killed with its children"
  printf '%s\n' "$said" >&2
  [ -n "$GC_READ_PATH" ] || return 0
  printf '%s\n' "$said" >>"$GC_READS_CUT_FILE" && return 0
  printf '%s: could not record in %s that a read of %s was cut; stopping before anything else is removed\n' \
    "$GC_SWEEP_NAME" "$GC_READS_CUT_FILE" "$GC_READ_PATH" >&2
  kill -TERM "$$"
  exit 1
}

# Sets GC_GIT_ACTION to "<subcommand>:<the word after it>" of a git command line, options skipped. A variable, not a
# printed answer: a fork that failed would answer nothing, and a move would then run under the limit.
gc_git_action() {
  local arg skip=0
  GC_GIT_ACTION=""
  for arg in "$@"; do
    if [ "$skip" -eq 1 ]; then skip=0; continue; fi
    case "$arg" in
      -C | -c) skip=1 ;;
      -*) ;;
      *)
        GC_GIT_ACTION="$GC_GIT_ACTION$arg"
        case "$GC_GIT_ACTION" in *:*) return 0 ;; esac
        GC_GIT_ACTION="$arg:" ;;
    esac
  done
}

# ``git hash-object --stdin`` names a tombstone's record: its text goes in as an argument (STDIN above), with a mark
# after it so that a path ending in a newline keeps it.
gc_bounded_digest() {
  local text
  text="$(cat && printf .)" || return 1
  # shellcheck disable=SC2016  # expanded by the inner shell
  gc_bounded_read "git hash-object" bash -c 'set -o pipefail; printf "%s" "$1" | git "${@:2}"' bash "${text%.}" "$@"
}

git() {
  gc_git_action "$@"
  case "$GC_GIT_ACTION" in
    worktree:list) gc_bounded_read "git worktree list" git "$@" ;;
    worktree:*) command git "$@" ;;
    hash-object:*) gc_bounded_digest "$@" ;;
    "") gc_bounded_read "git $*" git "$@" ;;
    *) gc_bounded_read "git ${GC_GIT_ACTION%%:*}" git "$@" ;;
  esac
}

gh() { gc_bounded_read "gh ${1:-}" gh "$@"; }

lsof() { gc_bounded_read lsof lsof "$@"; }

python3() {
  local program="${1:-}" text
  # gc_read_path_cursor's call; gc_replace_path_cursor, the write, has the cursor as a fourth argument.
  if [ "$#" -eq 3 ] && [ "$program" = - ] && [ "$3" = "${GC_ROTATION_HEADER:-}" ]; then
    text="$(cat)" || return 1
    gc_bounded_read "rotation cursor" python3 -c "$text" "$2" "$3"
    return
  fi
  program="${program##*/}"
  case "$program" in
    gc_keep_markers.py | gc_recent_activity.py | worktree_private_size.py)
      gc_bounded_read "$program" python3 "$@" ;;
    *) command python3 "$@" ;;
  esac
}

# Reads are limited, and recorded against <path>, from here to gc_read_scope_end.
gc_read_scope_begin() {
  : >"$GC_READS_CUT_FILE" || die "could not empty $GC_READS_CUT_FILE, the list of cut reads" 3
  GC_WORKTREE_OUTCOME=""
  GC_READ_PATH="$1"
}

# Name a worktree one of whose reads was cut. One left in place is ``not-judged`` and counted once: here when git
# refused it or the locked step gave no verdict, in note_kept otherwise. After a removal, or an outcome that could not
# be confirmed, the cut read is named and nothing is said to be kept.
gc_read_scope_end() {
  local path="$1" cuts
  GC_READ_PATH=""
  [ -s "$GC_READS_CUT_FILE" ] || return 0
  cuts="$(awk 'NR > 1 {printf "; "} {printf "%s", $0}' "$GC_READS_CUT_FILE")"
  case "$GC_WORKTREE_OUTCOME" in
    kept:not-judged) ;;
    refused | failed) skipped_not_judged=$((skipped_not_judged + 1)) ;;
    *)
      warn read-cut "$path" "$cuts; the outcome this sweep reports for it stands"
      return 0 ;;
  esac
  warn not-judged "$path" "not judged: $path: $cuts; it was not removed"
}

# Returns 0, having recorded the keep, when a read of this tombstone was cut, its recovery record and its size
# included: nothing says what it holds, so it stays, and the survey does not ask about it again. Returns 1 otherwise.
gc_tombstone_not_judged() {
  [ -s "${GC_READS_CUT_FILE:-}" ] || return 1
  GC_CUT_TOMBSTONES+=("$1")
  note_kept not-judged "$1" "$2"
  return 0
}

# gc_is_authorized_tombstone's lookup when no worktree is being considered (a sweep past its deadline, the path
# cursor): it gets a scope of its own, so a cut one is named and counted here. 0 then: a tombstone not judged.
gc_scoped_tombstone_lookup() {
  local rc=0
  gc_read_scope_begin "$1"
  gc_tombstone_is_recorded "$1" || rc=$?
  if gc_tombstone_not_judged "$1" tombstone; then rc=0; fi
  gc_read_scope_end "$1"
  return "$rc"
}

# What gc_consider_unless_capped calls: the driver's consider_worktree with its reads under the limit.
consider() {
  gc_read_scope_begin "$1"
  GC_READ_JUDGING=1
  consider_worktree "$@"
  GC_READ_JUDGING=0
  gc_read_scope_end "$1"
}

gc_read_bound_json() {
  printf '"not_judged":%d,"read_limit_seconds":%d,' "$skipped_not_judged" "$GC_READ_LIMIT_SECONDS"
}

gc_read_bound_log() {
  log "not judged (a read passed the $GC_READ_LIMIT_SECONDS s limit and was cut; left in place): $skipped_not_judged"
}
