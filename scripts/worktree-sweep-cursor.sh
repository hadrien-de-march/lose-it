# shellcheck shell=bash
# Where a sweep of worktrees goes on after one that ran out of time. Sourced by worktree-claim-clean-cursor.sh and
# gc_worktree_salvage_bound.sh; bash 3.2.
#
# The cursor file holds one name: the item the next sweep starts at. A sweep writes it BEFORE it looks at an item, naming
# the one after it. So a sweep that is stopped inside an item goes on after it: one item that hangs never keeps the items
# behind it from being looked at, and gets its own turn again once the others had theirs. The name is a place in the
# list, not a fact about the item, so its age does not matter.

# sweep_cursor_start <file> <name>...: sets SWEEP_CURSOR_START, the index of the name the file holds. That item is gone:
# the smallest name after it in the shell's own order, wherever it stands in the list, else 0. No file is 0. Returns 1
# when the file cannot be read.
sweep_cursor_start() {
  local file="$1" want name i=0 after=0 least=""
  shift
  SWEEP_CURSOR_START=0
  [ -e "$file" ] || return 0
  want="$(cat "$file")" || return 1
  [ -n "$want" ] || return 0
  for name in "$@"; do
    if [ "$name" = "$want" ]; then SWEEP_CURSOR_START="$i"; return 0; fi
    if [[ "$name" > "$want" && ( -z "$least" || "$name" < "$least" ) ]]; then after="$i" least="$name"; fi
    i=$((i + 1))
  done
  # shellcheck disable=SC2034  # read by the sweep
  SWEEP_CURSOR_START="$after"
}

# sweep_cursor_point <file> <name>: the next sweep starts at <name>. Replaced whole, so a reader never sees half a name.
# A folder is refused: ``mv`` would put the file inside it and say that it went well.
sweep_cursor_point() {
  if [ -d "$1" ]; then printf 'the cursor %s is a folder, not a file\n' "$1" >&2; return 1; fi
  mkdir -p "$(dirname "$1")" && printf '%s\n' "$2" >"$1.$$.tmp" && mv -f "$1.$$.tmp" "$1"
}
