# shellcheck shell=bash
# worktree-claim helpers (hstack#5683): a claim holds the worktree mutation mutex only for its critical section.
# Sourced by worktree-claim-exhausted.sh.
#
# Measured on a consumer's Mac on 2026-12-02 at load ~220 on 16 cores: one claim held the mutex 172-203 s, so 14
# claims queued for up to 18 minutes. The whole claim ran as ONE locked child: the clone estimate (36-41 s), the
# populate (86-113 s) and `git fetch origin` (45 s) were 85 % of the hold, and none of them needs the mutex.
#
# Now a top-level claim runs in three parts:
#   1. Unlocked, before the mutex: the disk estimate (_claim_split_pre_estimate), handed to the locked child.
#   2. Locked: the slot choice, a cheap `df` re-check of the floor that subtracts the KiB every claim still
#      populating has reserved, the slot's claim record (lock dir, token, heartbeat, the agent stamp in the shared
#      git config), `git worktree add --no-checkout` on its home branch, and a `state=populating` marker naming the
#      process that populates it (pid and start time) and its reservation. The child then hands the slot to its
#      unlocked parent (exit CLAIM_SPLIT_HANDOFF_RC) and releases the mutex.
#   3. Unlocked, after the mutex: populate, fetch, checkout, clean, the post-condition, the session stamp and the
#      exports, each slow step touching the heartbeat. A step that fails runs its release or quarantine under a
#      bounded hold of the mutex (_claim_split_locked -> `claim-split-locked`), as the clean and maintenance steps
#      do. A slot given up on lets the walk go on: the next locked child resumes at the next index, carrying the
#      slots already set aside and failed, so the failure limit (hstack#3726) counts across the attempts.
# A lock whose populating process is alive is never stale (_is_stale) and never released by `clean`. A slot this
# session already holds, a claim inside a caller's transaction, and a sparse claim whose cone git would write to the
# SHARED config (_sparse_may_split) keep the whole claim under the mutex, as before.

# shellcheck source=worktree-slot-populating.sh
source "${BASH_SOURCE[0]%/*}/worktree-slot-populating.sh"  # _slot_populating, shared with every reaper

# Exit status of a locked child that took a slot and hands it to its unlocked parent.
CLAIM_SPLIT_HANDOFF_RC=88
# Status of the unlocked half when the slot it finished was set aside or failed: the walk resumes at the next index.
CLAIM_SPLIT_NEXT_RC=89
claim_hold_bound_env_var_name="${repo_env_prefix}_WORKTREE_CLAIM_HOLD_BOUND_SECONDS"
# UNVALIDATED: the longest one locked step of a claim may hold the mutex before it is stopped (status 124). The
# critical section measured 5-10 s at load 225; the bound is the clean step's 300 s, because a sparse claim that
# keeps its whole claim under the mutex (_sparse_may_split) still runs its fetch there.
CLAIM_HOLD_BOUND_SECONDS="$(resolve_first_nonempty_env "$claim_hold_bound_env_var_name" \
  "HSTACK_WORKTREE_CLAIM_HOLD_BOUND_SECONDS" "300")"
