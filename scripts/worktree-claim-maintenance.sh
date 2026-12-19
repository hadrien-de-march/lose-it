# shellcheck shell=bash
# worktree-claim helpers: where ``prune`` and ``reclaim-unused`` hold the host-wide worktree mutation mutex
# (hstack#2981, the ``clean`` shape of hstack#2970). Sourced by worktree-claim-locks.sh.
#
# A top-level ``prune`` / ``reclaim-unused`` holds NO mutex while it surveys: the per-slot probes behind
# ``_worktree_lock_is_safe_to_reclaim`` (``lsof +D``, ``git status --ignored``) are slow on a loaded host. The
# survey is only a FILTER. A stale slot it reads as safe is handed to ``maintenance-locked-slot``, a
# re-execution of this script under the mutex for that one slot, which removes it only when BOTH hold there:
# the lock directory snapshot (worktree_claim_snapshot.py: the directory and every entry in it) is the one the
# survey recorded, and the unchanged ``_prune_one_slot`` / ``_reclaim_unused_slot`` -- staleness, path read and
# every safety probe, re-run from scratch -- still decides to remove it. The mutex is released when that step
# exits, so claims interleave between candidates.
#
# ``MAINTENANCE_PER_SLOT_MUTEX`` is set to 1 by the entry point for that top-level case only. It stays 0 for a
# sweep started inside a caller's transaction and inside ``maintenance-locked-slot`` itself: both decide and
# remove in-process, under the mutex they already hold.
#
# ``prune-branches`` (hstack#3726, at the end of this file) has the same shape for orphan ``worktree-home/``
# branches: an unlocked survey, then ``prune-branch-locked`` under the mutex for each branch it deletes.
MAINTENANCE_PER_SLOT_MUTEX=0
# The longest ONE candidate's locked step may hold the mutex before it is stopped and the sweep fails, naming
# the slot. UNVALIDATED: 300s, the bound ``clean`` uses (about four times the 67s per slot measured at load 220
# on 2026-10-13); the locked step runs the same probes once.
MAINTENANCE_HOLD_BOUND_SECONDS="${HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS:-300}"

# True for a top-level ``prune`` / ``reclaim-unused`` / ``prune-branches``: no mutex context inherited from a
# caller's transaction.
_maintenance_surveys_unlocked() {
  case "${1:-}" in prune|reclaim-unused|prune-branches) ;; *) return 1 ;; esac
  [[ -z "${HSTACK_WORKTREE_MUTATION_FD+x}" && -z "${HSTACK_WORKTREE_MUTATION_PID+x}" ]]
}

# Checked once at the entry point, before the survey, so a bad knob fails even when no slot is a candidate.
_maintenance_validate_bound() {
  [[ "$MAINTENANCE_HOLD_BOUND_SECONDS" =~ ^[1-9][0-9]*$ ]] && return 0
  echo "ERROR: maintenance: HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS must be a positive whole number of seconds, got '$MAINTENANCE_HOLD_BOUND_SECONDS'." >&2
  return 1
}

_maintenance_snapshot() {
  python3 "$_wc_dir/worktree_claim_snapshot.py" "$1"
}

# One lock dir of cmd_prune's / cmd_reclaim_unused's loop, called in place so it runs in their scope
# (slot_dir, filter, pruned / reclaimed, had_failure). Returns 1 only to END the sweep.
_maintenance_one_slot() {
  local operation="$1" sname expected wt_path=""
  if [[ "$MAINTENANCE_PER_SLOT_MUTEX" -eq 0 ]]; then
    case "$operation" in prune) _prune_one_slot ;; reclaim-unused) _reclaim_unused_slot ;; esac
    return 0
  fi
  [[ -d "$slot_dir" ]] || return 0
  sname="$(_slot_from_lock_dir "$slot_dir")"
  [[ -n "$filter" && "$sname" != "$filter"* ]] && return 0
  _is_stale "$sname" || return 0
  # Snapshot BEFORE the probes: a write that lands while they run must invalidate the survey.
  if ! expected="$(_maintenance_snapshot "$slot_dir")"; then
    had_failure=1
    return 1
  fi
  # A missing, unreadable or empty path is the degraded-recovery case: nothing here names a worktree to
  # probe, so the slot goes to the locked step, whose own read reports the failure and applies --require-safe.
  if [[ -f "$slot_dir/worktree_path" ]]; then
    wt_path="$(cat "$slot_dir/worktree_path")" || wt_path=""
  fi
  # A slot with work or a process is no plain candidate, but a prune may preserve it first (#3341): the locked
  # step repeats every probe, so the survey only needs the cheap eligibility gate.
  if [[ -n "$wt_path" ]] && ! _worktree_lock_is_safe_to_reclaim "$wt_path"; then
    _maintenance_preserve_candidate "$operation" || return 0
  fi
  _maintenance_run_candidate "$operation" "$sname" "$expected"
}

