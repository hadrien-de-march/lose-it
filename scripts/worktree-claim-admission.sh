# shellcheck shell=bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# shellcheck source=worktree-claim-sparse.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-sparse.sh"
# shellcheck source=worktree-claim-urgent.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-urgent.sh"
# shellcheck source=worktree-claim-budget.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-budget.sh"
# worktree-claim helpers: what bounds a claim (hstack#3309). Sourced by worktree-claim.sh.
#
# A claim used to be bounded by a per-name slot count (POOL_SIZE, default 5). Nothing justified the number, an
# agent defeated it by choosing another name, and it refused real work on a host with room to spare. The
# resource that count stood in for is DISK, so disk is what admits a claim now:
#   * <PREFIX>_WORKTREE_POOL_SIZE / HSTACK_WORKTREE_POOL_SIZE is an explicit OPT-IN cap. Unset (the default) a
#     claim takes the lowest slot index of its agent that is free, however many exist.
#   * <PREFIX>_WORKTREE_MIN_FREE_GIB / HSTACK_WORKTREE_MIN_FREE_GIB (default DEFAULT_MIN_FREE_GIB) is the free
#     space that must REMAIN on the worktree root's filesystem after the claim's fresh checkout.
#
# The cost of a claim is ESTIMATED BEFORE anything is created (the blob bytes of origin/main's tree), not
# measured after a `git worktree add`: a refusal that precedes every mutation has no half-made slot to roll
# back, and a checkout started on a nearly full disk is exactly what leaves a half-written tree behind.
# Everything here runs in cmd_claim's scope and reads/sets its locals (agent, disk_refusal, last_index).

POOL_LABEL="pool size: ${POOL_SIZE:-}"
POOL_BUMP_HINT=" or bump ${pool_size_env_var_name:-HSTACK_WORKTREE_POOL_SIZE} to grow the pool"
if [[ -z "${POOL_SIZE:-}" ]]; then
  POOL_LABEL="no per-name cap"
  POOL_BUMP_HINT=""
fi
# UNVALIDATED: a display bound so a refusal on a host with hundreds of idle slots stays interactive; the
# slots beyond it are counted, not sized.
ADMISSION_RECLAIMABLE_MAX_SIZED=30
ADMISSION_RECLAIMABLE_SHOWN=5

# How many slots one claim may fail to PREPARE before it stops walking (hstack#3726). On 2026-10-29 a git wrapper
# made every fresh slot fail its post-condition; each failure was quarantined and the walk went on to the next
# index, ~370 of them in 56 minutes under the host-wide mutation mutex. When slot after slot fails, the fault is
# the host or the tools, and more slots cannot fix it. Counted: a slot this claim took and could not turn into a
# clean tree on its home branch (an integrity-reset or post-condition failure, a pre-existing worktree unsafe to
# reset; both are quarantined). Not counted, and not a reset of the count either: a slot something holds (a live
# owner, a held or unsafe stale lock, another agent's name, a regular clone, a legacy quarantine, another pool
# root's branch). A claimed slot ends the walk, so the count is of failures in a row. A `git worktree add`
# failure or a failed quarantine already ends the claim at once.
# UNVALIDATED: 3, enough to step past one or two genuinely broken slots; nothing measured picks a better number.
DEFAULT_MAX_FAILED_SLOTS=3
max_failed_env_var_name="${repo_env_prefix}_WORKTREE_MAX_FAILED_SLOTS"
MAX_FAILED_SLOTS="$(resolve_first_nonempty_env "$max_failed_env_var_name" "HSTACK_WORKTREE_MAX_FAILED_SLOTS" "$DEFAULT_MAX_FAILED_SLOTS")"