CLAIM_SPLIT_UNLOCKED=0    # 1 only in the unlocked parent while it finishes a handed-off slot
CLAIM_SPLIT_START=0       # the slot index the locked child's walk starts at
CLAIM_SPLIT_HANDOFF=""    # where a locked child writes the slot it hands off (set by the parent, proven in the child)
CLAIM_SPLIT_CARRY=""      # the skip reasons and failed slots of the earlier attempts of this claim
CLAIM_SPLIT_ESTIMATE=""   # "<clone|checkout|sparse> <KiB> [<clone source, or cone>]", made before the mutex was taken
CLAIM_SPLIT_ESTIMATE_NOTE=""  # what that estimate printed, said by the locked child where the claim always said it
CLAIM_SPLIT_POPULATOR_PID=""
CLAIM_RESERVED_KIB=""     # the KiB this claim's disk admission charged, recorded as its reservation
# Outside the mutex the home branch is reset with --no-track: its upstream was written into the SHARED git config
# under the mutex (`git worktree add -b`), and concurrent claims writing it again would race on config.lock.
CLAIM_SPLIT_TRACK_FLAG=""
# The state of _claim_try_slot's scope a handed-off slot, and a locked failure step, are rebuilt from.
CLAIM_SPLIT_SCALARS=(agent token sname ld wt_path i last_index reused_existing_claim had_preexisting_worktree
  claim_split_added claim_split_created_branch claim_created_home_branch integrity_ok integrity_failure
  CLAIM_MODE_READ_FAILED pre_probe_branch reset_err MIN_FREE_GIB CLAIM_CLONE_MODE CLAIM_CLONE_SOURCE CLAIM_ADD_FLAG
  WORKTREE_CLAIM_AUTO_CLEAN_REFUSED CLAIM_BASE_COMMIT slot_path CLAIM_STAGE_ADMIN SPARSE_ENABLED SPARSE_ADD_FLAG)
CLAIM_SPLIT_ARRAYS=(slot_skip_reasons claim_failed_slots)
CLAIM_SPLIT_RESULT_SCALARS=(__r__claim_try_slot __r__claim_bring_to_origin_main)
# The only steps `claim-split-locked` runs: a slot's release, quarantine, reservation, or the end of its marker.
CLAIM_SPLIT_LOCKED_STEPS=" _claim_reserve_full_checkout _clone_abandon_slot _claim_refuse_unlinked_worktree _claim_skip_home_branch \
_claim_quarantine_failed_integrity _claim_skip_unsafe_preexisting _claim_stamp_unsafe_preexisting \
_claim_refuse_unreadable_mode _claim_stage_move_out _claim_stage_move_in _claim_stage_settle _claim_split_clear_populating "
CLAIM_SPLIT_MARKERS=(state populating_pid populating_pid_start reserved_kib)

# Print, as shell assignments, each named scalar that is set. Names come from the fixed lists above only.
_claim_split_dump_scalars() {
  local name
  for name in "$@"; do
    eval "[[ -n \"\${${name}+x}\" ]]" || continue
    printf '%s=%q\n' "$name" "${!name}"
  done
}

# Print, as shell assignments, each named array (an empty one as `name=()`).
_claim_split_dump_arrays() {
  local name count
  for name in "$@"; do
    eval "count=\${#${name}[@]}"
    if [[ "$count" -eq 0 ]]; then
      printf '%s=()\n' "$name"
      continue
    fi
    printf '%s=(' "$name"
    eval "printf '%q ' \"\${${name}[@]}\""
    printf ')\n'
  done
}

_claim_split_dump_state() {
  _claim_split_dump_scalars "${CLAIM_SPLIT_SCALARS[@]}" && _claim_split_dump_arrays "${CLAIM_SPLIT_ARRAYS[@]}" SPARSE_DIRS
}

# 1 when this locked claim may hand its slot to the unlocked parent. Runs in _claim_try_slot's scope.
_claim_split_eligible() {
  [[ "${CLAIM_LOCKED_CHILD:-0}" -eq 1 && -n "$CLAIM_SPLIT_HANDOFF" && -n "$CLAIM_SPLIT_POPULATOR_PID" ]] || return 1
  [[ "${reused_existing_claim:-0}" -eq 0 ]] && _sparse_may_split
}

# Write the slot's populating marker: the parent that populates it, its start time, and the KiB reserved.
_claim_split_mark_populating() {
  local start
  start="$(LC_ALL=C TZ=UTC ps -o lstart= -p "$CLAIM_SPLIT_POPULATOR_PID")" && [[ -n "$start" ]] || return 1
  printf '%s\n' "$CLAIM_SPLIT_POPULATOR_PID" > "$ld/populating_pid" &&
    printf '%s\n' "$start" > "$ld/populating_pid_start" &&
    printf '%s\n' "${CLAIM_RESERVED_KIB:-0}" > "$ld/reserved_kib" &&
    printf 'populating\n' > "$ld/state"
}

