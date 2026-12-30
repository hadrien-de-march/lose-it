#!/usr/bin/env bash
# A room line reaches the Claude Code session it is for: during a turn, while idle, and after a restart.
#
#   room_lines_hook.sh post-tool      PostToolUse: the unread lines join the running turn. .claude/settings.json runs
#                                     this script only when an inbox is newer than the hook's own position, so a tool
#                                     call without news starts neither this script nor python.
#   room_lines_hook.sh session-start  SessionStart: tells the session which room member it is.
#   room_lines_hook.sh wait           Stop and SessionStart, `asyncRewake`: ONE background waiter per session. It
#                                     exits 2 with the lines on stderr, which wakes an idle session. The harness
#                                     starts it, so no session has to; it is no background shell of the session.
#
# The decisions live in hstack.agent_room.session_lines, run by the interpreter of the hstack shim
# ($HSTACK_ROOM_PYTHON overrides it, $HSTACK_ROOM_SHIM the shim, $HSTACK_ROOM_ROOT the rooms root).
# HSTACK_ROOM_LINES_HOOK=off turns every mode off. Any fault leaves the session alone: one stderr line, exit 0.
set -uo pipefail

mode="${1:-}"
root="${HSTACK_ROOM_ROOT:-$HOME/.hstack/agent-room}"
shim="${HSTACK_ROOM_SHIM:-$HOME/.local/bin/hstack}"
session="${CLAUDE_CODE_SESSION_ID:-}"
state="$root/.sessions/$session"
#: Seconds between two looks of the waiter, and how long a running turn or another reader may take a line first.
look="${HSTACK_ROOM_LINES_LOOK_S:-2}"
grace="${HSTACK_ROOM_LINES_GRACE_S:-4}"
#: Seconds before a wake that failed is tried again.
retry="${HSTACK_ROOM_LINES_RETRY_S:-30}"
EXIT_NOTHING=3
EXIT_WAKE=10

leave() { # leave <why>: the session goes on
  printf 'hstack/room-lines: %s: %s\n' "$mode" "$1" >&2
  exit 0
}

find_python() { # the interpreter the shim names now, else 1 and the reason in $fault
  local first=""
  python="${HSTACK_ROOM_PYTHON:-}"
  [ -z "$python" ] || return 0
  [ -r "$shim" ] || { fault="no hstack command at $shim, so no room line can be shown"; return 1; }
  IFS= read -r first < "$shim" || true
  python="${first#\#!}"
  [ -x "$python" ] || { fault="$shim names no interpreter on its first line; set HSTACK_ROOM_PYTHON"; return 1; }
}

lines() { # lines <action> [options]: the decision module, the hook's payload on its stdin
  local action="$1"
  shift
  "$python" -P -m hstack.agent_room.session_lines "$action" "$root" "$session" "$@"
}

wake() { # a waiter lives for days: the build it started from may be pruned by now, so the shim is read again
  find_python || { printf 'hstack/room-lines: %s\n' "$fault" >&2; return 1; }
  lines wake < /dev/null
}

news() { # is an inbox newer than what the hook showed and than what the waiter looked at?
  local inbox
  while IFS= read -r inbox; do
    if [ "$inbox" -nt "$inbox.hook" ] && [ "$inbox" -nt "$inbox.wake" ]; then return 0; fi
  done < "$state.watch"
  return 1
}

pause() { # pause <seconds>, without starting a process: a read that times out on a pipe nobody writes to
  if [ -n "$pipe" ]; then read -r -t "$1" -u 9 _ || true; else sleep "$1"; fi
}

open_pipe() { # a host without named pipes still gets its lines, by a sleep per look, and is told why each costs a process
  pipe="$state.$$.pipe"
  if mkfifo "$pipe" && exec 9<> "$pipe"; then
    rm -f "$pipe" || printf 'hstack/room-lines: %s could not be removed\n' "$pipe" >&2
  else
    printf 'hstack/room-lines: no waiting pipe at %s (cause above); each look starts a sleep instead\n' "$pipe" >&2
    pipe=""
  fi
}

mine() { # does this waiter still serve the session: the process lives, nobody replaced it, a member is bound?
  local owner=""
  kill -0 "$claude" 2>/dev/null || return 1
  [ -f "$state.watch" ] || return 1
  read -r owner _ < "$state.waiter" 2>/dev/null || true
  [ "$owner" = "$$" ]
}

wait_for_lines() {
  local rc=0
  claude="$(lines bind --waiter "$$" --parent "$PPID" --shim "$shim")" || rc=$?
  [ "$rc" -ne "$EXIT_NOTHING" ] || exit 0
  [ "$rc" -eq 0 ] || leave "the session could not be bound to its room member (exit $rc)"
  open_pipe
  while mine; do
    printf '%s %s\n' "$$" "$claude" > "$state.waiter"
    if news; then
      pause "$grace"
      if news; then
        rc=0
        wake || rc=$?
        [ "$rc" -ne "$EXIT_WAKE" ] || exit 2
        [ "$rc" -eq 0 ] || { printf 'hstack/room-lines: wake exited %s\n' "$rc" >&2; pause "$retry"; }
      fi
    fi
    pause "$look"
  done
  exit 0
}

[ "${HSTACK_ROOM_LINES_HOOK:-on}" != off ] || exit 0
[ -n "$session" ] || leave "CLAUDE_CODE_SESSION_ID is not set, so the session is unknown"
[ -d "$root" ] || exit 0 # this host keeps no room
find_python || leave "$fault"
case "$mode" in
  post-tool) lines post-tool || leave "the unread lines could not be shown (exit $?)" ;;
  session-start) lines start --parent "$PPID" || leave "the session could not be bound (exit $?)" ;;
  wait) wait_for_lines ;;
  *) leave "unknown mode; use post-tool, session-start or wait" ;;
esac