# Unlocked survey only: run the locked step for one candidate, bounded by MAINTENANCE_HOLD_BOUND_SECONDS (the
# clock starts when the mutex is acquired, not while waiting for it), and fold its verdict into the sweep's
# counters. The step prints its own report lines. Returns 1 when it ended with something other than a verdict.
_maintenance_run_candidate() {
  local rc=0
  python3 "$_wc_dir/worktree_mutation_lock.py" --exec-bounded "$MAINTENANCE_HOLD_BOUND_SECONDS" \
    "$BASH" "$_wc_entry" maintenance-locked-slot "$@" || rc=$?
  case "$rc" in
    0)
      if [ "$1" = prune ]; then pruned=$((pruned + 1)); elif [ "$1" = reclaim-unused ]; then reclaimed=$((reclaimed + 1)); fi
      ;;
    4) ;;
    3) had_failure=1 ;;
    *)
      _maintenance_locked_step_failed "$1" "$2" "$rc"
      return 1
      ;;
  esac
}

# ``maintenance-locked-slot <prune|reclaim-unused> <slot> <survey-snapshot>``: internal to a top-level prune /
# reclaim-unused, always run under the mutex (the entry point takes it for this subcommand). Exit 0 removed;
# 3 the removal failed (reported by the step); 4 kept: gone, changed since the survey, or no longer removable.
cmd_maintenance_locked_slot() {
  if [[ $# -ne 3 || ( "$1" != prune && "$1" != reclaim-unused ) || -z "$2" || "$2" == */* || "$2" == . || "$2" == .. || ! "$3" =~ ^[a-f0-9]{64}$ ]]; then
    echo "ERROR: maintenance-locked-slot is internal to prune / reclaim-unused: expected <prune|reclaim-unused> <slot> <64-hex survey-snapshot>, got $# argument(s): '$*'." >&2
    return 1
  fi
  local slot_dir filter="" pruned=0 reclaimed=0 had_failure=0 current
  slot_dir="$(_lock_dir "$2")"
  [[ -d "$slot_dir" ]] || return 4
  current="$(_maintenance_snapshot "$slot_dir")" || return 3
  # Nothing the survey concluded speaks for a lock that was claimed, re-claimed, written or heartbeated since.
  if [[ "$current" != "$3" ]]; then
    echo "keep $2: claim changed since the unlocked survey"
    return 4
  fi
  case "$1" in prune) _prune_one_slot ;; reclaim-unused) _reclaim_unused_slot ;; esac
  [[ "$had_failure" -eq 0 ]] || return 3
  [[ "$pruned" -ne 0 || "$reclaimed" -ne 0 ]] || return 4
}

# The locked step ended with something other than a verdict: name the slot and end the sweep.
_maintenance_locked_step_failed() {
  had_failure=1
  if [[ "$3" -eq 124 ]]; then
    echo "ERROR: $1: slot '$2' held the worktree mutation mutex longer than the ${MAINTENANCE_HOLD_BOUND_SECONDS}s hold bound (HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS); its locked re-validation/removal was stopped, the mutex released and the sweep ended without touching later slots. Inspect slot '$2' before re-running." >&2
  else
    echo "ERROR: $1: the locked step for slot '$2' ended with status $3, which is not a verdict (0 removed, 3 failed, 4 kept); the sweep ended without touching later slots." >&2
  fi
}

# ---------------------------------------------------------------------------------------------------------------
# Orphan home branches (hstack#3726). A slot's ``worktree-home/<slot>`` branch outlived its directory: a claim that
# gave up on a slot moved the directory to the incident sidecar but kept the branch and its
# ``branch.worktree-home/<slot>.*`` config. Every such branch raised the next claim's scan bound
# (_claim_scan_bound counts branches), and one walk left 534 of them in the shared checkout.
#
# A branch is an ORPHAN, the only kind deleted here, when ALL of these hold:
#   * no worktree has it checked out (``git worktree list``, which covers every pool root of the repo);
#   * no slot directory of its name exists under this pool's root, and no lock directory of its name exists;
#   * its tip is an ancestor of origin/main, so no commit is lost with it.
# Deletion is ``git branch -d``, which removes the ref and its ``branch.<name>`` config section and itself refuses
# a branch a worktree has checked out or one not merged into its upstream (or HEAD). That is a second guard behind
# the checks above, never the only one: with no upstream it compares with HEAD, which is not origin/main.

