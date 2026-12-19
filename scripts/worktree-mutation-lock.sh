#!/usr/bin/env bash
# Sourced at canonical mutation entry points, before inspecting mutable state.
_worktree_mutation_start() {
  local helper_dir
  helper_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)" || return 1
  if [[ -z "${HSTACK_WORKTREE_MUTATION_FD+x}" && -z "${HSTACK_WORKTREE_MUTATION_PID+x}" ]]; then
    exec python3 "$helper_dir/worktree_mutation_lock.py" --exec "$BASH" "$0" "$@"
  fi
  python3 "$helper_dir/worktree_mutation_lock.py" --verify "$$"
}
