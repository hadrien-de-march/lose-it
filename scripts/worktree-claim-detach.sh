# shellcheck shell=bash
# worktree-claim helper: take a worktree's checkout off its slot path in one rename, and delete it AFTER the mutex.
# Sourced by worktree-claim-classify-release.sh, after worktree-claim-events.sh, whose ``_wc_helper_py`` it uses.
#
# ``git worktree remove --force`` deletes a checkout file by file. Under the host mutation mutex that walk starves
# every other claim: on 2026-12-10 a ``release`` of a large worktree held the mutex for about 20 minutes (events at
# 05:34:59Z and 05:55:24Z, the queued claims all landing at 06:00-06:04Z), the second time after hstack#2970
# (``clean`` takes the mutex per slot) and hstack#5683 (a claim holds it only for its critical section). So the
# locked step now only RENAMES the checkout to ``<pool>/.claim-release-reaping/<name>.<pid>.<epoch>`` (one
# rename(2) on the same volume) into ``.claim-release-pending``, the caller prunes the dangling registration as
# before, and only once git no longer lists the worktree is the checkout promoted to ``.claim-release-reaping``,
# the one directory a detached reaper (worktree_release_reap.py, its own session, no mutex descriptor) deletes from
# and sweeps by age. A registration git will not prune (a locked worktree) puts the checkout back and fails the
# removal as ``git worktree remove`` did; a kill in between leaves the checkout in ``-pending``: a retry puts it back
# before it prunes anything while git still lists the slot (hstack#6255), hands it to the reaper when the kill came
# after the prune (hstack#6786), and the reaper deletes one left past a day once git no longer lists it.
# HSTACK_WORKTREE_DETACH_REMOVAL=0 restores the old removal under the mutex.

WC_DETACHED_TOMB=""

# Name the step the mutex holder is in, so a waiter's log says what it waits for. Advice only: a failure warns.
_wc_mutex_note() {
  [[ -n "${HSTACK_WORKTREE_MUTATION_PID:-}" ]] || return 0
  python3 "$(_wc_helper_py worktree_mutation_lock.py)" --note "$1" ||
    echo "WARNING: worktree-claim: the mutex step note '$1' was not recorded; the step itself goes on." >&2
  return 0
}

# Rename <path> to a tombstone beside the pool, setting WC_DETACHED_TOMB. Returns 1 when it cannot (opted out, or the
# rename failed): the caller then removes the checkout the old way.
_wc_detach_checkout() {
  local path="$1" dir tomb err
  [[ "${HSTACK_WORKTREE_DETACH_REMOVAL:-1}" != 0 && ! -L "$path" ]] || return 1
  dir="${path%/*}/.claim-release-pending"
  tomb="$dir/${path##*/}.$$.$(date +%s)"
  if ! err="$({ mkdir -p -- "$dir" && mv -- "$path" "$tomb"; } 2>&1)"; then
    echo "NOTE: worktree-claim: could not move '$path' aside ($(printf '%s' "$err" | _compact_diag)); removing it in place." >&2
    return 1
  fi
  WC_DETACHED_TOMB="$tomb"
}

# Remove <wt_path>'s checkout for <context>: moved aside when it can be, else ``git worktree remove --force``.
_wc_remove_checkout() {
  local context="$1" wt_path="$2" remove_output
  WC_DETACHED_TOMB=""
  _wc_mutex_note "$context: removing the checkout '$wt_path' (repo ${repo_slug:-?})"
  ! _wc_detach_checkout "$wt_path" || return 0
  remove_output="$(git -C "$REPO" worktree remove --force "$wt_path" 2>&1)" || {
    echo "ERROR: $context failed to unregister git worktree '$wt_path': $(printf '%s' "$remove_output" | _compact_diag)" >&2
    return 1
  }
}

# Whether git lists <wt_path> (as written, or through its resolved parent) as a registered worktree: 0 listed,
# 1 not listed by a listing that succeeded, 2 git could not list its worktrees (unknown, never read as absence).
_wc_registration_state() {
  local path="$1" listed parent
  listed="$(git -C "$REPO" worktree list --porcelain)" || return 2
  parent="$(cd -P -- "${path%/*}" 2>/dev/null && pwd -P)" || parent="${path%/*}"
  [[ $'\n'"$listed"$'\n' == *$'\nworktree '"$path"$'\n'* || $'\n'"$listed"$'\n' == *$'\nworktree '"$parent/${path##*/}"$'\n'* ]] && return 0
  return 1
}