# Every worktree's checked-out branch, as ``<ref> <worktree path>`` lines. Returns 1 when the list is unreadable.
_held_branch_refs() {
  local list_file attr path=""
  list_file="$(_sweep_capture_worktree_list)" || return 1
  while IFS= read -r -d '' attr; do
    case "$attr" in
      "worktree "*) path="${attr#worktree }" ;;
      "branch "*) printf '%s %s\n' "${attr#branch }" "$path" ;;
    esac
  done <"$list_file"
  rm -f "$list_file"
}

# Why ``worktree-home/<name>`` at <tip> is not an orphan, in the caller's keep_reason (left empty for an orphan).
# <held> is _held_branch_refs' output. Returns 1, keep_reason saying why, when the ancestry cannot be proven.
_slot_branch_keep_reason() {
  local name="$1" tip="$2" ref="refs/heads/worktree-home/$1" line rc=0
  keep_reason=""
  while IFS= read -r line; do
    [[ "$line" == "$ref "* ]] || continue
    keep_reason="checked out by the worktree at '${line#"$ref "}'"
    return 0
  done <<< "$3"
  if [[ -e "${WORKTREE_ROOT}/${name}" || -L "${WORKTREE_ROOT}/${name}" ]]; then
    keep_reason="its slot directory '${WORKTREE_ROOT}/${name}' exists"
    return 0
  fi
  if [[ -e "$(_lock_dir "$name")" ]]; then
    keep_reason="its lock directory '$(_lock_dir "$name")' exists"
    return 0
  fi
  git -C "$REPO" merge-base --is-ancestor "$tip" origin/main || rc=$?
  case "$rc" in
    0) ;;
    1) keep_reason="its tip ${tip} is not on origin/main, so it may carry unpublished commits (see 'git -C ${REPO} log origin/main..${tip}')" ;;
    *) keep_reason="cannot prove its tip ${tip} is on origin/main: 'git merge-base --is-ancestor' exited ${rc}"; return 1 ;;
  esac
  return 0
}

# Delete ``worktree-home/<name>`` when it is an orphan, under the mutation mutex the caller holds. With
# <expected-tip>, a branch whose tip moved since the caller read it is kept. Sets the caller's branch_tip and, when
# it is not deleted, keep_reason. 0 deleted; 4 kept (gone, moved or not an orphan); 3 a read or the deletion failed.
_slot_branch_drop_if_orphan() {
  local name="$1" held rc=0
  keep_reason="" branch_tip=""
  branch_tip="$(git -C "$REPO" rev-parse --verify --quiet "refs/heads/worktree-home/${name}")" || rc=$?
  if [[ "$rc" -eq 1 ]]; then keep_reason="there is no such branch"; return 4; fi
  if [[ "$rc" -ne 0 ]]; then keep_reason="cannot read its tip: 'git rev-parse' exited ${rc}"; return 3; fi
  if [[ -n "${2:-}" && "$branch_tip" != "$2" ]]; then
    keep_reason="its tip moved from $2 to ${branch_tip} since the survey"
    return 4
  fi
  if ! held="$(_held_branch_refs)"; then
    keep_reason="cannot read 'git worktree list' to prove no worktree holds it"
    return 3
  fi
  _slot_branch_keep_reason "$name" "$branch_tip" "$held" || return 3
  [[ -z "$keep_reason" ]] || return 4
  if ! git -C "$REPO" branch -d "worktree-home/${name}" >&2; then
    keep_reason="'git branch -d' refused to delete it (git's message is above)"
    return 3
  fi
  return 0
}

# ``prune-branch-locked <slot-name> <surveyed-tip>``: internal to a top-level ``prune-branches --delete``, run under
# the mutex (the entry point takes it for this subcommand). It re-reads everything the survey read, so a branch
# claimed, moved or checked out since then is kept. Exit 0 deleted, 4 kept, 3 failed.
cmd_prune_branch_locked() {
  if [[ $# -ne 2 || -z "$1" || "$1" == */* || ! "$2" =~ ^[0-9a-f]{40}([0-9a-f]{24})?$ ]]; then
    echo "ERROR: prune-branch-locked is internal to prune-branches --delete: expected <slot-name> <surveyed tip>, got $# argument(s): '$*'." >&2
    return 1
  fi
  local keep_reason="" branch_tip="" rc=0
  _slot_branch_drop_if_orphan "$1" "$2" || rc=$?
  case "$rc" in
    0) echo "deleted worktree-home/$1 tip=${branch_tip}" ;;
    4) echo "keep worktree-home/$1: ${keep_reason}" ;;
    *) echo "ERROR: prune-branches: worktree-home/$1 was not deleted: ${keep_reason}" >&2 ;;
  esac
  return "$rc"
}

