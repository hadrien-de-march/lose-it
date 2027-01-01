# shellcheck shell=bash
# worktree-claim helpers: the way of a REUSED slot to its private staging path, the second look at it there, and its way
# back when somebody works in it; the rename every staged tree reaches a slot path with; and what becomes of a staged
# tree that must outlive its claim (quarantined in place, or kept beside its staging path). Sourced by
# worktree-claim-stage.sh, which says why a slot is staged and holds the rest (split out for the size cap).

# Rename directory $1 to $2 in one step that FAILS when $2 exists: a check followed by `mv` nests the tree inside a
# directory created in between. RENAME_EXCL on macOS, RENAME_NOREPLACE on Linux; without that flag, rename(2) after a
# check, which never nests and replaces at most an empty directory, and a warning on stderr. On a refusal: returns 1,
# the reason on stdout, so a caller that captures it leaves the warning visible.
_claim_stage_rename() {
  python3 -I -c '
import ctypes, errno, os, sys
src, dst = sys.argv[1:]
libc, a, b = ctypes.CDLL(None, use_errno=True), os.fsencode(src), os.fsencode(dst)
try:
    failed = libc.renamex_np(a, b, 4) if sys.platform == "darwin" else libc.renameat2(-100, a, -100, b, 1)
    code = ctypes.get_errno() if failed else 0
except AttributeError:  # a C library without the call
    code = errno.ENOSYS
if code in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
    print(f"WARNING: worktree-claim: no exclusive rename from {src} to {dst} here ({os.strerror(code)}): it is checked, "
          "then renamed, which would replace an empty directory created in between.", file=sys.stderr)
    try:
        code = errno.EEXIST if os.path.lexists(dst) else os.rename(src, dst) or 0
    except OSError as exc:
        code = exc.errno
if code:
    print(f"{src} is not renamed to {dst}: {os.strerror(code)}")
    sys.exit(1)
' "$1" "$2"
}

# In _claim_bring_to_origin_main's scope, once the safety judgement cleared a pre-existing worktree: lock it and
# rename it to its staging path, under the mutex, before anything resets it, and judge it again there. Returns 1 when
# the slot was skipped or the claim stopped.
_claim_stage_out() {
  [[ "$wt_path" == "$slot_path" ]] || return 0  # a slot this claim added is built at its staging path already
  local staging admin
  # hstack#3733: the probes judged a pre-existing worktree's HEAD. Off its home branch, they never saw that branch,
  # which the reset's checkout -B moves, so its tip must be on origin/main too, or the slot is skipped, left in place.
  if [[ "$had_preexisting_worktree" -eq 1 && "$pre_probe_branch" != "worktree-home/${sname}" ]] &&
     ! _claim_home_branch_reusable; then
    return 1
  fi
  staging="$(_claim_stage_path "$sname" "${CLAIM_SPLIT_POPULATOR_PID:-$$}")"  # the long-lived process, as for an add
  # An unresolved admin dir (the git message is above) is passed on empty: the locked step refuses to pin it and
  # skips the slot, never renaming a worktree whose Gitfile it could not make absolute.
  admin="$(git -C "$slot_path" rev-parse --absolute-git-dir)" || admin=""
  _claim_split_locked _claim_stage_move_out "$staging" "$admin" || return 1
  [[ -z "$__r__claim_try_slot" ]] || return 1
  wt_path="$staging" CLAIM_STAGE_ADMIN="$admin"
  _claim_stage_rejudge
}

