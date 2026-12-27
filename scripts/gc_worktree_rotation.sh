#!/usr/bin/env bash
# Sourced by gc-merged-pr-worktrees.sh: the sweep loop over the worktree list, and the ``--rotation-state FILE``
# cursor that rotates where a capped sweep starts.
#
# WHY (measured 2026-12-07 on a consumer host): a sweep capped by ``--deadline-epoch`` decided ~25 of 115 worktrees
# per run, ALWAYS the same first ones, because ``git worktree list`` is sorted by path and every sweep started at
# its head. Those trees were kept (no PR) on every run while merged trees further down the list were never reached:
# 0 reaped in 7 of 8 runs while the host sat under its disk floor.
#
# With ``--rotation-state FILE`` the sweep examines the worktrees in byte order of their path (LC_ALL=C), starting
# at the first path AFTER the cursor FILE holds (the last worktree the previous sweep examined) and wrapping round
# to the first. A path compare, never an index, so a worktree removed or added between sweeps does not shift the
# cursor. N worktrees with at least k examined per sweep are all decided within ceil(N / k) sweeps.
#
# Only the ORDER changes: every worktree still goes through ``consider`` and its keep rules (an operator lock,
# a keep marker, a claim, a live process, uncommitted work, an OPEN PR), so no rule moves with the order.
# The driver selects the default offset mode when no path cursor is requested.
#
# The cursor is written under --apply only (a dry run reads it, so it shows what the next real sweep examines),
# to a temp file beside FILE renamed over it. FILE holds one header line, then the path NUL-terminated (a path may
# hold a newline). An unreadable or malformed FILE is a problem: the sweep is INCOMPLETE, naming FILE, and starts
# from the first path; its end writes a valid cursor. A FILE whose read was CUT (gc_worktree_read_bound.sh) is the
# same problem, but it is left as it is: it may well be valid, and the first paths would take its place on every
# overloaded run. A cursor that cannot be written is a problem too.

GC_ROTATION_STATE=""
GC_ROTATION_HEADER="gc-merged-pr-worktrees rotation-state v1"
GC_ROTATION_FROM=""
GC_ROTATION_LAST=""
GC_ROTATION_CUT=0

gc_set_rotation_state() {
  [ -n "$1" ] || die "--rotation-state needs a file path" 2
  GC_ROTATION_STATE="$1"
}

# Set GC_ROTATION_FROM to the cursor FILE holds; empty when FILE is absent. A malformed FILE is a problem.
gc_rotation_read() {
  local reading rc=0 next="a sweep under --apply rewrites it"
  GC_ROTATION_FROM=""
  reading="$(gc_read_path_cursor 2>&1)" || rc=$?
  # The sentinel preserves trailing newlines in the path across command substitution. The reader prints it even when
  # FILE is absent, so an answer without it is no answer.
  if [ "$rc" -eq 0 ] && [ "${reading%.}" != "$reading" ]; then
    GC_ROTATION_FROM="${reading%.}"
    return 0
  fi
  if [ "$rc" -eq "${GC_READ_CUT_STATUS:-142}" ]; then
    GC_ROTATION_CUT=1
    next="the cursor is left as it is"
  fi
  warn rotation-state-unreadable "$GC_ROTATION_STATE" \
    "${reading:-the cursor reader answered nothing (status $rc)}; this sweep starts from the first worktree path; $next"
}

gc_read_path_cursor() {
  python3 - "$GC_ROTATION_STATE" "$GC_ROTATION_HEADER" <<'PY_READ'
import os
import sys

path, header = sys.argv[1:]
try:
    file = open(path, "rb")
except FileNotFoundError as error:
    if os.path.islink(path):
        sys.exit(f"open cursor: {error}")
    print(".", end="")
    sys.exit(0)
except OSError as error:
    sys.exit(f"open cursor: {error}")
try:
    with file:
        expected = os.fsencode(header) + b"\n"
        actual = file.read(len(expected))
        record = file.read() if actual == expected else b""
except OSError as error:
    sys.exit(f"read cursor: {error}")
cursor, terminal, extra = record.partition(b"\0")
if not cursor or not terminal or extra:
    sys.exit(f"validate cursor: {path!r} is not a valid {header!r} record")
sys.stdout.buffer.write(cursor + b".")
PY_READ
}

