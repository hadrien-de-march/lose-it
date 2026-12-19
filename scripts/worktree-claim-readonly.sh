# shellcheck shell=bash
# Diagnostic scans do not change claims; an owned heartbeat is its own short transaction.
READ_ONLY_WORKTREE_SCAN=0

_read_only_surveys_unlocked() {
  case "${1:-}" in status|list) ;; *) return 1 ;; esac
  [[ -z "${HSTACK_WORKTREE_MUTATION_FD+x}" && -z "${HSTACK_WORKTREE_MUTATION_PID+x}" ]]
}

_auto_heartbeat_touch() {
  local ld="$1" caller_token="$2"
  if [[ "$READ_ONLY_WORKTREE_SCAN" -eq 1 ]]; then
    python3 "$_wc_dir/worktree_mutation_lock.py" --exec-bounded 30 \
      "$BASH" "$_wc_entry" heartbeat-owned "$(_slot_from_lock_dir "$ld")" "$caller_token"
  else
    touch "$ld/heartbeat"
  fi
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
  if [[ -n "$wt_path" && "$PWD" == "$wt_path"* && "$token" == "$2" ]]; then
    touch "$ld/heartbeat"
  fi
}