# The first judgement ran before the claim waited for the mutex: a process that entered the slot meanwhile still works
# in the renamed tree, and the reset would erase what it wrote. So the same probes run again at the staging path, after
# one that nobody is in the tree: the slot path is gone, so from then on nobody enters it and its contents stay as the
# later probes read them (contents first, and a process could write after that look and leave before the other). An
# unsafe tree goes back to the slot path, or to `<slot>.<pid>.kept` when something took it (no claim reaps that name: it
# ends in no pid), BEFORE the wait for the mutex: a claim killed in that wait would leave it to the next claim's reaper.
# The slot's lock and locked registration are this claim's, so nothing else acts on the slot. Returns 1 then.
_claim_stage_rejudge() {
  local judged_branch="$pre_probe_branch" pre_probe_requires_safety_check=0 reason="" taken="" staging="$wt_path"
  _claim_split_touch
  if ! reason="$(_force_reset_probe_blocks _has_live_cwd_in_worktree "$wt_path" \
                 "live CWD inside worktree" "live-CWD probe error")"; then
    _claim_probe_needs_safety_check
    if [[ "$pre_probe_branch" != "$judged_branch" ]]; then
      reason="it went from branch '${judged_branch:-detached}' to '${pre_probe_branch:-detached}' while the claim took it"
    elif [[ "$pre_probe_requires_safety_check" -eq 0 ]] ||
         _worktree_is_safe_to_force_reset "$wt_path" "worktree-home/${sname}"; then
      return 0
    else
      reason="$(_worktree_force_reset_blocker_reason "$wt_path" "worktree-home/${sname}")"
    fi
  fi
  if taken="$(_claim_stage_rename "$staging" "$slot_path")"; then
    wt_path="$slot_path"
  elif _claim_stage_rename "${staging%/*}" "${staging%/*}.kept" >&2; then
    wt_path="${staging%/*}.kept/${sname}"
    _claim_stage_cut_off "$wt_path" || echo "NOTE: worktree-claim: the git link of '${wt_path}' is not cut (above); tried again under the mutex." >&2
  fi
  _claim_split_locked _claim_stage_put_back "$staging" "$reason" "${taken//$'\n'/ | }"  # incomplete: the claim stops
  wt_path="$slot_path"  # the tree is where the messages say, so _claim_stage_tidy leaves it alone
  return 1
}

# Point the Gitfile of kept tree $1 at a registration that does not exist. Its own is pruned once the slot is free, and
# that name (.git/worktrees/<slot>) goes to the slot's next owner, whose index and HEAD git would then use in this tree.
_claim_stage_cut_off() {
  local link="gitdir: ${1%/*}/registration-removed" new="$1/.git.claim.$$"
  [[ "$(<"$1/.git")" != "$link" ]] || return 0
  printf '%s\n' "$link" > "$new" && mv -f -- "$new" "$1/.git" && return 0
  rm -f -- "$new"
  return 1
}

# Under the mutex, before slot path $1 is built again or its registration released: try once more to cut the git link
# of every tree kept from it. Returns 1, said, while one cannot be cut.
_claim_stage_kept_are_cut() {
  local kept slot="${1##*/}"
  for kept in "${1%/*}/${CLAIM_STAGING_DIRNAME}/${slot}."*.kept/"$slot"; do
    [[ -d "$kept" && ! -L "$kept" ]] || continue
    _claim_stage_cut_off "$kept" && continue
    echo "ERROR: worktree-claim: the git link of the kept tree '${kept}' cannot be cut (above): until it is, its registration stays and slot '${slot}' is not built again, since git in that tree would act on the slot's next owner." >&2
    return 1
  done
}

# 0 when lock $ld records an in-place quarantine of exactly the staged tree $wt_path, 1 when it does not, 2 when what it
# records cannot be read (cat's message is above). Sets the caller's blocked_path.
_claim_stage_records_quarantine() {
  [[ -s "${ld}/fail_reason" && -f "${ld}/blocked_by_path" ]] || return 1
  blocked_path="$(cat -- "${ld}/blocked_by_path")" || return 2  # `$(<file)` would end the step under set -e
  [[ "$blocked_path" == "$wt_path" || "$blocked_path" -ef "$wt_path" ]]
}

# Under the mutex, before the staging dir of slot $1 and claim process $2 is set aside to be deleted: when that slot's
# lock quarantines the tree in it, the tree is the evidence the lock names, so it goes where the claim that was stopped
# would have put it (_claim_stage_settle). Any other staged tree is left alone. Returns 1, said, when it stays there or
# the lock cannot be read.
_claim_stage_spare() {
  local sname="$1" slot_path="${WORKTREE_ROOT%/}/$1" wt_path="" ld="" blocked_path="" CLAIM_STAGE_ADMIN="" recorded=0
  wt_path="$(_claim_stage_path "$1" "$2")" && ld="$(_lock_dir "$1")" || return 1
  [[ -d "$wt_path" && ! -L "$wt_path" ]] || return 0
  _claim_stage_records_quarantine || recorded=$?
  [[ "$recorded" -ne 1 ]] || return 0
  if [[ "$recorded" -ne 0 ]]; then
    echo "ERROR: worktree-claim: cannot read '${ld}/blocked_by_path' (above), which says whether the staged tree '${wt_path}' is quarantined; the tree and its lock stay." >&2
    return 1
  fi
  _claim_stage_settle
}