# Print the indices of GC_PATHS in the order the sweep examines them: byte order of the path, the paths after the
# cursor first, then the rest (the wrap). Insertion sort: bash 3.2 has no associative arrays, and N is ~100s.
gc_rotation_order() {
  local LC_ALL=C i j k
  local -a idx=()
  for ((i = 0; i < ${#GC_PATHS[@]}; i++)); do
    j=${#idx[@]}
    while ((j > 0)) && [[ "${GC_PATHS[${idx[j - 1]}]}" > "${GC_PATHS[i]}" ]]; do
      idx[j]=${idx[j - 1]}
      j=$((j - 1))
    done
    idx[j]=$i
  done
  for k in "${idx[@]+"${idx[@]}"}"; do [[ "${GC_PATHS[k]}" > "$GC_ROTATION_FROM" ]] && printf '%s\n' "$k"; done
  for k in "${idx[@]+"${idx[@]}"}"; do [[ "${GC_PATHS[k]}" > "$GC_ROTATION_FROM" ]] || printf '%s\n' "$k"; done
  return 0
}

# Write the last examined path to FILE atomically (under --apply, only when a worktree was examined, and never over a
# cursor whose read was cut). os.replace,
# not ``mv``: ``mv`` onto a DIRECTORY at FILE moves the temp file inside it and succeeds, so the cursor would never be
# installed and no problem named; a rename onto a directory is refused, and that refusal is the named problem below.
gc_path_cursor_save() {
  local problem
  [ -n "$GC_ROTATION_STATE" ] && [ "$APPLY" -eq 1 ] && [ -n "$GC_ROTATION_LAST" ] || return 0
  [ "$GC_ROTATION_CUT" -eq 0 ] || return 0
  if problem="$(gc_replace_path_cursor 2>&1)"; then return 0; fi
  warn rotation-state-unwritable "$GC_ROTATION_STATE" \
    "$problem; the next sweep may examine the same worktrees again"
}

gc_replace_path_cursor() {
  python3 - "$GC_ROTATION_STATE" "$GC_ROTATION_HEADER" "$GC_ROTATION_LAST" <<'PY_SAVE'
import os
import sys
import tempfile

target, header, cursor = sys.argv[1:]
directory = os.path.dirname(target) or "."
temporary = None
try:
    operation = "create cursor directory"
    os.makedirs(directory, exist_ok=True)
    operation = "stage cursor"
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".gc-rotation.", delete=False) as file:
        temporary = file.name
        operation = "write staged cursor"
        file.write(os.fsencode(header) + b"\n" + os.fsencode(cursor) + b"\0")
    operation = "replace cursor"
    os.replace(temporary, target)
    temporary = None
except OSError as error:
    sys.exit(f"{operation}: {error}")
finally:
    if temporary is not None:
        try:
            os.unlink(temporary)
        except OSError as error:
            print(f"remove staged cursor: {error}", file=sys.stderr)
PY_SAVE
}

# gc_sweep_path_cursor <list file> — read the NUL-delimited (path, branch, lock) records, then consider each one,
# unless the deadline has passed, in path-cursor order; then save the cursor.
# Three separate ``-d ''`` reads keep a truncated final record from being accepted with empty fields.
gc_sweep_path_cursor() {
  local path branch lock _gc_k _gc_n _gc_order _gc_before
  GC_PATHS=() GC_BRANCHES=() GC_LOCKS=()
  while IFS= read -r -d '' path && IFS= read -r -d '' branch && IFS= read -r -d '' lock; do
    [ -n "$path" ] || continue
    _gc_n=${#GC_PATHS[@]}
    GC_PATHS[_gc_n]="$path" GC_BRANCHES[_gc_n]="$branch" GC_LOCKS[_gc_n]="$lock"
  done <"$1"
  gc_rotation_read
  _gc_order="$(gc_rotation_order)"
  # stdin is /dev/null, as it was the list file before: nothing in a consideration may read the sweep's own input.
  for _gc_k in $_gc_order; do
    _gc_before=$GC_NOT_EXAMINED
    gc_consider_unless_capped "${GC_PATHS[_gc_k]}" "${GC_BRANCHES[_gc_k]}" "${GC_LOCKS[_gc_k]}"
    gc_rotation_note "${GC_PATHS[_gc_k]}" "$_gc_before"
  done </dev/null
  gc_path_cursor_save
}

# The cursor moves to a CANDIDATE the sweep examined: never to the main checkout or a tombstone (never candidates,
# never counted), which may sit after the cap point and would make the next sweep skip unexamined worktrees.
# Without --rotation-state nothing is tracked, so the JSON's rotation fields stay "" (the option is off).
gc_rotation_note() {
  [ -n "$GC_ROTATION_STATE" ] && [ "$GC_NOT_EXAMINED" -eq "$2" ] || return 0
  [ "$1" = "$PRIMARY" ] || gc_is_authorized_tombstone "$1" || GC_ROTATION_LAST="$1"
}

gc_rotation_log() {
  [ -n "$GC_ROTATION_STATE" ] || return 0
  log "rotation: this sweep started after '${GC_ROTATION_FROM:-<the first path>}'; it last examined '${GC_ROTATION_LAST:-<none>}'"
}

# The JSON fields of the rotation: where this sweep started (after) and the last worktree it examined (last), which is
# the cursor an --apply sweep leaves unless the read of the old one was cut; "" when off.
gc_rotation_json() {
  printf '"rotation_after":"%s","rotation_last":"%s",' "$(json_escape "$GC_ROTATION_FROM")" \
    "$(json_escape "$GC_ROTATION_LAST")"
}

# Dispatch the list to its configured cursor format. Each format owns its read and save operations.
gc_sweep_candidates() {
  local path branch lock
  if [ -n "$GC_ROTATION_STATE" ]; then
    gc_sweep_path_cursor "$1"
  else
    gc_rotation_apply "$1"  # start where the previous capped sweep stopped (gc_worktree_report.sh)

    # NUL-delimited, matching ``list_worktrees``. A worktree path may
    # contain a newline OR a tab, so neither can delimit these records; NUL is the
    # one byte a path cannot hold. Reading the three fields as three separate
    # ``-d ''`` reads keeps a truncated final record from being silently accepted:
    # the ``&&`` chain fails and the loop ends rather than calling ``consider`` with
    # empty fields.
    while IFS= read -r -d '' path \
          && IFS= read -r -d '' branch \
          && IFS= read -r -d '' lock; do
      [ -n "$path" ] || continue
      gc_consider_unless_capped "$path" "$branch" "$lock"
    done <"$1"
    gc_rotation_save
  fi
}
