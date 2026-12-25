# shellcheck shell=bash
# worktree-claim helpers: a claim builds or resets its slot at a PRIVATE STAGING PATH and moves it to the slot path
# only once it is complete. Sourced by worktree-claim-create.sh.
#
# Measured on a consumer on 2026-12-05: a claim ran 158 s, past its caller's 120 s tool timeout, so the caller went
# on; its agent found the slot in `git worktree list`, started editing it, and the claim's reset (`checkout -f -B`,
# `checkout -- .`, `clean -fdx`) erased the edits. Five review rounds of #5861 each closed one window in which an
# agent writes into a slot still being built or reset, and each found the next: checks on a slot path that is
# visible half-ready cannot converge. So the slot path never exists half-ready, and nothing lists the staging tree:
#   * A new slot is added at `<pool root>/.claim-staging/<slot>.<pid>/<slot>` and, in the same hold of the mutex,
#     its registration is locked (`git worktree lock`, so no prune drops it) and pointed at the SLOT path: from then
#     on `git worktree list` names only the slot path, which does not exist yet. It is populated, reset and checked
#     at the staging path, then renamed to the slot path under the mutex (refused when the slot path exists) and
#     unlocked. The exports are printed only after that.
#   * A pre-existing slot the claim resets is locked and renamed to its staging path under the mutex, once the safety
#     judgement cleared it; its registration keeps naming the slot path, which is absent while it is reset. The tree is
#     judged again there and goes back to the slot path when somebody works in it.
#   * The staging path is on the pool root's volume (clonefile(2) and the renames stay cheap), and its last component
#     is the slot name, so git names its admin dir `.git/worktrees/<slot>` as the slot path would.
#   * A failure removes or quarantines only the staging tree, never a slot path, and drops the registration's lock
#     so a prune can clear it. The staging dir and the registration lock of a claim whose process is gone (a killed
#     claim) are removed by the next claim; those of a claim stopped at its hold bound, and its slot lock, by that
#     claim itself (_claim_stage_tidy_killed). A staged tree its slot's lock quarantines in place is never among them:
#     it goes back to the slot path, or is kept beside its staging path, first (_claim_stage_spare). worktree-assert.sh
#     refuses a staging path, and the gc occupancy veto (gc_worktree_occupancy.sh) reads one as claimed.

# shellcheck source=worktree-claim-stage-reused.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-stage-reused.sh"

# The staging dir's name under the pool root. worktree-assert.sh and gc_worktree_occupancy.sh name it too.
CLAIM_STAGING_DIRNAME=".claim-staging"
# The start of the reason of a staged slot's registration lock; the reaper reads the pid after it. The reason never
# names the staging path: `git worktree list` prints it.
CLAIM_STAGE_LOCK_REASON="worktree-claim staging pid"
# UNVALIDATED: how long a claim stopped at its hold bound waits for the mutex again to give its slot back.
CLAIM_KILLED_WAIT_SECONDS=30
CLAIM_STAGE_ADMIN=""  # the staged slot's admin dir (.git/worktrees/<slot>), carried through the hand-off

# Print the staging path of slot $1 for the claim whose long-lived process is $2.
_claim_stage_path() {
  printf '%s/%s/%s.%s/%s\n' "${WORKTREE_ROOT%/}" "$CLAIM_STAGING_DIRNAME" "$1" "$2" "$1"
}

# 0 when process $1 is gone: only `kill -0` saying "No such process" (the populating rule, _slot_populating_pid_gone).
_claim_stage_pid_gone() {
  local probe=""
  [[ "$1" =~ ^[1-9][0-9]*$ ]] || return 1
  probe="$(LC_ALL=C kill -0 "$1" 2>&1)" && return 1
  [[ "$probe" == *'No such process'* ]]
}