# Clear the marker, `state` first: once it is gone the slot no longer reads populating, and until it is gone the
# fields that interpret it stay. Runs under the mutex. Returns 1 on the first failed removal, naming it (hstack#5698).
_claim_split_clear_populating() {
  local marker
  for marker in "${CLAIM_SPLIT_MARKERS[@]}"; do
    rm -f "$ld/$marker" && continue
    echo "ERROR: worktree-claim: cannot remove '${ld}/${marker}' of slot '${sname}'; the claim stops before its exports and the rest of the marker is kept for diagnosis (hstack#5698)." >&2
    return 1
  done
}

# In _claim_create_worktree's scope, once this claim added the slot's worktree: it is not pre-existing (a legacy
# quarantine moved the old one away), and a split claim defers its populate (_claim_split_populate), which then runs
# wherever the slot is finished. Returns 0 when the populate is deferred.
_claim_split_defer_populate() {
  claim_split_created_branch="$claim_created_home_branch" had_preexisting_worktree=0
  _claim_split_eligible || return 1
  claim_split_added=1
}

# A same-token claim of a slot whose populating marker an earlier claim of this session left (hstack#5683): exporting
# it would hand over a tree whose populate, reset or `git clean -fdx` may never have run. The marker is read on its
# own, not through the populator's liveness: a populator that died left an unfinished tree, not a ready one
# (hstack#5698). Refuse; a quarantined lock (fail_reason) is not this case. Runs in _claim_try_slot's scope; returns
# 1, having stopped the claim, on that refusal.
_claim_refuse_own_populating_slot() {
  local held=""
  [[ -f "$ld/state" && ! -f "$ld/fail_reason" ]] || return 0
  held="$(<"$ld/token")" || return 0
  [[ "$held" == "$token" ]] || return 0
  __r__claim_try_slot=1
  if _slot_populating "$ld"; then
    echo "ERROR: worktree-claim: slot '${sname}' is still being populated by an earlier claim of this session (lock '${ld}'); nothing was exported. Claim again once that claim has finished (hstack#5683)." >&2
    return 1
  fi
  echo "ERROR: worktree-claim: slot '${sname}' has an unfinished claim of this session at '${ld}' whose populating process ended before it finished; nothing was exported. Inspect '${ld}/state' and '${WORKTREE_ROOT}/${sname}', then release the slot (worktree-claim.sh release ${sname}) or let its lock go stale (hstack#5698)." >&2; return 1
}

# Locked child, in _claim_try_slot's scope, once the slot's lock is taken and its worktree added: stamp the agent,
# mark the slot populating, record the scope for the parent and stop with CLAIM_SPLIT_HANDOFF_RC. Returns 1 (finish
# under the mutex, as before) when the claim may not split or its record cannot be written.
_claim_split_hands_off() {
  _claim_split_eligible || return 1
  if ! _claim_stamp_agent; then
    __r__claim_try_slot=1
    return 0
  fi
  if ! _claim_split_mark_populating || ! _claim_split_dump_state > "$CLAIM_SPLIT_HANDOFF"; then
    echo "WARNING: worktree-claim: cannot record the hand-off of slot '${sname}' (lock '${ld}', hand-off file '${CLAIM_SPLIT_HANDOFF}'); it is finished under the mutex instead (hstack#5683)." >&2
    return 1  # the marker stays until _claim_try_slot_finish clears it, after the populate (hstack#5698)
  fi
  echo "NOTE: worktree-claim: slot '${sname}' taken under the mutex in ${SECONDS} s; it is populated outside it (hstack#5683)." >&2
  __r__claim_try_slot="$CLAIM_SPLIT_HANDOFF_RC"
  return 0
}

