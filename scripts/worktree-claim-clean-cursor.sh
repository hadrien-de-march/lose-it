# shellcheck shell=bash
# worktree-claim helpers: a capped ``clean`` that goes on where the last one stopped. Sourced by worktree-claim-clean.sh.
#
# ``clean --max-seconds=N`` stops between two slots, and the slots come in the order of their lock names. Without a
# cursor each capped sweep looks at the same first ones, and the slots behind them are never freed. ``--cursor=FILE``
# (the hourly reclaim passes both) keeps the name of the next slot in FILE, so the sweep after it starts there.
#
# A cursor also keeps half of the cap for the merged-PR step, which runs after the slots and would otherwise never start
# in a pool whose slots alone take the whole cap. One slot that outlasts the cap still keeps it from starting, because a
# slot is never cut. That step keeps its own place (gc_worktree_report.sh, rotation).

# shellcheck source=worktree-sweep-cursor.sh
source "${BASH_SOURCE[0]%/*}/worktree-sweep-cursor.sh"

# ``--cursor=FILE``; empty: every sweep starts at the first slot.
CLEAN_CURSOR_FILE=""
CLEAN_SLOT_DIRS=()
CLEAN_SLOT_INDEX=0

# ``--max-seconds=N`` or ``--cursor=FILE``, in _clean_parse_args's scope.
_clean_take_limit() {
  case "$1" in
    --max-seconds=*) _clean_take_cap "${1#--max-seconds=}" ;;
    --cursor=*) _clean_take_cursor "${1#--cursor=}" ;;
  esac
}

# ``--cursor=FILE``: an absolute path, else the argument is refused. Runs in _clean_parse_args's scope.
_clean_take_cursor() {
  if [[ "$1" != /?* ]]; then
    echo "ERROR: clean: --cursor takes the absolute path of a file, got '$1'; nothing was surveyed." >&2
    __r__clean_parse_args=1
    return 0
  fi
  CLEAN_CURSOR_FILE="$1"
}

# A cursor names one place in ONE list, so only a top-level sweep of every slot may move it. Returns 1, saying so.
_clean_check_cursor() {
  [[ -n "$CLEAN_CURSOR_FILE" ]] || return 0
  [[ -n "$filter" || "$CLEAN_PER_SLOT_MUTEX" -ne 1 ]] || return 0
  echo "ERROR: clean: --cursor is for a top-level clean of every slot, not for one agent's slots or a clean inside a mutex transaction. Nothing was surveyed." >&2
  return 1
}

# Set CLEAN_SLOT_DIRS: every slot lock, from the cursor on, wrapping round to the first.
_clean_order_slots() {
  CLEAN_SLOT_DIRS=("${LOCK_PREFIX}"-*.lock)
  CLEAN_SLOT_INDEX=0
  [[ -n "$CLEAN_CURSOR_FILE" ]] || return 0
  sweep_cursor_start "$CLEAN_CURSOR_FILE" "${CLEAN_SLOT_DIRS[@]}" \
    || echo "WARNING: clean: cannot read where the last sweep stopped ('$CLEAN_CURSOR_FILE'); this one starts at the first slot." >&2
  CLEAN_SLOT_DIRS=("${CLEAN_SLOT_DIRS[@]:SWEEP_CURSOR_START}" "${CLEAN_SLOT_DIRS[@]:0:SWEEP_CURSOR_START}")
}

# Before a slot is looked at: the next sweep starts at the one after it. A clean that only reports (a dry
# run, or no --auto-safe) moves nothing: the slots it passed are still to be cleaned.
_clean_point_cursor() {
  CLEAN_SLOT_INDEX=$((CLEAN_SLOT_INDEX + 1))
  [[ -n "$CLEAN_CURSOR_FILE" && "$auto_safe" -eq 1 && "$dry_run" -eq 0 ]] || return 0
  sweep_cursor_point "$CLEAN_CURSOR_FILE" "${CLEAN_SLOT_DIRS[CLEAN_SLOT_INDEX % ${#CLEAN_SLOT_DIRS[@]}]}" \
    || echo "WARNING: clean: cannot write where the next sweep starts ('$CLEAN_CURSOR_FILE'); a capped sweep may look at the same slots again." >&2
}
