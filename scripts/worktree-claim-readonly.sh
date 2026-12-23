# shellcheck shell=bash
# Diagnostic scans do not change claims; an owned heartbeat is its own short transaction.
READ_ONLY_WORKTREE_SCAN=0

# Seconds a subcommand that only reads waits for the host mutex to refresh its own slot's heartbeat, before it goes
# on without: a slot reads stale after hours (HEARTBEAT_STALE_MINUTES), so one missed refresh loses nothing.
READ_ONLY_HEARTBEAT_WAIT_SECONDS=10
READ_ONLY_COMMAND=0

_read_only_surveys_unlocked() {
  case "${1:-}" in
    status|list) ;;
    incidents) case "${2:-list}" in list|show) ;; *) return 1 ;; esac ;;
    *) return 1 ;;
  esac
  [[ -z "${HSTACK_WORKTREE_MUTATION_FD+x}" && -z "${HSTACK_WORKTREE_MUTATION_PID+x}" ]]
}

# Read the first line of FILE into the variable named VAR with the shell builtin: no process. An empty file is an
# empty value; returns 1 when FILE cannot be opened or read, after bash printed the cause.
_read_lock_field() {
  local __line=''
  if ! IFS= read -r __line < "$2" && [[ -z "$__line" ]]; then
    [[ -f "$2" && -r "$2" && ! -s "$2" ]] || return 1
  fi
  printf -v "$1" '%s' "$__line"
}

# 0 when the current folder is PATH or below it; `<pool>/claude` does not hold `<pool>/claude-1`.
_cwd_is_inside() {
  [[ -n "$1" ]] && [[ "$PWD" == "$1" || "$PWD" == "${1%/}"/* ]]
}

_auto_heartbeat_touch() {
  local ld="$1" caller_token="$2" rc=0
  if [[ "$READ_ONLY_WORKTREE_SCAN" -ne 1 ]]; then
    touch "$ld/heartbeat"
    return
  fi
  local -a bound=()
  [[ "$READ_ONLY_COMMAND" -ne 1 ]] || bound=("HSTACK_WORKTREE_MUTATION_MAX_WAIT_SECONDS=$READ_ONLY_HEARTBEAT_WAIT_SECONDS")
  env ${bound[@]+"${bound[@]}"} python3 "$_wc_dir/worktree_mutation_lock.py" --exec-bounded 30 \
    "$BASH" "$_wc_entry" heartbeat-owned "$(_slot_from_lock_dir "$ld")" "$caller_token" || rc=$?
  if [[ "$rc" -eq 75 && "$READ_ONLY_COMMAND" -eq 1 ]]; then
    echo "WARNING: worktree-claim: the host mutex stayed busy for ${READ_ONLY_HEARTBEAT_WAIT_SECONDS} s, so the heartbeat of '$ld' was not refreshed; reading on without it." >&2
    return 0
  fi
  return "$rc"
}

cmd_heartbeat_owned() {
  if [[ $# -ne 2 || -z "$1" || -z "$2" || "$1" == */* || "$1" == . || "$1" == .. ]]; then
    echo "ERROR: heartbeat-owned requires a slot name and the original caller credential." >&2
    return 1
  fi
  local ld wt_path token
  ld="$(_lock_dir "$1")"
  [[ -d "$ld" ]] || return 0
  wt_path="$(cat "$ld/worktree_path")" || return 1
  token="$(cat "$ld/token")" || return 1
  # The survey cannot authorize this write: a release/reclaim may have replaced the owner meanwhile.
  if _cwd_is_inside "$wt_path" && [[ "$token" == "$2" ]]; then
    touch "$ld/heartbeat"
  fi
}