# A slot's failure step: run in place under the mutex the caller holds, or, in the unlocked parent, under a bounded
# hold of its own (`claim-split-locked`). The step's verdicts (__r__ values, skip reasons, failed slots) come back
# into the caller's scope. A step that could not complete stops the claim.
_claim_split_locked() {
  local rc=0 state="" result=""
  if [[ "$CLAIM_SPLIT_UNLOCKED" -ne 1 ]]; then
    "$@" || rc=$?
    return "$rc"
  fi
  if ! state="$(mktemp "${TMPDIR:-/tmp}/hstack-claim-split.XXXXXX")" || ! result="$(mktemp "${TMPDIR:-/tmp}/hstack-claim-split.XXXXXX")" \
     || ! _claim_split_dump_state > "$state"; then
    _claim_split_incomplete "$1" "its state file could not be written under ${TMPDIR:-/tmp}"
    rm -f "$state" "$result"
    return 1
  fi
  python3 "$_wc_dir/worktree_mutation_lock.py" --exec-bounded "$CLAIM_HOLD_BOUND_SECONDS" \
    "$BASH" "$_wc_entry" claim-split-locked "$state" "$result" "$@" >&2 || rc=$?
  if [[ -s "$result" ]]; then
    source "$result"
  else
    _claim_split_incomplete "$1" "the locked step exited ${rc} without its result (124: it held the mutex past ${claim_hold_bound_env_var_name}=${CLAIM_HOLD_BOUND_SECONDS} s)"
    rc=1
  fi
  rm -f "$state" "$result"
  return "$rc"
}

_claim_split_incomplete() {
  echo "ERROR: worktree-claim: the locked step '$1' for slot '${sname}' did not complete: $2. The claim stops; inspect '${wt_path}' and its lock '${ld}' (hstack#5683)." >&2
  __r__claim_try_slot=1
}

# ``claim-split-locked <state> <result> <step> [args]``: internal, always under the mutex (the entry point takes it).
# Rebuilds the slot's scope from STATE, runs one STEP of CLAIM_SPLIT_LOCKED_STEPS, and writes
# its verdicts to RESULT. Refuses a step it does not know, and a slot whose lock names another claim token.
cmd_claim_split_locked() {
  local state="$1" result="$2" fn="$3" rc=0
  shift 3
  if [[ "$CLAIM_SPLIT_LOCKED_STEPS" != *" ${fn} "* ]]; then
    echo "ERROR: worktree-claim: claim-split-locked runs only a step of CLAIM_SPLIT_LOCKED_STEPS, not '${fn}'." >&2
    return 2
  fi
  local agent token sname ld wt_path i last_index reused_existing_claim had_preexisting_worktree claim_split_added
  local claim_split_created_branch claim_created_home_branch integrity_ok integrity_failure pre_probe_branch reset_err
  local __r__claim_try_slot='' __r__claim_bring_to_origin_main='' slot_path=''
  local -a slot_skip_reasons=() claim_failed_slots=()
  source "$state"
  _claim_split_owns_slot || return 1
  "$fn" "$@" || rc=$?
  { _claim_split_dump_scalars "${CLAIM_SPLIT_RESULT_SCALARS[@]}" && _claim_split_dump_arrays "${CLAIM_SPLIT_ARRAYS[@]}"; } > "$result"
  return "$rc"
}

# The lock of the slot a failure step acts on still carries this claim's token (it was taken by this claim and a
# populating lock is never reclaimed, so anything else is a defect to stop on, not to act through).
_claim_split_owns_slot() {
  local held=""
  [[ -d "$ld" ]] || return 0   # a step that runs after the lock was released (a removal that failed half-way)
  if ! held="$(<"$ld/token")" || [[ "$held" != "$token" ]]; then
    echo "ERROR: worktree-claim: slot '${sname}': its lock '${ld}' no longer carries this claim's token; nothing was changed (hstack#5683)." >&2
    return 1
  fi
}