# 0, said, when lock $1 of slot $2 quarantines a tree that is not at the slot path, or cannot be read: a migration would
# take whatever stands at the slot path for the evidence, and drop the lock that names it. The tree is kept beside its
# staging path, or a claim still running has staged it: that claim moves it back in its next hold of the mutex and needs
# the lock for it, and a tree no lock names is deleted once its claim has ended. Asked after _claim_stage_reap, which has
# put a dead claim's quarantined tree back. A lock that names a staging path which is gone may not have been told that
# the tree was kept (_claim_stage_keep_quarantined was killed, or the disk was full): the kept name is looked at too.
_claim_stage_quarantine_elsewhere() {
  local blocked=""
  [[ -s "$1/fail_reason" && -f "$1/blocked_by_path" ]] || return 1
  if ! blocked="$(cat -- "$1/blocked_by_path")"; then
    echo "ERROR: worktree-claim: cannot read '$1/blocked_by_path' (above), which says where the quarantined tree of slot '$2' is; its lock stays." >&2
    return 0
  fi
  [[ "$blocked" == */"${CLAIM_STAGING_DIRNAME}/$2."*"/$2" ]] || return 1
  [[ -d "$blocked" ]] || blocked="${blocked%/*}.kept/$2"
  [[ -d "$blocked" ]] || return 1
  if [[ "$blocked" == *.kept/"$2" ]]; then
    echo "WARNING: worktree-claim: the quarantined tree of slot '$2' is kept at '${blocked}', not at the slot path; its lock '$1' stays until somebody has looked at that tree and moved it away." >&2
  else
    echo "NOTE: worktree-claim: the quarantined tree of slot '$2' is still staged at '${blocked}' by a claim that runs; its lock '$1' stays until that claim has moved it back." >&2
  fi
}

# Make lock $ld name $1 as the place of its quarantined tree, through a file renamed over `blocked_by_path`: a write that
# fails (a full disk) is said and leaves the old name whole.
_claim_stage_name_quarantined() {
  printf '%s\n' "$1" > "${ld}/blocked_by_path.new" && mv -f -- "${ld}/blocked_by_path.new" "${ld}/blocked_by_path" && return 0
  rm -f -- "${ld}/blocked_by_path.new"
  echo "WARNING: worktree-claim: '${ld}/blocked_by_path' does not name '$1' (above); it names the staging path the tree left." >&2
}

# In _claim_stage_settle's scope: the quarantined tree staged at wt_path cannot go back to its slot path (why: $1). Keep
# it at `<slot>.<pid>.kept`, a name no claim reaps, name that place in the slot's lock and cut its git link. Returns 1,
# said, when it cannot be renamed.
_claim_stage_keep_quarantined() {
  local kept="${wt_path%/*}.kept"
  if ! _claim_stage_rename "${wt_path%/*}" "$kept" >&2; then
    echo "ERROR: worktree-claim: slot '${sname}', quarantined while staged, can neither go back to '${slot_path}' ($1) nor be kept beside its staging path (above). It stays at '${wt_path}', and the next claim tries again once this process has ended." >&2
    return 1
  fi
  _claim_stage_name_quarantined "${kept}/${sname}"
  echo "WARNING: worktree-claim: slot '${sname}', quarantined while staged, cannot go back to '${slot_path}': $1. Its files are kept at '${kept}/${sname}', which no claim removes." >&2
  _claim_stage_cut_off "${kept}/${sname}" ||
    echo "WARNING: worktree-claim: the git link of '${kept}/${sname}' is not cut (above); the slot is not built again until it is." >&2
}