# Move the staging dir $1 (<slot>.<pid>) of a claim whose process is gone, or of the claim $2 names, to the pool's
# ``.claim-release-reaping`` in one rename and start the detached reaper on it. Deleted in place under the mutex, one
# full checkout took at least 84 s at load 450 (2026-12-22), and the claim doing it neared its own hold bound. Returns
# 1, said, when the move fails. A reaper that does not start is a warning: a later removal sweeps the path.
_claim_stage_set_aside() {
  local dir="$1" whose="${2:-a claim whose process ${1##*.} is gone}" ready="" out=""
  local ready_dir="${WORKTREE_ROOT%/}/.claim-release-reaping"
  ready="${ready_dir}/${dir##*/}.$(date +%s)" || {  # the sweep reads the age in the name
    echo "ERROR: worktree-claim: cannot read the time to name the move of '${dir}', the staging dir of ${whose} ('date +%s' failed, above); nothing was claimed." >&2
    return 1
  }
  if ! out="$({ mkdir -p -- "$ready_dir" && mv -- "$dir" "$ready"; } 2>&1)"; then
    echo "ERROR: worktree-claim: cannot move '${dir}', the staging dir of ${whose}, to '${ready}': ${out//$'\n'/ | }; nothing was claimed." >&2
    return 1
  fi
  python3 "$(_wc_helper_py worktree_release_reap.py)" start "$ready" ||
    echo "WARNING: worktree-claim: the reaper did not start for '${ready}' (above); it stays there until a later removal sweeps it." >&2
  echo "NOTE: worktree-claim: moved '${dir}', the staging dir of ${whose}, to '${ready}'; it is deleted outside the mutex." >&2
}

# Under the mutex: set aside the staging dir and drop the registration lock of every claim whose process is gone, then
# prune their registrations; with $1, those of slot $1 only. A tree quarantined in place there is spared first. Returns
# 1, said, when one can be neither spared nor moved, or the prune fails.
_claim_stage_reap() {
  local dir name reaped=0
  for dir in "${WORKTREE_ROOT%/}/${CLAIM_STAGING_DIRNAME}"/*.*; do
    [[ -d "$dir" && ! -L "$dir" ]] && _claim_stage_pid_gone "${dir##*.}" || continue
    name="${dir##*/}"
    [[ -z "${1:-}" || "${name%.*}" == "$1" ]] || continue
    _claim_stage_spare "${name%.*}" "${name##*.}" || return 1
    [[ -d "$dir" ]] || continue  # spared: nothing is left there
    _claim_stage_set_aside "$dir" || return 1
    reaped=1
  done
  _claim_stage_unlock_dead "" "${1:-}" || return 1
  [[ "$reaped" -eq 0 && "$__claim_stage_unlocked" -eq 0 ]] || _claim_stage_prune
}

# Drop the registration locks a claim whose process is gone, or is $1, left on its staged slot; with $2, on slot $2
# only. One that a kept tree still names stays locked: pruned, its name would go to another worktree, which git in the
# kept tree would then use. So does one that does not say its slot path. Sets __claim_stage_unlocked.
_claim_stage_unlock_dead() {
  local common="" lock reason="" slot_path=""
  __claim_stage_unlocked=0
  common="$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir)" || return 1
  for lock in "$common"/worktrees/*/locked; do
    [[ -f "$lock" ]] && reason="$(<"$lock")" && [[ "$reason" == "${CLAIM_STAGE_LOCK_REASON} "* ]] || continue
    reason="${reason#"${CLAIM_STAGE_LOCK_REASON} "}"
    reason="${reason%%[!0-9]*}"
    [[ -n "$reason" && "$reason" == "${1:-}" ]] || _claim_stage_pid_gone "$reason" || continue
    if ! slot_path="$(cat -- "${lock%/*}/gitdir")" || [[ -z "$slot_path" ]]; then
      echo "WARNING: worktree-claim: '${lock%/*}/gitdir' does not say which slot '${lock}' protects; it stays locked." >&2
      continue
    fi
    [[ "$slot_path" == /* ]] || slot_path="${lock%/*}/${slot_path}"  # worktree.useRelativePaths: from the admin dir
    slot_path="${slot_path%/.git}"
    [[ -z "${2:-}" || "${slot_path##*/}" == "$2" ]] && _claim_stage_kept_are_cut "$slot_path" || continue
    rm -f -- "$lock" || return 1
    __claim_stage_unlocked=1
  done
}

# Drop the registrations of staged slots removed from disk. Returns 1, naming git's message, when the prune fails.
_claim_stage_prune() {
  local out=""
  out="$(git -C "$REPO" worktree prune 2>&1)" && return 0
  echo "ERROR: worktree-claim: 'git worktree prune' in '${REPO}' failed: ${out//$'\n'/ | }." >&2
  return 1
}