# Unlocked parent: the disk estimate of this claim, before the mutex (36-41 s at load 225), in CLAIM_SPLIT_ESTIMATE. One
# that cannot be made is left empty: the locked child estimates, printing the cause and auditing an urgent attempt.
_claim_split_pre_estimate() {
  local out="" notes=""
  CLAIM_SPLIT_ESTIMATE="" CLAIM_SPLIT_ESTIMATE_NOTE=""
  if ! notes="$(mktemp "${TMPDIR:-/tmp}/hstack-claim-estimate.XXXXXX")"; then
    echo "NOTE: worktree-claim: no file for the estimate's notes under ${TMPDIR:-/tmp}; the claim estimates under the mutex, as before (hstack#5683)." >&2
    return 0
  fi
  if out="$(_claim_split_estimate_now "${@:2}" 2>"$notes")"; then
    CLAIM_SPLIT_ESTIMATE="$out"
    CLAIM_SPLIT_ESTIMATE_NOTE="$(<"$notes")" || CLAIM_SPLIT_ESTIMATE_NOTE="(the estimate's notes could not be read back from '${notes}')"
  elif [[ -s "$notes" ]]; then
    echo "WARNING: worktree-claim: the disk estimate before the mutex failed, so the claim estimates again under the mutex (hstack#5683). The failed estimate said:" >&2
    cat "$notes" >&2 || echo "WARNING: worktree-claim: its notes in '${notes}' cannot be read back." >&2
  fi
  rm -f "$notes"
}

_claim_split_estimate_now() {
  local agent="" checkout_kib=""
  _claim_parse_args "$@" && _sparse_load && _sparse_apply_claim_request || return 1
  _claim_real_checkout_kib || return 1
  [[ "$SPARSE_ENABLED" -eq 0 ]] || CLAIM_CLONE_MODE=sparse CLAIM_CLONE_SOURCE="${SPARSE_DIRS[*]}"
  printf '%s %s %s\n' "$CLAIM_CLONE_MODE" "$checkout_kib" "$CLAIM_CLONE_SOURCE"
}

# Locked child, in _claim_real_checkout_kib's scope: take the parent's estimate instead of making it under the mutex.
# Returns 1 (estimate here) when there is none, it is malformed (said), or it is another mode's or cone's.
_claim_split_take_estimate() {
  local mode="" kib="" source=""
  [[ "${CLAIM_LOCKED_CHILD:-0}" -eq 1 && -n "$CLAIM_SPLIT_ESTIMATE" ]] || return 1
  read -r mode kib source <<< "$CLAIM_SPLIT_ESTIMATE"
  _sparse_take_estimate_mode || return 1
  if [[ ! "$kib" =~ ^[0-9]+$ || ! "$mode" =~ ^(clone|checkout)$ || ( "$mode" == clone && -z "$source" ) ]]; then
    echo "WARNING: worktree-claim: the estimate made before the mutex ('${CLAIM_SPLIT_ESTIMATE}') is malformed; estimating again under it (hstack#5683)." >&2
    return 1
  fi
  CLAIM_CLONE_MODE="$mode" CLAIM_CLONE_SOURCE="$source" CLAIM_ADD_FLAG="$SPARSE_ADD_FLAG" checkout_kib="$kib"
  [[ -z "$CLAIM_SPLIT_ESTIMATE_NOTE" ]] || printf '%s\n' "$CLAIM_SPLIT_ESTIMATE_NOTE" >&2
  [[ "$mode" != clone ]] || CLAIM_ADD_FLAG="--no-checkout"
}