# Refuse a malformed cap or floor loudly instead of letting bash arithmetic fail somewhere inside the scan.
_admission_validate_config() {
  _sparse_load || return 1
  _sparse_apply_claim_request || return 1
  if [[ -n "$POOL_SIZE" && ! "$POOL_SIZE" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: worktree-claim: ${pool_size_env_var_name} (or HSTACK_WORKTREE_POOL_SIZE) must be a positive whole number, or unset for no per-name cap; got '${POOL_SIZE}'. Nothing was claimed." >&2
    return 1
  fi
  # At most 6 digits, so the floor's KiB arithmetic never wraps (hstack#4582, review of 61f946dcf).
  if [[ ! "$MIN_FREE_GIB" =~ ^[0-9]{1,6}$ ]]; then
    echo "ERROR: worktree-claim: ${min_free_env_var_name} (or HSTACK_WORKTREE_MIN_FREE_GIB) must be a whole number of GiB of at most 6 digits (0 = only require the checkout itself to fit); got '${MIN_FREE_GIB}'. Nothing was claimed." >&2
    return 1
  fi
  _claim_floor_guard || return 1
  if [[ ! "$MAX_FAILED_SLOTS" =~ ^[1-9][0-9]{0,5}$ ]]; then
    echo "ERROR: worktree-claim: ${max_failed_env_var_name} (or HSTACK_WORKTREE_MAX_FAILED_SLOTS) must be a whole number from 1 to 999999, the slots one claim may fail to prepare before it stops (default ${DEFAULT_MAX_FAILED_SLOTS}); got '${MAX_FAILED_SLOTS}'. Nothing was claimed." >&2
    return 1
  fi
  return 0
}

# Record a slot this claim took but could not prepare, with why. Runs in cmd_claim's scope (claim_failed_slots).
_claim_note_failed_slot() {
  claim_failed_slots+=("  - ${sname}: $1")
}

# After each slot of cmd_claim's walk: carry on while fewer than MAX_FAILED_SLOTS slots failed, else say which
# failed and why and return 1, so the claim ends now instead of holding the mutation mutex for the rest of the walk.
_claim_below_failure_limit() {
  local failed="${#claim_failed_slots[@]}" noun=slots untried="slot indices $(( i + 1 ))..${last_index} were not tried"
  [[ "$failed" -lt "$MAX_FAILED_SLOTS" ]] && return 0
  [[ "$failed" -ne 1 ]] || noun=slot
  if [[ "$i" -ge "$last_index" ]]; then
    untried="no slot index was left to try"
  elif [[ $(( i + 1 )) -eq "$last_index" ]]; then
    untried="slot index ${last_index} was not tried"
  fi
  echo "ERROR: worktree-claim: claim for agent '${agent}' STOPPED EARLY: ${failed} ${noun} in a row could not be prepared (the limit is ${MAX_FAILED_SLOTS}, ${max_failed_env_var_name}); ${untried} and nothing was claimed. When slot after slot fails, the fault is the host or its tools, not the slots: fix it before claiming again. Slots something holds (a live owner, a held lock, another pool's branch) are skipped without counting. The slots that failed:" >&2
  printf '%s\n' "${claim_failed_slots[@]}" >&2
  return 1
}

# The worktree root may not exist yet on a first claim: read the filesystem of its nearest existing ancestor.
_admission_nearest_existing_dir() {
  local probe="$1"
  while [[ ! -d "$probe" && "$probe" != "/" && "$probe" != "." ]]; do
    probe="$(dirname "$probe")"
  done
  if [[ ! -d "$probe" ]]; then
    echo "ERROR: worktree-claim: no existing directory on the path of the worktree root '$1' to read free disk space from. Nothing was claimed." >&2
    return 1
  fi
  printf '%s\n' "$probe"
}

# Free KiB on the filesystem holding the worktree root. `df -Pk` is POSIX on BSD and GNU; the row is parsed on
# its `NN%` Capacity column so a filesystem or mount point containing spaces cannot shift the columns.
_admission_free_kib() {
  local probe df_out row df_out_diag
  probe="$(_admission_nearest_existing_dir "$WORKTREE_ROOT")" || return 1
  if ! _worktree_capture df_out df_out_diag df -Pk "$probe"; then
    echo "ERROR: worktree-claim: cannot read free disk space for the worktree root '${WORKTREE_ROOT}': 'df -Pk ${probe}' failed: ${df_out_diag}. Nothing was claimed." >&2
    return 1
  fi
  row="$(printf '%s\n' "$df_out" | tail -n 1)"
  if [[ ! "$row" =~ ([0-9]+)[[:space:]]+([0-9]+)[[:space:]]+([0-9]+)[[:space:]]+([0-9]+)% ]]; then
    echo "ERROR: worktree-claim: 'df -Pk ${probe}' printed no Used/Available/Capacity columns I can read: '${row}'. Nothing was claimed." >&2
    return 1
  fi
  printf '%s\n' "${BASH_REMATCH[3]}"
}

# KiB a fresh checkout will occupy: the blob bytes of origin/main's tree, the ref `git worktree add` starts a
# slot from. Block rounding and later build output are not counted; the free-space floor is the margin for both.
_admission_checkout_kib() {
  local listing bytes listing_diag
  if ! _worktree_capture listing listing_diag git -C "$REPO" ls-tree -r -l origin/main; then
    echo "ERROR: worktree-claim: cannot size a fresh checkout: 'git -C ${REPO} ls-tree -r -l origin/main' failed: ${listing_diag}. Nothing was claimed." >&2
    return 1
  fi
  if ! bytes="$(printf '%s\n' "$listing" | LC_ALL=C awk '$4 ~ /^[0-9]+$/ { total += $4 } END { printf "%.0f", total }')" || [[ ! "$bytes" =~ ^[0-9]+$ ]]; then
    echo "ERROR: worktree-claim: cannot total the blob sizes of origin/main in ${REPO}. Nothing was claimed." >&2
    return 1
  fi
  printf '%s\n' $(( (bytes + 1023) / 1024 ))
}

_admission_kib_as_gib() {
  LC_ALL=C awk -v kib="$1" 'BEGIN { printf "%.1f", kib / 1048576 }'
}

# A slot's size for the reclaim list: GiB from one GiB up, whole MiB below it.
_admission_kib_as_size() {
  LC_ALL=C awk -v kib="$1" 'BEGIN { if (kib >= 1048576) printf "%.1f GiB", kib / 1048576; else printf "%.0f MiB", kib / 1024 }'
}

# Set disk_refusal (a sentence) when MIN_FREE_GIB would not remain free after a fresh checkout. Returns 1 only
# when free space or the checkout size could not be READ: an unprovable bound refuses the claim, it never
# waves it through.
_claim_disk_admission() {
  local free_kib checkout_kib floor_kib=$(( 10#$MIN_FREE_GIB * 1024 * 1024 )) where="on the filesystem holding '${WORKTREE_ROOT}'"
  free_kib="$(_admission_free_kib)" || return 1
  ADMISSION_FREE_KIB="$free_kib"  # the reading this decision used, for the urgent audit line (hstack#4582)
  _claim_split_subtract_inflight || return 1  # claims still populating outside the mutex (hstack#5683)
  CLAIM_CLONE_MODE="checkout" CLAIM_ADD_FLAG="$SPARSE_ADD_FLAG" CLAIM_CLONE_SOURCE=""
  if [[ "$free_kib" -lt "$floor_kib" ]]; then
    disk_refusal="free space ${where} is $(_admission_kib_as_gib "$free_kib") GiB, already below the $(( 10#$MIN_FREE_GIB )) GiB floor"
    return 0
  fi
  _claim_real_checkout_kib || return 1  # hstack#4843: a copy-on-write clone claim is charged what it writes
  CLAIM_RESERVED_KIB="$checkout_kib"     # recorded in the slot's populating marker (hstack#5683)
  if [[ $(( free_kib - checkout_kib )) -lt "$floor_kib" ]]; then
    disk_refusal="free space ${where} is $(_admission_kib_as_gib "$free_kib") GiB and a fresh checkout${CLAIM_CLONE_SOURCE:+ cloned from ${CLAIM_CLONE_SOURCE}} takes about $(_admission_kib_as_size "$checkout_kib"), which would leave less than the $(( 10#$MIN_FREE_GIB )) GiB floor"
  fi
  return 0
}

# Every name something already holds for AGENT: a slot directory, a lock directory or a worktree-home/ branch
# (git's branch namespace is shared by every pool root of the repo). One name per line; names that merely share
# the prefix (a different agent called `<agent>-fix`) are filtered by _slot_index_of.
_agent_slot_names() {
  local agent="$1" path refs ref refs_diag
  for path in "${WORKTREE_ROOT}/${agent}" "${WORKTREE_ROOT}/${agent}"-[0-9]*; do
    if [[ -e "$path" ]]; then basename "$path"; fi
  done
  for path in "$(_lock_dir "$agent")" "${LOCK_PREFIX}-${agent}"-[0-9]*.lock; do
    if [[ -d "$path" ]]; then _slot_from_lock_dir "$path"; fi
  done
  if ! _worktree_capture refs refs_diag git -C "$REPO" for-each-ref --format='%(refname)' "refs/heads/worktree-home/${agent}" "refs/heads/worktree-home/${agent}-*"; then
    echo "ERROR: worktree-claim: cannot list the worktree-home/ branches of '${agent}' in ${REPO}: ${refs_diag}. Nothing was claimed." >&2
    return 1
  fi
  while IFS= read -r ref; do
    if [[ -n "$ref" ]]; then printf '%s\n' "${ref#refs/heads/worktree-home/}"; fi
  done <<< "$refs"
  return 0
}

# The claiming agent is recorded against the home branch, so it survives releasing a lock/worktree.
# A missing key is a legacy slot; other git failures must not silently hide a slot from the listing.
_slot_declared_agent() {
  local name="$1" owner rc owner_diag
  if _worktree_capture owner owner_diag git -C "$REPO" config --get "branch.worktree-home/${name}.hstack-agent"; then
    printf '%s\n' "$owner"
    return 0
  else
    rc=$?
  fi
  [[ "$rc" -eq 1 ]] && return 0
  echo "ERROR: worktree-claim: cannot read agent identity for '${name}': ${owner_diag}" >&2
  return 2
}

# Physical names collide: agent fix's slot 2693 and agent fix-2693's slot zero have the same spelling.
# Listings honor recorded identity; admission still scans every occupied name, whichever agent owns it.
_slot_index_of() {
  local agent="$1" name="$2" mode="${3:-attributed}" owner
  if [[ "$mode" == "attributed" ]]; then
    owner="$(_slot_declared_agent "$name")" || return 2
    [[ -z "$owner" || "$owner" == "$agent" ]] || return 1
  fi
  if [[ "$name" == "$agent" ]]; then
    echo 0
  elif [[ "$name" =~ ^${agent}-([0-9]+)$ ]]; then
    echo $(( 10#${BASH_REMATCH[1]} ))
  else
    return 1
  fi
}

# Sorted, de-duplicated indices of the slots AGENT already holds, one per line (nothing when it holds none).
_agent_slot_indices() {
  local names name idx rc all=""
  names="$(_agent_slot_names "$1")" || return 1
  while IFS= read -r name; do
    if idx="$(_slot_index_of "$1" "$name" "${2:-attributed}")"; then
      all+="${idx}"$'\n'
    else
      rc=$?
      [[ "$rc" -eq 1 ]] || return "$rc"
    fi
  done <<< "$names"
  printf '%s' "$all" | sort -un
}

# The last slot index a claim for AGENT must try. Capped: POOL_SIZE - 1, as before. Uncapped: one past the
# highest index anything holds, which is free in every namespace by construction.
_claim_scan_bound() {
  local indices idx highest=-1
  if [[ -n "$POOL_SIZE" ]]; then
    echo $(( POOL_SIZE - 1 ))
    return 0
  fi
  indices="$(_agent_slot_indices "$1" occupied)" || return 1
  while IFS= read -r idx; do
    if [[ -n "$idx" && "$idx" -gt "$highest" ]]; then highest="$idx"; fi
  done <<< "$indices"
  echo $(( highest + 1 ))
}

# Validate the cap and floor, check disk admission and fix the last slot index to try. last_index=-1 skips the
# slot scan (a disk refusal); __r__claim_admit is the rc cmd_claim returns when the bound could not be proven.
_claim_admit_scan() {
  local config_rc=0 disk_rc=0
  ADMISSION_FREE_KIB="" URGENT_AUDIT_FLOOR=""
  { _admission_validate_config && _claim_urgent_floor; } || config_rc=$?
  [[ "$config_rc" -ne 0 ]] || _claim_disk_admission || disk_rc=$?
  _claim_split_resume  # a walk resumed past slots set aside or failed (hstack#5683)
  # Every urgent attempt is audited, whatever stopped it: a malformed knob or an unreadable disk check (hstack#4582).
  if ! _claim_urgent_record "$config_rc" "$disk_rc" || [[ "$config_rc" -ne 0 || "$disk_rc" -ne 0 ]]; then
    __r__claim_admit=1
    return 0
  fi
  if [[ -n "$disk_refusal" ]]; then
    last_index=-1
    return 0
  fi
  if ! last_index="$(_claim_scan_bound "$agent")" || ! _claim_split_resume_limit; then
    __r__claim_admit=1
  fi
  return 0
}

# The headline of a claim refused for disk, and the ways out.
_claim_report_disk_refusal() {
  echo "ERROR: worktree-claim: claim for agent '${agent}' REFUSED by disk admission: ${disk_refusal}. Nothing was claimed." >&2
  echo "To proceed, free disk:" >&2
  echo "  * Audit and auto-free every safe idle slot: bash ${_wc_entry} clean --auto-safe" >&2
  echo "  * List current claims:                      bash ${_wc_entry} list ${agent}" >&2
  echo "  * Release one idle slot once its owner is confirmed gone: bash ${_wc_entry} release <slot-name> --force" >&2
  echo "  * The floor itself is ${min_free_env_var_name} (whole GiB, default ${DEFAULT_MIN_FREE_GIB}); it may be raised, and only the operator lowers it (${floor_override_env_var_name})." >&2
  _claim_urgent_refusal_hint
  return 0
}

# Idle slots the auto-safe cleanup KEPT (stale heartbeat, carrying work or unreadable), read from that cleanup's
# own `slot=… class=… action=keep … stale=true … path=…` report lines. Sets ADMISSION_IDLE_ROWS to
# `<kib|?>\t<slot>\t<path>` rows (largest first) and ADMISSION_IDLE_UNSIZED to the idle slots beyond the sizing
# bound. A size not read within the claim's limit is `?`. Called in place, never in a subshell.
_admission_collect_idle_slots() {
  local line name path du_out kib sized=0 du_out_diag
  ADMISSION_IDLE_ROWS="" ADMISSION_IDLE_UNSIZED=0
  while IFS= read -r line; do
    [[ "$line" =~ ^slot=([^[:space:]]+)[[:space:]]+class=(needs-human-review|safe-free)[[:space:]]+action=keep ]] || continue
    name="${BASH_REMATCH[1]}"
    [[ "$line" == *" stale=true "* && "$line" =~ [[:space:]]path=([^[:space:]]+) ]] || continue
    path="${BASH_REMATCH[1]}"
    if [[ "$sized" -ge "$ADMISSION_RECLAIMABLE_MAX_SIZED" ]]; then
      ADMISSION_IDLE_UNSIZED=$(( ADMISSION_IDLE_UNSIZED + 1 ))
      continue
    fi
    sized=$(( sized + 1 ))
    kib="?"
    _claim_limit_left 0 0
    if [[ "$CLAIM_LEFT" -gt 0 ]] && _worktree_capture du_out du_out_diag _claim_run_for "$CLAIM_LEFT" du -sk -- "$path"; then
      kib="${du_out%%[[:space:]]*}"
    fi
    [[ "$kib" =~ ^[0-9]+$ ]] || kib="?"
    ADMISSION_IDLE_ROWS+="${kib}"$'\t'"${name}"$'\t'"${path}"$'\n'
  done <<< "$1"
  ADMISSION_IDLE_ROWS="$(printf '%s' "$ADMISSION_IDLE_ROWS" | sort -rn)"
  return 0
}

# After a disk refusal the cleanup could not undo: name the largest idle slots a human could release.
_admission_report_reclaimable() {
  local kib name path shown=0 size
  _admission_collect_idle_slots "$1"
  if [[ -z "$ADMISSION_IDLE_ROWS" ]]; then
    # A cleanup that did not reach the end of the pool proves nothing about the rest (_claim_report_cleanup_left).
    [[ -z "${clean_unfinished:-}" && "$1" != *not_surveyed=* ]] || return 0
    echo "worktree-claim: the auto-safe cleanup kept no idle slot to release: the disk is held by live or unpublished work (see 'bash ${_wc_entry} list') or by something outside this pool (docs/disk_hygiene.md)." >&2
    return 0
  fi
  echo "worktree-claim: largest idle slots the auto-safe cleanup kept (stale heartbeat, carrying work or unreadable); release one with 'bash ${_wc_entry} release <slot> --force' once its owner is confirmed gone:" >&2
  while IFS=$'\t' read -r kib name path; do
    [[ "$shown" -lt "$ADMISSION_RECLAIMABLE_SHOWN" ]] || break
    shown=$(( shown + 1 ))
    size="size unreadable"
    if [[ "$kib" =~ ^[0-9]+$ ]]; then size="$(_admission_kib_as_size "$kib")"; fi
    echo "  * ${name}  ${size}  ${path}" >&2
  done <<< "$ADMISSION_IDLE_ROWS"
  if [[ "$ADMISSION_IDLE_UNSIZED" -gt 0 ]]; then
    echo "  (${ADMISSION_IDLE_UNSIZED} more idle slots were not sized: only the first ${ADMISSION_RECLAIMABLE_MAX_SIZED} are measured)" >&2
  fi
  return 0
}