# ``prune-branches [agent] [--delete]`` (hstack#3726): report every orphan ``worktree-home/`` branch (only AGENT's
# slot names, ``<agent>`` and ``<agent>-<N>``, when one is named) and, with --delete, delete them. Without --delete
# it is a dry run: it changes nothing and never takes the mutex. Report lines on stdout: ``would-delete <branch>
# tip=<sha>``, ``deleted <branch> tip=<sha>`` or ``keep <branch>: <why>``, then a summary. Exit 1 when a branch
# could not be judged or deleted.
cmd_prune_branches() {
  local filter="" delete=0 listing held tip ref label=would-delete inspected=0 deleted=0 kept=0 failed=0
  _prune_branches_parse_args "$@" || return 1
  if ! listing="$(git -C "$REPO" for-each-ref --format='%(objectname) %(refname)' refs/heads/worktree-home/)"; then
    echo "ERROR: prune-branches: cannot list the worktree-home/ branches of ${REPO}; nothing was deleted." >&2
    return 1
  fi
  held="$(_held_branch_refs)" || return 1
  while read -r tip ref; do
    [[ -z "$ref" ]] || _prune_branches_one "$tip" "${ref#refs/heads/worktree-home/}" || break
  done <<< "$listing"
  [[ "$delete" -eq 0 ]] || label=deleted
  echo "prune-branches summary: inspected=${inspected} ${label}=${deleted} kept=${kept} failed=${failed} delete=${delete}"
  [[ "$failed" -eq 0 ]]
}

# Parse ``[agent] [--delete]`` into cmd_prune_branches' filter and delete.
_prune_branches_parse_args() {
  while (( $# > 0 )); do
    case "$1" in
      --delete) delete=1 ;;
      -*) echo "ERROR: prune-branches: unknown flag '$1'; usage: prune-branches [agent] [--delete]" >&2; return 1 ;;
      *)
        if [[ -n "$filter" ]]; then
          echo "ERROR: prune-branches takes at most one agent; got '${filter}' and '$1'." >&2
          return 1
        fi
        filter="$(normalize_agent_slug "$1")"
        if [[ -z "$filter" ]]; then
          echo "ERROR: prune-branches: agent '$1' has no ASCII letter or digit." >&2
          return 1
        fi
        ;;
    esac
    shift
  done
}

# One branch of cmd_prune_branches' survey, run in its scope. Returns 1 only to END the sweep.
_prune_branches_one() {
  local tip="$1" name="$2" keep_reason=""
  [[ "$name" != */* ]] || return 0
  [[ -z "$filter" || "$name" == "$filter" || "$name" =~ ^${filter}-[0-9]+$ ]] || return 0
  inspected=$((inspected + 1))
  if ! _slot_branch_keep_reason "$name" "$tip" "$held"; then
    echo "ERROR: prune-branches: worktree-home/${name}: ${keep_reason}" >&2
    failed=$((failed + 1))
  elif [[ -n "$keep_reason" ]]; then
    echo "keep worktree-home/${name}: ${keep_reason}"
    kept=$((kept + 1))
  elif [[ "$delete" -eq 0 ]]; then
    echo "would-delete worktree-home/${name} tip=${tip}"
    deleted=$((deleted + 1))
  else
    _prune_branches_delete "$name" "$tip" || return 1
  fi
  return 0
}

# Delete one surveyed orphan: through the bounded locked step from a top-level sweep, in-process inside a caller's
# transaction. Folds the verdict into the counters; returns 1 to END the sweep on anything but a verdict.
_prune_branches_delete() {
  local rc=0
  if [[ "$MAINTENANCE_PER_SLOT_MUTEX" -eq 1 ]]; then
    python3 "$_wc_dir/worktree_mutation_lock.py" --exec-bounded "$MAINTENANCE_HOLD_BOUND_SECONDS" \
      "$BASH" "$_wc_entry" prune-branch-locked "$1" "$2" || rc=$?
  else
    cmd_prune_branch_locked "$1" "$2" || rc=$?
  fi
  case "$rc" in
    0) deleted=$((deleted + 1)) ;;
    4) kept=$((kept + 1)) ;;
    3) failed=$((failed + 1)) ;;
    *)
      failed=$((failed + 1))
      echo "ERROR: prune-branches: the locked step for worktree-home/$1 ended with status ${rc} (124 = it held the mutex past the ${MAINTENANCE_HOLD_BOUND_SECONDS}s bound, HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS), which is not a verdict (0 deleted, 3 failed, 4 kept); the sweep ended without touching later branches." >&2
      return 1
      ;;
  esac
}