# Locked child, in _claim_disk_admission's scope: subtract from free_kib the KiB reserved by every claim still
# populating outside the mutex on the filesystem this claim writes to, whatever repository it claims for: the floor
# is the filesystem's (hstack#5698). Returns 1 (the claim is refused: an unprovable bound never admits) when the lock
# directory cannot be listed, or a live reservation or its filesystem cannot be read.
_claim_split_subtract_inflight() {
  local lock reserved total=0 count=0 locks="${LOCK_PREFIX%/*}" device=""
  slot_populating_lock_dir_readable "$locks" "$WORKTREE_ROOT" || return 1
  device="$(_claim_split_device "$WORKTREE_ROOT")" || return 1
  for lock in "$locks"/hstack-worktree-*.lock; do
    [[ "$lock" != "${skip_reservation:-}" ]] || continue  # a claim's own reservation, when it re-admits itself
    _slot_populating "$lock" || continue
    _claim_split_same_device "$lock" "$device" || { [[ $? -eq 1 ]] && continue; return 1; }
    reserved="$(_claim_split_reservation "$lock")" || { [[ $? -eq 1 ]] && continue; return 1; }
    total=$(( total + 10#$reserved ))
    count=$(( count + 1 ))
  done
  [[ "$total" -gt 0 ]] || return 0
  free_kib=$(( free_kib > total ? free_kib - total : 0 ))
  where+=" (after the $(_admission_kib_as_size "$total") reserved by ${count} claim(s) still populating their slots)"
}

# Print the KiB the claim populating under LOCK reserved; 1 when that claim finished meanwhile (`state` is written last
# and cleared first), 2 (said) when it cannot be read while the slot still reads populating (hstack#5698).
_claim_split_reservation() {
  local lock="$1" reserved=""
  if [[ -f "$lock/reserved_kib" ]] && reserved="$(cat -- "$lock/reserved_kib")" && [[ "$reserved" =~ ^[0-9]+$ ]]; then
    [[ -f "$lock/state" ]] || return 1  # cleared after the populating read: `reserved_kib` goes last
    printf '%s\n' "$reserved"
    return 0
  fi
  _slot_populating "$lock" || return 1
  echo "ERROR: worktree-claim: the reservation of the claim still populating under '${lock}' cannot be read (reserved_kib '${reserved}'), so the free space left for this claim cannot be proven. Nothing was claimed (hstack#5683)." >&2
  return 2
}

# The device id of the filesystem holding PATH's nearest existing ancestor (through a symlink: where files land).
_claim_split_device() {
  local probe
  probe="$(_admission_nearest_existing_dir "$1")" || return 1
  case "$(uname -s)" in Darwin|*BSD) stat -L -f %d "$probe" && return 0 ;; *) stat -L -c %d "$probe" && return 0 ;; esac
  echo "ERROR: worktree-claim: cannot read the filesystem of '${probe}' (for '$1'), so the reservations sharing it cannot be counted. Nothing was claimed (hstack#5698)." >&2
  return 1
}

# 0 when the slot LOCK reserves on filesystem DEVICE, 1 on another one, 2 (said) when that cannot be read.
_claim_split_same_device() {
  local lock="$1" path="" peer=""
  if [[ ! -f "$lock/worktree_path" ]] || ! path="$(cat -- "$lock/worktree_path")" || [[ -z "$path" ]] \
     || ! peer="$(_claim_split_device "$path")"; then
    _slot_populating "$lock" || return 1  # released or finished meanwhile
    echo "ERROR: worktree-claim: cannot tell which filesystem the claim still populating under '${lock}' reserves on (worktree_path '${path}'); refusing admission to '${WORKTREE_ROOT}' (hstack#5698)." >&2
    return 2
  fi
  [[ "$peer" == "$2" ]]
}

# Locked child, in cmd_claim's scope (from _claim_admit_scan): the earlier attempts' skip reasons and failed slots.
_claim_split_resume() {
  [[ "${CLAIM_LOCKED_CHILD:-0}" -eq 1 && -n "$CLAIM_SPLIT_CARRY" && -s "$CLAIM_SPLIT_CARRY" ]] || return 0
  source "$CLAIM_SPLIT_CARRY"
}

# Locked child, after the scan bound is known: a walk that resumes past failed slots stops at the failure limit.
_claim_split_resume_limit() {
  [[ "$CLAIM_SPLIT_START" -gt 0 ]] || return 0
  local i=$(( CLAIM_SPLIT_START - 1 ))
  _claim_below_failure_limit
}