# Under the mutex: the tree staged at $1, in use (why: $2), is at wt_path now. At the slot path: skip or quarantine the
# slot as any unsafe one. Kept elsewhere because of $3: name it and skip the slot, or, while its git link is not cut,
# keep the slot's lock and stop the claim. Not moved at all: stop the claim.
_claim_stage_put_back() {
  local used="the worktree of slot '${sname}' is in use ($2)"
  if [[ "$wt_path" == "$1" ]]; then
    echo "ERROR: worktree-claim: ${used} and can neither go back to '${slot_path}' ($3) nor be kept beside its staging path (above). Copy the work out of '$1' now: a later claim removes it. The claim is refused." >&2
    __r__claim_try_slot=1
    return 0
  elif [[ "$wt_path" != "$slot_path" ]]; then
    echo "ERROR: worktree-claim: ${used} and cannot go back to '${slot_path}': $3. Its files are kept at '${wt_path}', which no claim removes." >&2
    if ! _claim_stage_cut_off "$wt_path"; then
      echo "ERROR: worktree-claim: its git link cannot be cut (above), so git in '${wt_path}' would act on the next owner of slot '${sname}': the slot keeps its lock '${ld}' and the claim is refused." >&2
      __r__claim_try_slot=1
      return 0
    fi
    echo "NOTE: worktree-claim: the git link of '${wt_path}' is cut, so git commands no longer work in it; the claim goes on to the next slot index." >&2
    slot_skip_reasons+=("  - ${sname}: ${used} and '${slot_path}' was taken meanwhile; its files are kept at '${wt_path}'")
    rm -rf "$ld"
    return 0
  fi
  _claim_stage_drop_parent "$1"
  git -C "$REPO" worktree unlock "$slot_path" >&2 || echo "WARNING: worktree-claim: '${slot_path}' stays locked (above)." >&2
  if [[ "${HSTACK_WORKTREE_SIDECAR:-1}" != "0" ]]; then
    _claim_skip_unsafe_preexisting "$2"
  else
    _claim_stamp_unsafe_preexisting "$2" || __r__claim_try_slot=1
  fi
}

# In _claim_skip_cross_pool_collision's scope, after the prune and the second add: 1, said, when the home branch is held
# by a registration that is LOCKED and whose folder is gone. No prune drops a locked one. A killed claim leaves one
# (_claim_stage_hide), and it is released only once no process has that claim's number, which another process can have
# by now: each claim of this agent then failed on it and stopped. The registration, its branch and the killed claim's
# staging dir are left as they are; the slot is skipped like one something holds, and the walk goes on.
_claim_skip_locked_registration() {
  local listing="" locked="" why=""
  [[ "$stale_metadata_recovered" -eq 0 && -n "$conflict_holder" && ! -e "$conflict_holder" ]] || return 0
  listing="$(git -C "$REPO" worktree list --porcelain)" || return 0  # git said why; the failed add is reported next
  locked="$(HOLDER="worktree $conflict_holder" awk '$0 == ENVIRON["HOLDER"] { hit = 1 } /^$/ { hit = 0 }
    hit && /^locked/ { print }' <<< "$listing")"
  [[ -n "$locked" ]] || return 0
  rm -f "$wt_add_err"
  why="its branch 'worktree-home/${sname}' is held by the registration of '${conflict_holder}', gone from disk"
  why+=" but ${locked}. Once no claim runs for it, this frees the index:"
  why+=" git -C '${REPO}' worktree unlock '${conflict_holder}'"
  echo "NOTE: skipping slot '${sname}' and going on to the next slot index: ${why}" >&2
  slot_skip_reasons+=("  - ${sname}: ${why}")
  [[ "$reused_existing_claim" -ne 0 ]] || rm -rf "$ld"
  return 1
}

# Under the mutex: lock the slot's pre-existing worktree and rename it to staging path $1, its Gitfile first pinned to
# admin dir $2. A worktree git refuses to lock (one already locked) or that cannot be renamed is left as it is and
# skipped, its claim lock released.
_claim_stage_move_out() {
  local out="" pid="${1%/*}"
  pid="${pid##*.}"  # the claim's long-lived process, never this locked step's own
  if _claim_stage_reap && _claim_stage_fresh "$1" &&
     out="$(git -C "$REPO" worktree lock --reason "${CLAIM_STAGE_LOCK_REASON} ${pid}: being reset, not ready" "$slot_path" 2>&1)"; then
    out="$({ _claim_stage_pin_gitfile "$slot_path" "$2" && mv -- "$slot_path" "$1"; } 2>&1)" && return 0
    git -C "$REPO" worktree unlock "$slot_path" >&2 || echo "WARNING: worktree-claim: '${slot_path}' stays locked (above)." >&2
  fi
  out="${out//$'\n'/ | }"
  echo "NOTE: skipping slot '${sname}': its worktree '${slot_path}' cannot be locked and moved to its staging path '$1' to be reset (${out:-see above}); it is left in place and the claim goes on to the next slot index." >&2
  slot_skip_reasons+=("  - ${sname}: worktree '${slot_path}' cannot be locked and moved to its staging path to be reset (${out:-see the claim log}); left in place and the index skipped")
  rm -rf "$ld"
  _claim_stage_drop_parent "$1"
  return 1
}