# 0 when git still lists <wt_path>, or cannot say: a failed listing counts as listed, so the caller keeps the checkout.
_wc_still_registered() {
  local state=0
  _wc_registration_state "$1" || state=$?
  [[ "$state" -ne 1 ]]
}

# Hand the staged checkout <tomb> of <wt_path>, which git no longer lists, to the detached reaper: promote it to
# ``.claim-release-reaping`` and start the reaper on it. Returns 1, the checkout left staged, when it cannot move, and
# 1 with the checkout left in ``-reaping`` when the reaper does not start: its disk is not freed, so the release must
# not read as done (2026-12-22: 26 such checkouts stayed behind a mere warning). The next release of the slot
# completes, and a later removal in the pool sweeps the checkout.
_wc_hand_to_reaper() {
  local context="$1" wt_path="$2" tomb="$3" ready_dir ready
  ready_dir="${wt_path%/*}/.claim-release-reaping"
  ready="$ready_dir/${tomb##*/}"
  if ! mkdir -p -- "$ready_dir" || ! mv -- "$tomb" "$ready"; then
    echo "ERROR: $context: git unregistered '$wt_path', but its checkout stays staged at '$tomb' (not deleted)." >&2
    return 1
  fi
  if ! python3 "$(_wc_helper_py worktree_release_reap.py)" start "$ready"; then
    echo "ERROR: $context: the reaper did not start for '$wt_path'; its checkout stays at '$ready' until a later removal sweeps it." >&2
    return 1
  fi
}

# The prune failed: put a moved-aside checkout back, so the slot keeps its tree as it did when the removal failed.
_wc_undo_detached() {
  [[ -n "$WC_DETACHED_TOMB" ]] || return 0
  mv -- "$WC_DETACHED_TOMB" "$1" || echo "ERROR: worktree-claim: could not move '$WC_DETACHED_TOMB' back to '$1'." >&2
  WC_DETACHED_TOMB=""
}

# Print the newest checkout an interrupted removal staged for <path> in its pool's ``-pending`` directory
# (<name>.<pid>.<epoch>, the highest epoch), or nothing. Returns 1 when that directory, or the pool holding it,
# exists but cannot be searched: whether a checkout waits there is then unknown, and the caller must not prune.
_wc_newest_pending() {
  local path="$1" pending newest="" candidate
  pending="${path%/*}/.claim-release-pending"
  [[ ! -e "${path%/*}" || -x "${path%/*}" ]] || return 1  # an unsearchable pool reads every entry as absent
  [[ ! -e "$pending" || ( -d "$pending" && -r "$pending" && -x "$pending" ) ]] || return 1
  for candidate in "$pending/${path##*/}".*; do
    [[ -d "$candidate" ]] || continue
    [[ "${candidate#"$pending/${path##*/}".}" =~ ^[0-9]+\.[0-9]+$ ]] || continue  # <name>.<pid>.<epoch> only
    [[ -z "$newest" || "${candidate##*.}" -gt "${newest##*.}" ]] && newest="$candidate"
  done
  printf '%s' "$newest"
}

# A retry of a removal that was interrupted after the rename: the slot path is missing and the checkout waits in
# ``-pending``. The removal runs this BEFORE any prune (hstack#6255): a prune deletes the admin directory the staged
# checkout's ``.git`` file points to. So it asks git first (hstack#6786):
# * git still lists the slot (killed before the prune): put the newest one back and fail, so the caller retries the
#   release from a whole slot;
# * a listing that succeeded no longer names it (killed after the prune): that ``.git`` already dangles, so the
#   checkout goes to the reaper and 0 lets the release complete;
# * git cannot list its worktrees: the checkout stays staged and the release fails, nothing pruned.
# The reaper sweeps a ``-pending`` entry nobody retried.
_wc_restore_interrupted() {
  local context="$1" wt_path="$2" newest
  [[ ! -e "$wt_path" ]] || return 0
  newest="$(_wc_newest_pending "$wt_path")" || {
    echo "ERROR: $context: cannot list '${wt_path%/*}/.claim-release-pending' for a checkout an interrupted removal staged for '$wt_path'; nothing was pruned." >&2
    return 1
  }
  [[ -n "$newest" ]] || return 0
  _wc_settle_staged "$context" "$wt_path" "$newest"
}

# Put back, hand to the reaper, or keep the staged checkout <newest> of <wt_path>, as git's listing of the slot
# says (see _wc_restore_interrupted). Returns 0 only when the release may go on to its prune.
_wc_settle_staged() {
  local context="$1" wt_path="$2" newest="$3" state=0
  _wc_registration_state "$wt_path" || state=$?
  case "$state" in
    0) mv -- "$newest" "$wt_path" || { echo "ERROR: $context: could not move '$newest' back to '$wt_path'; nothing was pruned." >&2; return 1; }
       echo "ERROR: $context: an earlier interrupted removal had staged this checkout; '$newest' was put back at '$wt_path'. Retry the release." >&2
       return 1 ;;
    1) _wc_hand_to_reaper "$context" "$wt_path" "$newest" || { echo "ERROR: $context: nothing was pruned." >&2; return 1; }
       echo "NOTE: $context: an earlier removal of '$wt_path' was interrupted after its prune (git no longer lists it); its staged checkout '$newest' went to the reaper, and this release completes." >&2
       return 0 ;;
    *) echo "ERROR: $context: git could not list the worktrees of '$REPO', so whether '$wt_path' is still registered is unknown; its staged checkout '$newest' stays where it is and nothing was pruned." >&2
       return 1 ;;
  esac
}

