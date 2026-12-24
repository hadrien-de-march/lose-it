# shellcheck shell=bash
# worktree-claim helpers (hstack#4843): on APFS a claim populates its new worktree with copy-on-write clones, and
# the free-space floor is charged what the claim really writes. Sourced by worktree-claim-create.sh.
#
# A full checkout writes 1.3-1.9 GB of real blocks per claim on a large consumer, and builders queued for hours
# behind the 20 GiB floor (measured 2026-11-24 at 15 GiB free, twice in one night). A clone claim adds the worktree
# with `git worktree add --no-checkout`, clones the ref's tracked files from the shared checkout
# (worktree_clone_populate.py, clonefile(2)), rebuilds the index at the ref and rewrites only the paths whose bytes
# differ, so the tree is the one a plain `git worktree add` writes. The admission charges the floor the blobs of
# those differing paths plus a metadata allowance, and the claim prints the df delta it measured.
# A non-macOS host, a filesystem without clones, a failed probe or a failed clone keep the full checkout and SAY
# so. A sparse claim (worktrees.sparse) keeps its own cone checkout. <PREFIX>_WORKTREE_CLONE /
# HSTACK_WORKTREE_CLONE: auto (default) clones where the host can; off always writes a full checkout.

clone_env_var_name="${repo_env_prefix}_WORKTREE_CLONE"
CLAIM_CLONE_KNOB="$(resolve_first_nonempty_env "$clone_env_var_name" "HSTACK_WORKTREE_CLONE" "auto")"
CLAIM_CLONE_MODE="checkout"  # clone once the admission proved a clone claim works on this host
CLAIM_CLONE_SOURCE=""        # the working tree clones come from: the shared checkout's top level
CLAIM_ADD_FLAG=""            # the `git worktree add` flag: --no-checkout for a sparse or a clone claim
CLAIM_BASE_COMMIT=""         # origin/main read ONCE per slot: its add, its populate and its fallback all use it

_clone_helper() {
  python3 "$_wc_dir/worktree_clone_populate.py" "$@"
}

# Set the caller's `why` to the reason this claim cannot clone (left empty when it may try), and
# CLAIM_CLONE_SOURCE. Called in place. Returns 1 for a malformed knob, which refuses the claim instead of guessing.
_clone_unusable_reason() {
  local top="" rc=0
  case "$CLAIM_CLONE_KNOB" in
    auto) ;;
    off) why="${clone_env_var_name} is off"; return 0 ;;
    *) echo "ERROR: worktree-claim: ${clone_env_var_name} (or HSTACK_WORKTREE_CLONE) must be auto or off; got '${CLAIM_CLONE_KNOB}'. Nothing was claimed." >&2; return 1 ;;
  esac
  top="$(git -C "$REPO" rev-parse --show-toplevel 2>&1)" || rc=$?
  if [[ "$rc" -ne 0 || ! -d "$top" ]]; then
    why="the shared checkout ${REPO} has no working tree to clone from: ${top//$'\n'/ }"
    return 0
  fi
  CLAIM_CLONE_SOURCE="$top"
}

# Set checkout_kib to the KiB this claim will really write, and choose how its slot is populated. Called in place
# by _claim_disk_admission. Returns 1 when the knob is malformed or a full checkout cannot be sized.
_claim_real_checkout_kib() {
  local why="" out="" diag="" dest=""
  CLAIM_CLONE_MODE="checkout" CLAIM_ADD_FLAG="$SPARSE_ADD_FLAG" CLAIM_CLONE_SOURCE=""
  _claim_split_take_estimate && return 0  # hstack#5683: estimated by the unlocked parent before the mutex
  _clone_unusable_reason || return 1
  if [[ "$SPARSE_ENABLED" -eq 1 ]]; then
    CLAIM_CLONE_SOURCE=""  # a sparse claim writes only its cone, as before
    checkout_kib="$(_admission_checkout_kib)" || return 1
    return 0
  fi
  if [[ -z "$why" ]] && dest="$(_admission_nearest_existing_dir "$WORKTREE_ROOT")"; then
    local estimate_rc=0
    _worktree_capture out diag _clone_helper estimate "$CLAIM_CLONE_SOURCE" "$dest" origin/main || estimate_rc=$?
    if [[ "$estimate_rc" -eq 0 && "$out" =~ ^[0-9]+$ ]]; then
      CLAIM_CLONE_MODE="clone" CLAIM_ADD_FLAG="--no-checkout" checkout_kib="$out"
      return 0
    fi
    # hstack#4845: only exit 3 means cloning is unavailable here; any other outcome is the helper failing.
    if [[ "$estimate_rc" -ne 3 ]]; then
      echo "ERROR: worktree-claim: the clone estimate for origin/main from '${CLAIM_CLONE_SOURCE}' into '${dest}' exited ${estimate_rc} with output '${out}' and diagnostic '${diag//$'\n'/ | }'; expected a KiB count on exit 0, or exit 3 when no clone is possible. Nothing was claimed." >&2
      return 1
    fi
    why="${diag:-the clone estimate exited 3 with no reason}"
  fi
  CLAIM_CLONE_SOURCE=""
  echo "NOTE: worktree-claim: no copy-on-write clone for this claim (${why//$'\n'/ | }); it writes a full checkout, charged in full against the floor (hstack#4843)." >&2
  checkout_kib="$(_admission_checkout_kib)" || return 1
}

