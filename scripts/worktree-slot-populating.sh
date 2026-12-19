# shellcheck shell=bash
# The ONE definition of "a claim is still populating this slot" (hstack#5683), shared by the claim
# (worktree-claim-split.sh, _is_stale, clean) and by every reaper that decides a slot is busy: the gc occupancy
# veto (gc_worktree_occupancy.sh: gc-merged-pr-worktrees, its after-merge and locked re-checks, salvage-remove)
# and gc-stale-worktree-locks.sh. A claim populates its slot outside the worktree mutation mutex; until it ends,
# its lock records `state` = populating, `populating_pid` and `populating_pid_start` (`ps -o lstart=` under
# LC_ALL=C TZ=UTC, so a reused pid never reads live).

# 0 when LOCK_DIR records a claim still populating its slot: `state` says populating and the populating process is
# alive with the recorded start time, or a marker or the process cannot be read (a reader keeps the slot: ambiguity
# is busy). 1 when there is no marker, or its process is gone (ended, or the pid now names another process).
_slot_populating() {
  local lock_dir="$1" state="" pid="" start="" now=""
  slot_populating_lock_searchable "$lock_dir" || return 0
  [[ -f "$lock_dir/state" ]] || return 1
  state="$(cat -- "$lock_dir/state" 2>&1)" || return 0     # removed mid-read by the claim clearing it: keep
  [[ "$state" == populating ]] || return 1
  [[ -f "$lock_dir/populating_pid" && -f "$lock_dir/populating_pid_start" ]] || return 0
  pid="$(cat -- "$lock_dir/populating_pid" 2>&1)" || return 0
  start="$(cat -- "$lock_dir/populating_pid_start" 2>&1)" || return 0
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 0
  if now="$(LC_ALL=C TZ=UTC ps -o lstart= -p "$pid")" && [[ -n "$now" ]]; then
    [[ "$now" == "$start" ]]
    return
  fi
  _slot_populating_pid_gone "$lock_dir" "$pid"
}

# The start-time probe failed or printed nothing: only proof that PID no longer exists (`kill -0` says "No such
# process") reads the populator as ended (1). A pid that exists, or a probe that cannot tell, keeps the slot (0),
# said on stderr (hstack#5698, hstack#5701).
_slot_populating_pid_gone() {
  local lock_dir="$1" pid="$2" probe=""
  if probe="$(LC_ALL=C kill -0 "$pid" 2>&1)"; then
    probe="pid ${pid} exists"
  elif [[ "$probe" == *'No such process'* ]]; then
    return 1
  fi
  printf "WARNING: worktree-claim: cannot read the start time of populating pid %s for '%s' (ps -o lstart= failed or printed nothing; kill -0: %s); keeping the slot and its reservation (hstack#5698).\n" \
    "$pid" "$lock_dir" "$probe" >&2
  return 0
}

# 0, printing the lock dir, when a claim lock under LOCK_TMPDIR (hstack-worktree-*.lock) names worktree PATH (or its
# physical spelling REAL, or the same file through any other spelling) and is populating; 1 otherwise. 2, said on
# stderr, when LOCK_TMPDIR cannot be listed or a marked lock's recorded path cannot be read: a scan that cannot see
# the locks is not an empty scan, and an unreadable lock is not another slot's (hstack#5701).
slot_populating_lock_for() {
  local path="$1" real="$2" lock_tmpdir="$3" ld recorded=""
  slot_populating_lock_dir_readable "$lock_tmpdir" "$path" || return 2
  for ld in "$lock_tmpdir"/hstack-worktree-*.lock; do
    slot_populating_lock_searchable "$ld" || return 2
    [[ -f "$ld/state" ]] || continue
    if ! recorded="$(cat -- "$ld/worktree_path" 2>&1)" || [[ -z "$recorded" ]]; then
      # Released, cleared meanwhile, or its populator is gone: an ended claim with a lost path vetoes nothing (#5708).
      _slot_populating "$ld" || continue
      recorded="${recorded:-the file is empty}"
      printf "ERROR: worktree-claim: cannot read '%s/worktree_path' while checking whether a claim populates '%s': %s\n" \
        "$ld" "$path" "$recorded" >&2
      return 2
    fi
    [[ "$recorded" == "$path" || "$recorded" == "$real" || "$recorded" -ef "$path" ]] || continue
    _slot_populating "$ld" || continue
    printf '%s\n' "$ld"
    return 0
  done
  return 1
}

# 0 when the claim lock directory LOCK_TMPDIR can be listed; 1, naming it and what reads it (FOR), when it is not a
# readable and searchable directory.
slot_populating_lock_dir_readable() {
  [[ -d "$1" && -r "$1" && -x "$1" ]] && return 0
  printf "ERROR: worktree-claim: cannot list the claim locks in '%s' (it must be a readable, searchable directory), so whether a claim is populating '%s' cannot be read (hstack#5701).\n" "$1" "$2" >&2
  return 1
}

# 0 unless LOCK_DIR is a directory this reader cannot search (another user's claim on a shared host): its marker
# cannot be read, which is not "no marker". Said on stderr (#5723 review round 3).
slot_populating_lock_searchable() {
  [[ ! -d "$1" || -x "$1" ]] && return 0
  printf "ERROR: worktree-claim: cannot search the claim lock '%s', so whether its claim is still populating cannot be read; it is kept as populating.\n" "$1" >&2
  return 1
}