# Prove staging path $1 is free and make its parent. Returns 1, said, when it cannot.
_claim_stage_fresh() {
  local out=""
  if [[ -e "$1" || -L "$1" ]]; then
    echo "ERROR: worktree-claim: the staging path '$1' of slot '${sname}' already exists although this claim's process names it; nothing was claimed in it." >&2
    return 1
  fi
  out="$(mkdir -p -- "${1%/*}" 2>&1)" && return 0
  echo "ERROR: worktree-claim: cannot create the staging dir '${1%/*}' of slot '${sname}': ${out//$'\n'/ | }." >&2
  return 1
}

# In _claim_create_worktree's scope, under the mutex, before a slot whose path holds no worktree is added: refuse a
# non-worktree path there, and a slot one of whose kept trees still has its git link (the lock kept for that tree
# stops neither the session that holds it nor, once it is stale, another one), reap dead claims' staging (so the home
# branch is judged without their registrations), judge an existing home branch BEFORE a worktree is added on it
# (hstack#3733), and point wt_path at a fresh staging path (the slot path stays in slot_path). Returns 1 when the slot
# was skipped or the claim stopped.
_claim_stage_before_add() {
  local staging
  CLAIM_STAGE_ADMIN=""
  _claim_refuse_non_worktree_path
  [[ -z "$__r__claim_try_slot" ]] || return 1
  staging="$(_claim_stage_path "$sname" "${CLAIM_SPLIT_POPULATOR_PID:-$$}")"
  if ! _claim_stage_kept_are_cut "$slot_path" || ! _claim_stage_reap || ! _claim_stage_fresh "$staging"; then
    echo "ERROR: worktree-claim: slot '${sname}' cannot be built at a staging path (above); the claim is refused." >&2
    [[ "$reused_existing_claim" -ne 0 ]] || rm -rf "$ld"
    __r__claim_try_slot=1
    return 1
  fi
  wt_path="$staging"
  _claim_home_branch_reusable
}

# Under the mutex, right after the add at the staging path: lock the registration and point it at the slot path, so
# `git worktree list` never names the staging path. The admin dir is recorded as soon as the registration is locked,
# so a later step that fails still gets it unlocked (_claim_stage_remove_tree). Returns 1, said, when it cannot.
_claim_stage_hide() {
  local admin="" out="" pid="${wt_path%/*}"
  pid="${pid##*.}"
  if admin="$(git -C "$wt_path" rev-parse --absolute-git-dir 2>&1)" && [[ -d "$admin" ]] &&
     out="$(git -C "$REPO" worktree lock --reason "${CLAIM_STAGE_LOCK_REASON} ${pid}: being built, not ready" "$wt_path" 2>&1)" &&
     CLAIM_STAGE_ADMIN="$admin" &&
     out="$(_claim_stage_pin_gitfile "$wt_path" "$admin" 2>&1)" &&
     out="$(_claim_stage_point_registration "$admin" "${slot_path}/.git" 2>&1)"; then
    return 0
  fi
  echo "ERROR: worktree-claim: cannot lock the registration of slot '${sname}' and point it at '${slot_path}' (admin dir '${admin}': ${out//$'\n'/ | }); the claim is refused." >&2
  return 1
}

# Make registration (admin dir) $1 name Gitfile $2, through a file renamed over `gitdir`: a write that fails (a full
# disk) leaves the old name whole, and a registration that already names $2, or cannot be read, is not written at all.
_claim_stage_point_registration() {
  local new="$1/gitdir.claim.$$" named=""
  named="$(<"$1/gitdir")" || return 1
  [[ "$named" == "$2" || "$named" -ef "$2" ]] && return 0
  printf '%s\n' "$2" > "$new" && mv -f -- "$new" "$1/gitdir" && return 0
  rm -f -- "$new"
  return 1
}

# Tracker #5708 (parent #5865): write worktree $1's Gitfile as the absolute admin dir $2 before a staging rename moves
# it. With worktree.useRelativePaths=true git writes a Gitfile relative to the worktree's depth, which a rename from or
# to the staging path (a different depth) breaks. Only a linked worktree's Gitfile (a regular file) is rewritten.
_claim_stage_pin_gitfile() {
  local gitfile=""
  if [[ "$2" != /* || ! -d "$2" || ! -f "$1/.git" || -L "$1/.git" ]]; then
    echo "cannot pin the Gitfile of '$1': admin dir '$2' is not an absolute directory or '$1/.git' is not a Gitfile" >&2
    return 1
  fi
  gitfile="$(mktemp "$1/.git.claim.XXXXXX")" || return 1
  if printf 'gitdir: %s\n' "$2" > "$gitfile" && mv -f -- "$gitfile" "$1/.git"; then
    return 0
  fi
  rm -f -- "$gitfile"
  return 1
}

# Remove the parent of staging path $1 when the staged tree is gone from it, and prune registrations under the mutex
# held by the caller. A path outside the staging dir, or a parent still holding something, is left alone; a failure
# here is said and does not stop the claim (the next claim reaps what is left once this process has ended).
_claim_stage_drop_parent() {
  local parent="${1%/*}" out=""
  [[ "$parent" == */"${CLAIM_STAGING_DIRNAME}"/* && -d "$parent" && ! -e "$1" ]] || return 0
  if ! out="$(rmdir -- "$parent" 2>&1)"; then
    echo "WARNING: worktree-claim: cannot remove the staging dir '${parent}': ${out//$'\n'/ | }." >&2
  fi
  _claim_stage_prune || echo "WARNING: worktree-claim: the registration of '${1}' is left to the next prune." >&2
}

# Remove the staged tree of a slot this claim added, in _clone_abandon_slot's scope (sets rm_diag on failure). A
# registration _claim_stage_hide locked is first pointed back at the staged tree (when it named the slot path already)
# and unlocked, so `git worktree remove` names and removes it as any worktree.
_claim_stage_remove_tree() {
  if [[ -n "$CLAIM_STAGE_ADMIN" && "$wt_path" != "${slot_path:-$wt_path}" ]] &&
     ! rm_diag="$({ _claim_stage_point_registration "$CLAIM_STAGE_ADMIN" "${wt_path}/.git" &&
                   rm -f -- "${CLAIM_STAGE_ADMIN}/locked"; } 2>&1)"; then
    rm_diag="cannot point the registration '${CLAIM_STAGE_ADMIN}' back at '${wt_path}': ${rm_diag}"
    return 1
  fi
  _worktree_capture rm_out rm_diag git -C "$REPO" worktree remove --force "$wt_path"
}

# In _claim_try_slot_finish's scope, once the staged worktree passed its post-condition: rename it to the slot path
# and unlock its registration, under the mutex. Returns 1 when the claim stopped.
_claim_stage_publish() {
  [[ "$wt_path" != "$slot_path" ]] || return 0
  _claim_split_locked _claim_stage_move_in || return 1
  [[ -z "$__r__claim_try_slot" ]] || return 1
  wt_path="$slot_path"
}

# Under the mutex: rename the ready staged tree to the slot path, a rename that fails when the slot path exists, then
# unlock its registration. A refused rename removes a tree this claim added (its claim lock and new branch with it) or
# quarantines a pre-existing one it moved out; the slot path is never touched. Either way the claim stops.
_claim_stage_move_in() {
  local out="" staging="$wt_path"
  if out="$(_claim_stage_rename "$staging" "$slot_path")"; then
    _claim_stage_drop_parent "$staging"
    out="$(git -C "$REPO" worktree unlock "$slot_path" 2>&1)" && return 0
    echo "ERROR: worktree-claim: slot '${sname}' is at '${slot_path}' but its registration cannot be unlocked: ${out//$'\n'/ | }. Nothing was exported; the claim is refused." >&2
    __r__claim_try_slot=1
    return 1
  fi
  echo "ERROR: worktree-claim: slot '${sname}' is ready at its staging path '${staging}' but cannot be moved to '${slot_path}': ${out//$'\n'/ | }. Nothing was exported; the claim is refused." >&2
  __r__claim_try_slot=1
  if [[ "$had_preexisting_worktree" -eq 0 ]]; then
    _clone_abandon_slot
  else
    quarantine_slot "staging_move_failed" "$staging" ||
      echo "ERROR: worktree-claim: quarantining the staged slot '${sname}' failed too (above): inspect '${staging}' and '${ld}'." >&2
  fi
  return 1
}

# At the end of a slot's attempt, for a slot given up on while staged: a staged tree still there (quarantined in
# place, HSTACK_WORKTREE_SIDECAR=0) goes back to its free slot path, where an in-place quarantine has always left it;
# one removed or quarantined into .incidents/ gets its registration unlocked and pruned. A verdict the claim already
# reached is kept (a locked step starts with none).
_claim_stage_tidy() {
  [[ -n "${slot_path:-}" && "$wt_path" != "$slot_path" ]] || return 0
  local verdict="$__r__claim_try_slot"
  _claim_split_locked _claim_stage_settle || verdict="${verdict:-1}"  # an incomplete step was said: stop
  [[ -z "$verdict" ]] || __r__claim_try_slot="$verdict"
  return 0
}

# Under the mutex: return a staged tree the claim gave up on to its free slot path, or release its registration. A
# quarantined tree whose slot path is taken is kept beside its staging path. Returns 1, said, when it stays there.
_claim_stage_settle() {
  local out=""
  if [[ ! -e "$wt_path" && ! -L "$wt_path" ]]; then
    local held=0
    [[ -z "$CLAIM_STAGE_ADMIN" || ! -f "${CLAIM_STAGE_ADMIN}/locked" ]] || held=1
    [[ "$held" -eq 0 ]] || rm -f -- "${CLAIM_STAGE_ADMIN}/locked"
    _claim_stage_drop_parent "$wt_path"
    # A quarantine moved the tree away while its locked registration still held the home branch, so the give-up
    # step kept the branch (hstack#3726): judge it again now that the registration is pruned.
    if [[ "$held" -eq 1 && ! -d "$ld" ]] && git -C "$REPO" show-ref --verify --quiet "refs/heads/worktree-home/${sname}"; then
      _claim_drop_abandoned_branch
    fi
    return 0
  fi
  _claim_stage_quarantined_in_place || return 1
  if ! out="$(_claim_stage_rename "$wt_path" "$slot_path")"; then
    _claim_stage_keep_quarantined "${out//$'\n'/ | }" || return 1
    return 0
  fi
  # The quarantine's breadcrumb named the staging path; it names where the worktree is now, before any slower step.
  _claim_stage_name_quarantined "$slot_path"
  echo "NOTE: worktree-claim: slot '${sname}', given up on while staged, is back at '${slot_path}'." >&2
  _claim_stage_drop_parent "$wt_path"
  git -C "$REPO" worktree unlock "$slot_path" >&2 ||
    echo "WARNING: worktree-claim: '${slot_path}' stays locked (above)." >&2
}

# Tracker #5708 (parent #5865): 0 when the claim lock records an in-place quarantine of exactly this staged tree (a
# fail_reason, and a blocked_by_path naming the staging path), the one case a staged tree goes back to its slot path.
# Any other staged tree left behind (a refused, half-built slot whose removal failed) never passed the publish
# checks: it stays at its staging path, said, and the step returns 1.
_claim_stage_quarantined_in_place() {
  local blocked_path=""
  ! _claim_stage_records_quarantine || return 0
  echo "ERROR: worktree-claim: refusing to restore staged slot '${sname}' from '${wt_path}' to '${slot_path}': lock '${ld}' does not record an in-place quarantine of that staged path (blocked_by_path: '${blocked_path:-none}'); it stays at its staging path, for the next claim to remove once this process has ended." >&2
  return 1
}

# Locked child: name the slot it is about to take ($1) and this claim's token ($2) for the unlocked parent, which gives it
# back if this step is stopped at the hold bound. The record reads `-`, nothing to give back, with no argument (the
# parent, before each child) and for a slot whose lock ($ld) holds the token already. One that cannot be written goes.
_claim_stage_note_taking() {
  local record="${CLAIM_SPLIT_HANDOFF}.taking"
  [[ -n "$CLAIM_SPLIT_HANDOFF" ]] || return 0
  if [[ $# -eq 0 ]] || { [[ -f "$ld/token" && ! -e "$ld/fail_reason" ]] && [[ "$(cat "$ld/token")" == "$2" ]]; }; then
    set -- -
  fi
  printf '%s\n' "$@" > "$record" && return 0
  echo "WARNING: worktree-claim: cannot write '${record}' (above); if this claim is stopped, a slot it took keeps its lock until it goes stale." >&2
  rm -f -- "$record" || return 0  # rm said why
}

# Read record $1 into the caller's `slot` and `token`. 0: it names a slot; 1: it says that none was taken; 2: unknown,
# since it is missing, unreadable or cut short (every line it needs ends with a newline; the stop can fall in a write).
_claim_stage_read_taking() {
  slot="" token=""
  [[ -f "$1" ]] || return 2
  { IFS= read -r slot && { [[ "$slot" == - ]] || IFS= read -r token; }; } < "$1" || return 2
  [[ "$slot" != - ]] || return 1
  [[ "$slot" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ && -n "$token" ]] || return 2
}

# Unlocked parent, once its locked child was stopped at the hold bound (status 124): say so, and give back the slot the
# child was taking. This claim has waited long enough: it waits CLAIM_KILLED_WAIT_SECONDS for the mutex, then leaves
# the staging dir to the next claim and the lock to its staleness, as before.
_claim_stage_tidy_killed() {
  local rc=0 known=0 slot="" token="" record="${CLAIM_SPLIT_HANDOFF}.taking"
  echo "ERROR: worktree-claim: the locked step of this claim held the mutex past ${claim_hold_bound_env_var_name}=${CLAIM_HOLD_BOUND_SECONDS} s and was stopped; nothing was exported (hstack#5683)." >&2
  _claim_stage_read_taking "$record" || known=$?
  case "$known" in
    1) echo "NOTE: worktree-claim: the stopped step had taken no new slot; there is nothing to give back." >&2 ;;
    2) echo "WARNING: worktree-claim: cannot tell whether the stopped step had taken a slot: its record '${record}' is missing, unreadable or cut short. Nothing is given back: a slot it took keeps its lock until it is stale, and its staging dir goes at the next claim after this process ends." >&2 ;;
  esac
  [[ "$known" -eq 0 ]] || return 0
  HSTACK_WORKTREE_CLAIM_CALLER_PID="$PPID" HSTACK_WORKTREE_CLAIM_PARENT_PID="$$" \
    HSTACK_WORKTREE_MUTATION_MAX_WAIT_SECONDS="$CLAIM_KILLED_WAIT_SECONDS" \
    python3 "$_wc_dir/worktree_mutation_lock.py" --exec-bounded "$CLAIM_HOLD_BOUND_SECONDS" \
    "$BASH" "$_wc_entry" claim-killed-locked "$record" >&2 || rc=$?
  [[ "$rc" -eq 0 ]] || echo "WARNING: worktree-claim: slot '${slot}' of this stopped claim was not given back (exit ${rc}; 75: the mutex was not free within ${CLAIM_KILLED_WAIT_SECONDS} s); its staging dir goes at the next claim after this process ends (a tree quarantined there is spared first), its lock once it is stale." >&2
}

# ``claim-killed-locked <record>``: internal, under the mutex. Gives back the slot RECORD names (_claim_stage_note_taking)
# for the claim that started this step: a tree it quarantined in place is spared, its staging dir set aside, its
# registration unlocked and pruned, then its slot lock removed when _claim_stage_killed_keeps_lock finds no reason to
# keep it.
cmd_claim_killed_locked() {
  local slot="" token="" dir="" ld="" why="" pid="${CLAIM_SPLIT_POPULATOR_PID:-}"
  if [[ -z "$pid" ]] || ! _claim_stage_read_taking "${1:-}"; then
    echo "ERROR: worktree-claim: claim-killed-locked runs only for the claim that was stopped, on its own record (got '${1:-}', slot '${slot}', claim process '${pid}'); nothing was changed." >&2
    return 2
  fi
  dir="$(_claim_stage_path "$slot" "$pid")" && ld="$(_lock_dir "$slot")" || return 1
  _claim_stage_spare "$slot" "$pid" || return 1
  dir="${dir%/*}"
  if [[ -d "$dir" && ! -L "$dir" ]]; then
    _claim_stage_set_aside "$dir" "this claim, whose locked step was stopped" || return 1
  fi
  _claim_stage_unlock_dead "$pid" "$slot" && _claim_stage_prune || return 1
  [[ -d "$ld" ]] || return 0
  if _claim_stage_killed_keeps_lock; then
    echo "NOTE: worktree-claim: slot '${slot}' keeps its lock '${ld}' until it goes stale: ${why}." >&2
    return 0
  fi
  rm -rf -- "$ld" || return 1
  echo "NOTE: worktree-claim: slot '${slot}' of the stopped claim is given back: its lock '${ld}' is removed." >&2
}

# 0, with the caller's `why` set, when the slot lock of a stopped claim must stay: a worktree stands at the slot path
# (one that was there before, or the ready one just moved in), the lock is a quarantine, or it is not this claim's.
_claim_stage_killed_keeps_lock() {
  local held="" slot_path="${WORKTREE_ROOT%/}/${slot}"
  if [[ -e "$slot_path" || -L "$slot_path" ]]; then
    why="'${slot_path}' exists, and only its owner or its staleness may free it"
  elif [[ -e "${ld}/fail_reason" ]]; then
    why="it is quarantined"
  elif ! held="$(cat -- "${ld}/token")" || [[ "$held" != "$token" ]]; then  # `$(<file)` would end the step under set -e
    why="it does not carry the token of the stopped claim"
  else
    return 1
  fi
}