# The free-space move around a clone, from two df readings in KiB (either may be empty when unreadable).
_clone_delta_text() {
  if [[ "$1" =~ ^[0-9]+$ && "$2" =~ ^[0-9]+$ ]]; then
    echo "free space on that filesystem moved by $(( ($1 - $2) / 1024 )) MiB"
  else
    echo "free space could not be read around it"
  fi
}

# KiB a FULL checkout of origin/main allocates in the slot: a file takes whole blocks, so each blob is rounded up to
# the allocation unit of the filesystem holding the slot before the sum (hstack#4892). Returns 1 when either reading
# fails; the admission estimate (_admission_checkout_kib) keeps its plain blob total and the floor as its margin.
_clone_full_checkout_kib() {
  local block_bytes kib="" kib_diag=""
  if ! block_bytes="$(python3 -c 'import os, sys; print(os.statvfs(sys.argv[1]).f_frsize)' "$wt_path")" ||
     [[ ! "$block_bytes" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: worktree-claim: cannot read the allocation unit of the filesystem holding '${wt_path}' (got '${block_bytes:-}'); the claim is refused (hstack#4892)." >&2
    return 1
  fi
  # Review round 3 of #5002: sized after checkout conversion (eol=crlf), not from the stored blob sizes. Sized in
  # the slot itself (hstack#5038): with extensions.worktreeConfig its config may differ from the shared checkout's.
  if ! _worktree_capture kib kib_diag _clone_helper checkout-kib "$wt_path" origin/main "$block_bytes" ||
     [[ ! "$kib" =~ ^[0-9]+$ ]]; then
    echo "ERROR: worktree-claim: cannot size a full checkout of origin/main in slot '${wt_path}' (got '${kib}'): ${kib_diag//$'\n'/ | }; the claim is refused (hstack#4892)." >&2
    return 1
  fi
  printf '%s\n' "$kib"
}

# Whether free space on the worktree root still leaves the floor after a FULL checkout of origin/main: the
# admission charged a clone claim only its clone estimate (hstack#4892, hstack#4845). MIN_FREE_GIB is the floor
# this claim resolved, so an --urgent claim keeps its lowered floor. Returns 1 when it does not fit or cannot be read.
# The sizing scan runs where the claim is; the re-check and the reservation run under the mutex (hstack#5683).
_clone_fallback_fits() {
  local full_kib
  full_kib="$(_clone_full_checkout_kib)" || return 1
  _claim_split_locked _claim_reserve_full_checkout "$full_kib"
}

# Under the mutex: free space (read after the sizing scan: a peer may have written meanwhile), less what OTHER
# claims still populating reserved, must leave the floor after FULL_KIB; this slot's reservation becomes FULL_KIB.
_claim_reserve_full_checkout() {
  local full_kib="$1" free_kib where="" floor_kib=$(( 10#$MIN_FREE_GIB * 1024 * 1024 )) skip_reservation="$ld"
  free_kib="$(_admission_free_kib)" || return 1
  _claim_split_subtract_inflight || return 1
  if [[ $(( free_kib - full_kib )) -lt "$floor_kib" ]]; then
    echo "ERROR: worktree-claim: slot '${sname}' in '${WORKTREE_ROOT}' has $(_admission_kib_as_gib "$free_kib") GiB free${where} and a full checkout takes about $(_admission_kib_as_size "$full_kib"), which would leave less than the $(( 10#$MIN_FREE_GIB )) GiB floor; the claim is refused (hstack#4892)." >&2
    return 1
  fi
  [[ ! -f "$ld/reserved_kib" ]] || printf '%s\n' "$full_kib" > "$ld/reserved_kib"
}

# Add the slot worktree on its home branch: create the branch at origin/main, else reuse the existing one. Sets the
# caller's claim_created_home_branch to 1 only when this call created it, so a refused clone fallback drops only a
# branch the claim made (hstack#4892). Runs in the caller's scope; the add's stderr goes to wt_add_err.
# The slot's HEAD and the index its populate builds come from ONE reading of origin/main, CLAIM_BASE_COMMIT. Read
# twice, a fetch in between (a peer pulling the shared checkout, whose refs every worktree shares) left the index on
# the newer tree under the older HEAD, the newer commit's files showing as staged (measured 2026-12-05).
# hstack#5873: every add is --no-checkout, so no checkout runs while git still lists the staging path; a full-checkout
# claim writes its files once the registration is hidden (_claim_stage_checkout). A split slot (hstack#5683), a clone
# and a sparse claim write theirs later, as before.
_claim_add_home_worktree() {
  local full=0 branch="worktree-home/${sname}"
  [[ -n "$CLAIM_ADD_FLAG" ]] || _claim_split_eligible || full=1
  _claim_resolve_base_commit 2>"$wt_add_err" || return 1
  if git -C "$REPO" worktree add --no-checkout "$wt_path" -b "$branch" "$CLAIM_BASE_COMMIT" >&2 2>"$wt_add_err"; then
    claim_created_home_branch=1
    _claim_stage_registered && _claim_set_home_upstream && _claim_stage_checkout "$full" ||
      __r__claim_recover_failed_add=0  # stopped, staging removed
    return 0
  fi
  # A reused home branch was judged movable (_claim_home_branch_reusable, for a slot this session already holds too), so
  # -B drops no commit; left behind origin/main it would give the slot an old HEAD under a new index, so the add moves
  # it with -B in the same git operation. A worktree holding it still fails the add naming that holder, which the
  # recovery reads. With no such branch, the first add's error stands.
  git -C "$REPO" show-ref --verify --quiet "refs/heads/${branch}" || return 1
  git -C "$REPO" worktree add --no-checkout "$wt_path" -B "$branch" "$CLAIM_BASE_COMMIT" >&2 2>>"$wt_add_err" || return 1
  _claim_stage_registered && _claim_stage_checkout "$full" || __r__claim_recover_failed_add=0
}

# hstack#5873: with $1 = 1, write the full checkout of a slot added --no-checkout, at its staging path once its
# registration is hidden, as a plain `git worktree add` does. A failure removes the staged slot and stops the claim
# (returns 1), as a failed add would have left nothing.
# Tracker #5708 (parent #5918): HEAD is read into the empty index and the staged tree with the git dir and the work
# tree named explicitly, so a caller-exported GIT_WORK_TREE never redirects the write outside the staging path, and
# with --no-recurse-submodules, so submodule.recurse=true never tries to populate an uninitialized submodule (the two
# things `git worktree add` pins for its own checkout). -m refuses to overwrite an untracked file in the way.
_claim_stage_checkout() {
  [[ "$1" -eq 1 ]] || return 0
  git -C "$wt_path" --git-dir="$wt_path/.git" --work-tree="$wt_path" \
    read-tree -m -u --no-recurse-submodules HEAD >&2 && return 0
  echo "ERROR: worktree-claim: writing the checkout of slot '${sname}' at its staging path '${wt_path}' failed (the git message is above); the claim is refused." >&2
  _clone_abandon_slot
  return 1
}

# Once the add succeeded: hide the staged slot's registration behind its slot path (_claim_stage_hide); a failure
# removes the staged slot and stops the claim. Returns 1 then.
_claim_stage_registered() {
  _claim_stage_hide && return 0
  _clone_abandon_slot
  return 1
}

# Set CLAIM_BASE_COMMIT to the commit origin/main names now. Returns 1, naming what git said, when it names none.
_claim_resolve_base_commit() {
  local out="" diag=""
  CLAIM_BASE_COMMIT=""
  if ! _worktree_capture out diag git -C "$REPO" rev-parse --verify 'origin/main^{commit}' ||
     [[ ! "$out" =~ ^[0-9a-f]{40,64}$ ]]; then
    echo "ERROR: worktree-claim: origin/main does not resolve to a commit in '${REPO}' (got '${out}': ${diag//$'\n'/ | }); slot '${sname}' is not added." >&2
    return 1
  fi
  CLAIM_BASE_COMMIT="$out"
}

# Started from a commit id, a new home branch gets the upstream `-b <branch> origin/main` used to give it. Under the
# mutex, with the add. A failure stops the claim and removes the worktree it just added (still at its staging path).
_claim_set_home_upstream() {
  git -C "$REPO" branch --set-upstream-to=origin/main "worktree-home/${sname}" >&2 && return 0
  echo "ERROR: worktree-claim: setting origin/main as the upstream of 'worktree-home/${sname}' in '${REPO}' failed (the git message is above); the claim is refused." >&2
  _clone_abandon_slot
  return 1
}

# Undo a clone-mode slot whose full-checkout fallback was refused: the worktree holds no work yet, so it is
# removed, the home branch dropped when this claim created it, and the lock released. Sets __r__claim_try_slot
# first so the claim stops with no export. A failed removal keeps the branch AND the lock: the half-removed slot
# must not reach the next claim without its ownership record.
_clone_abandon_slot() {
  local rm_out="" rm_diag=""
  __r__claim_try_slot=1
  if ! _claim_stage_remove_tree; then
    echo "ERROR: worktree-claim: removing the refused slot '${sname}' at '${wt_path}' failed: ${rm_diag//$'\n'/ | }. Its lock '${ld}' and branch 'worktree-home/${sname}' are kept so no later claim takes the half-removed slot; inspect '${wt_path}' and 'git -C ${REPO} worktree list' before removing the lock (hstack#4892)." >&2
    return 0
  fi
  # The record goes first: a branch whose lock directory still exists is never an orphan (_slot_branch_keep_reason).
  rm -rf "$ld"
  _claim_stage_drop_parent "$wt_path"
  [[ "${claim_created_home_branch:-0}" -ne 1 ]] || _claim_drop_abandoned_branch
}

# Fill a clone-mode slot just added with --no-checkout, and print what it cost. A failed clone writes a full
# checkout instead and says so, once a fresh disk reading proves the full checkout keeps the floor; otherwise the
# slot is abandoned and the claim refused (returns 1), as when that full checkout itself fails. The integrity reset that follows
# (_claim_bring_to_origin_main) and its post-condition still decide the slot. Called in place by
# _claim_create_worktree.
_claim_clone_populate() {
  [[ "$CLAIM_CLONE_MODE" == "clone" ]] || return 0
  local before="" after="" out="" diag="" base="$CLAIM_BASE_COMMIT"
  if [[ -z "$base" ]]; then
    echo "ERROR: worktree-claim: slot '${sname}' has no recorded origin/main commit to populate from; the claim is refused." >&2
    _claim_split_locked _clone_abandon_slot
    return 1
  fi
  before="$(_admission_free_kib)" || before=""
  if _worktree_capture out diag _clone_helper populate "$CLAIM_CLONE_SOURCE" "$wt_path" "$base"; then
    after="$(_admission_free_kib)" || after=""
    echo "NOTE: worktree-claim: slot '${sname}' populated by copy-on-write clones from '${CLAIM_CLONE_SOURCE}' (${out}); $(_clone_delta_text "$before" "$after") (hstack#4843)." >&2
    return 0
  fi
  echo "WARNING: worktree-claim: the copy-on-write clone of slot '${sname}' failed (${diag//$'\n'/ | }); checking that a full checkout keeps the ${MIN_FREE_GIB} GiB floor before writing one (hstack#4843, hstack#4892)." >&2
  if ! _clone_fallback_fits || ! _clone_full_checkout "$base"; then
    _claim_split_locked _clone_abandon_slot
    return 1
  fi
}

# The full-checkout fallback of a clone claim, at the slot's one commit BASE; it then proves the index is HEAD's tree
# and the files are the index's. Returns 1, said, on a failed step or a mismatch.
_clone_full_checkout() {
  local staged="" unstaged=""
  if ! { git -C "$wt_path" read-tree "$1" && git -C "$wt_path" checkout-index -a -f; } >&2; then
    echo "ERROR: worktree-claim: the full-checkout fallback of ${1} for slot '${sname}' at '${wt_path}' failed (the git message is above); the claim is refused." >&2
    return 1
  fi
  # read-tree leaves no stat data in the index: refreshed first, diff-files compares bytes, not empty stat records.
  if ! git -C "$wt_path" update-index -q --refresh >&2 ||
     ! staged="$(git -C "$wt_path" diff-index --cached --name-only HEAD)" ||
     ! unstaged="$(git -C "$wt_path" diff-files --name-only)" || [[ -n "$staged$unstaged" ]]; then
    echo "ERROR: worktree-claim: after the full-checkout fallback of ${1}, slot '${sname}' at '${wt_path}' is not clean against its HEAD (staged: ${staged//$'\n'/ }; unstaged: ${unstaged//$'\n'/ }; or a git read failed, above); the claim is refused." >&2
    return 1
  fi
}