# ``git worktree prune`` drops EVERY registration whose path is missing, not only the caller's. Before it runs, put
# back each other registered worktree's checkout an interrupted removal left staged, so the prune keeps their admin
# directories (hstack#6255). Returns 1, and the caller prunes nothing, when git cannot list its worktrees or a staged
# checkout cannot be put back. The listing is NUL-delimited (``-z``): a registered path may hold a newline, and a
# line-split read would look for its staged checkout under a truncated path. A subshell keeps ``pipefail`` local.
_wc_restore_staged_peers() (
  local context="$1" line path newest
  set -o pipefail
  git -C "$REPO" worktree list --porcelain -z | while IFS= read -r -d '' line; do
    [[ "$line" == "worktree "* ]] || continue
    path="${line#worktree }"
    [[ ! -e "$path" ]] || continue
    newest="$(_wc_newest_pending "$path")" && [[ -z "$newest" ]] && continue
    if [[ -z "$newest" ]] || ! mv -- "$newest" "$path"; then
      echo "ERROR: $context: the registered worktree '$path' may have a checkout an interrupted removal staged (${newest:-'${path%/*}/.claim-release-pending' cannot be listed}) that was not put back; nothing was pruned." >&2
      exit 1
    fi
    echo "NOTE: $context: put '$newest' back at '$path' before the prune; that slot's own release must be retried." >&2
  done || {
    echo "ERROR: $context: the check for staged checkouts of the git worktrees of '$REPO' did not complete (see above); nothing was pruned." >&2
    exit 1
  }
)

# What the removal proves BEFORE it measures, moves or prunes anything: an interrupted earlier run did not leave its
# own slot half-removed, and no other registered worktree's checkout sits staged where the prune would orphan it.
# Returns 1 when it put the caller's checkout back or could not prove either.
_wc_restore_before_prune() {
  _wc_restore_interrupted "$1" "$2" || return 1
  _wc_restore_staged_peers "$1"
}

# After the caller pruned: hand a moved-aside checkout to the detached reaper, or put it back when git still lists it.
_wc_finish_detached() {
  local context="$1" wt_path="$2"
  [[ -n "$WC_DETACHED_TOMB" ]] || return 0  # an interrupted earlier removal is restored BEFORE the prune, never after (hstack#6255)
  if _wc_still_registered "$wt_path"; then
    mv -- "$WC_DETACHED_TOMB" "$wt_path" || echo "ERROR: $context could not move '$WC_DETACHED_TOMB' back to '$wt_path'." >&2
    echo "ERROR: $context: git still lists '$wt_path' as a worktree after the prune (a locked worktree?); the checkout was put back." >&2
    WC_DETACHED_TOMB=""
    return 1
  fi
  local tomb="$WC_DETACHED_TOMB"
  WC_DETACHED_TOMB=""
  _wc_hand_to_reaper "$context" "$wt_path" "$tomb"
}