# Unlocked parent: locked children until one claims, refuses, or hands a slot off; then finish that slot outside the
# mutex, and resume the walk at the next index when it was set aside or failed. $1 is the exhaustion-report file.
_claim_split_walk() {
  local report="$1" rc=0
  shift
  CLAIM_SPLIT_START=0
  : > "$CLAIM_SPLIT_CARRY"
  while :; do
    rc=0
    : > "$CLAIM_SPLIT_HANDOFF"
    _claim_locked_child "$report" "$@" || rc=$?
    [[ "$rc" -eq "$CLAIM_SPLIT_HANDOFF_RC" ]] || break
    rc=0
    _claim_split_finish "$@" || rc=$?
    [[ "$rc" -eq "$CLAIM_SPLIT_NEXT_RC" ]] || break
  done
  if [[ "$rc" -eq 124 ]]; then
    echo "ERROR: worktree-claim: the locked step of this claim held the mutex past ${claim_hold_bound_env_var_name}=${CLAIM_HOLD_BOUND_SECONDS} s and was stopped; nothing was exported. A slot it took keeps its lock until it goes stale (hstack#5683)." >&2
  fi
  return "$rc"
}

# Unlocked parent: finish the slot the locked child handed off, from its recorded scope. Returns 0 (claimed, the
# exports printed), the claim's refusal status, or CLAIM_SPLIT_NEXT_RC with the walk's carry written.
_claim_split_finish() {
  local agent token sname ld wt_path i last_index reused_existing_claim had_preexisting_worktree claim_split_added
  local claim_split_created_branch claim_created_home_branch=0 __r__claim_try_slot='' finish_rc=0 slot_path=''
  local CLAIM_SPLIT_UNLOCKED=1 CLAIM_SPLIT_TRACK_FLAG="--no-track" CLAIM_CHECKOUT_REQUEST=""
  local WORKTREE_CLAIM_AUTO_CLEAN_REFUSED=0  # a slot's earlier veto of the automatic cleanup, carried on
  local -a slot_skip_reasons=() claim_failed_slots=()
  _claim_parse_args "${@:2}" || return 1   # the --sparse/--full request the exports name; the agent comes next
  source "$CLAIM_SPLIT_HANDOFF"
  claim_created_home_branch="$claim_split_created_branch"
  _claim_try_slot_finish || finish_rc=$?
  [[ "$__r__claim_try_slot" != 0 ]] || return 0
  [[ -z "$__r__claim_try_slot" ]] || return "$__r__claim_try_slot"
  [[ "$finish_rc" -eq 0 ]] || return "$finish_rc"
  CLAIM_SPLIT_START=$(( i + 1 ))
  if ! { _claim_split_dump_scalars WORKTREE_CLAIM_AUTO_CLEAN_REFUSED \
         && _claim_split_dump_arrays "${CLAIM_SPLIT_ARRAYS[@]}"; } > "$CLAIM_SPLIT_CARRY"; then
    echo "ERROR: worktree-claim: cannot write the walk's carry file '${CLAIM_SPLIT_CARRY}'; nothing was claimed." >&2
    return 1
  fi
  return "$CLAIM_SPLIT_NEXT_RC"
}

# Populate the slot whose populate a split claim deferred (clone mode), in the unlocked parent or, when the hand-off
# could not be recorded, under the mutex; a populate that fails, and whose full-checkout fallback fails or does not
# fit, abandons the slot (_claim_clone_populate) and stops the claim.
_claim_split_populate() {
  [[ "${claim_split_added:-0}" -eq 1 ]] || return 0
  local claim_created_home_branch="$claim_split_created_branch"
  _claim_split_touch
  _claim_clone_populate && return 0
  __r__claim_try_slot=1
  return 1
}

# Refresh the slot's heartbeat between slow steps, so a long populate never reads stale.
_claim_split_touch() {
  [[ -z "${ld:-}" || ! -f "$ld/heartbeat" ]] || touch "$ld/heartbeat"
}
