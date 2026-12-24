# shellcheck shell=bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# shellcheck source=worktree-claim-clone.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-clone.sh"
# shellcheck source=worktree-claim-stage.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-stage.sh"
# worktree-claim helpers: create a claimed slot's worktree. Sourced by worktree-claim.sh
# (split out of cmd_claim for the size cap, #1489).

# Create the slot worktree on its home branch when the slot path holds none yet
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_create_worktree() {
  # Create worktree if needed
  if [[ ! -d "$wt_path/.git" && ! -f "$wt_path/.git" ]]; then
    # The slot path is checked, the home branch judged (hstack#3733), and the slot built at a staging path.
    _claim_stage_before_add || { __r__claim_create_worktree=0; return 0; }
    # Capture git's stderr on both the branch-create and branch-reuse
    # attempts so the failure log names the actual cause (branch
    # already exists, missing ``origin/main``, permission denied, etc.)
    # instead of the opaque "failed to create worktree" bare message.
    # Silent ``2>/dev/null`` here was hiding exactly the information
    # the operator needs to recover.
    #
    # Redirect ``git worktree add`` stdout to stderr so that
    # "Preparing worktree (new branch …)" / progress lines do NOT
    # appear on cmd_claim's stdout. Callers do
    # ``claim_env="$(bash scripts/worktree-claim.sh claim …)"`` and
    # then ``eval "$claim_env"``; any non-``export`` stdout line is
    # executed as a shell command and crashes the child with
    # ``branch: command not found`` or similar (hstack#77).
    wt_add_err="${TMPDIR:-/tmp}/hstack-wt-add-$$.err"
    : > "$wt_add_err"
    local __r__claim_recover_failed_add='' claim_created_home_branch=0
    _claim_recover_failed_add
    [[ -z "$__r__claim_recover_failed_add" ]] || { __r__claim_create_worktree="$__r__claim_recover_failed_add"; return 0; }
    rm -f "$wt_add_err"
    _claim_split_defer_populate && return 0  # hstack#5683: populated where the slot is finished
    # hstack#4843: a clone claim's slot was added with --no-checkout; a refused fallback stops the claim (#4892).
    _claim_clone_populate || { __r__claim_create_worktree=0; return 0; }
  fi
  return 0
}

# A regular clone at the slot path is never used as a worktree: release the fresh lock and skip the slot
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_skip_regular_clone() {
  # Reject regular-clone slots before any destructive work. A
  # ``$wt_path/.git`` DIRECTORY indicates a regular clone (or a
  # bare/embedded repo) sitting at the slot path, not a linked
  # worktree managed by ``git worktree add``. Operating in such a
  # slot puts agents into a non-dedicated checkout where branch
  # switches and resets affect a foreign repository — which is the
  # exact failure mode this pool is supposed to prevent. Release the
  # lock and skip to the next slot so the agent ends up in a safe
  # one. Linked worktrees keep ``.git`` as a FILE pointing into the
  # shared ``.git/worktrees/<name>`` admin dir, so ``-d`` discriminates.
  if [[ -d "$wt_path/.git" && ! -f "$wt_path/.git" ]]; then
    echo "Skipping unsafe slot '$sname': $wt_path/.git is a directory" \
         "(regular clone), not a linked-worktree marker file." >&2
    slot_skip_reasons+=("  - $sname: path '$wt_path' is a regular git clone (not a linked worktree); remove or rename it to free the slot — 'rm -rf $wt_path' if you don't need it, or 'mv $wt_path ${wt_path}.bak' to keep the files")
    if [[ "$reused_existing_claim" -eq 0 ]]; then
      rm -rf "$ld"
    fi
    { __r__claim_skip_regular_clone=0; return 0; }
  fi
  return 0
}

# Git worktree add failed: recover stale metadata, skip a cross-pool collision, or quarantine the slot
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_recover_failed_add() {
  if ! _claim_add_home_worktree; then
    # Cross-pool branch collision (#462 blocker 2): the
    # ``worktree-home/<slot>`` branch namespace is shared across
    # every pool root that operates on the same shared repo.
    # When a SECOND pool root (e.g. ``~/CodexWorktrees/<repo>/``)
    # has already taken the branch, the first pool's
    # ``git worktree add`` fails with ``is already used by
    # worktree at <path>``. Quarantining the slot here is the
    # wrong move: the slot is permanently unusable from THIS
    # pool root for as long as the OTHER pool holds the branch,
    # so adding it to the quarantine count just compounds the
    # pool-fully-quarantined problem (blocker 1). Detect the
    # cross-pool shape, release the empty lock, and SKIP the
    # slot — the next loop iteration tries slot+1.
    # Detect the conflicting holder via a bash ``[[ =~ ]]`` regex
    # rather than a ``grep | sed`` pipeline. Two reasons:
    #   * Under ``set -euo pipefail``, ``grep`` returns 1 when no
    #     line matches, which kills the whole claim before we can
    #     reach the genuine ``quarantine_slot`` path below — i.e.
    #     the previous pipeline collapsed the cross-pool branch
    #     and the "real ``git worktree add`` failure" branches
    #     into a single hard exit, losing quarantine semantics
    #     for non-cross-pool failures (#466 review HIGH-1).
    #   * The previous ``[^'\"[:space:]]+`` extractor truncated
    #     the holder path at the first whitespace, mis-parsing a
    #     ``WORKTREE_ROOT`` that contains a space (e.g. macOS
    #     "/Users/.../Dropbox/Claude Things/...") and producing a
    #     wrong remediation message (#466 review MEDIUM).
    # The stderr shape from git is
    # ``is already used by worktree at '<path>'`` (single quotes
    # in current git; ``"<path>"`` historically; bare ``<path>``
    # if quoting ever changes). Extract via bash parameter
    # expansion (``${var#*at \'}`` + ``${var%\'*}``) instead of a
    # ``[^\']+`` regex character class, which would TRUNCATE a
    # holder path containing apostrophes (e.g. ``/tmp/Pool 'A'/x``)
    # at the first inner apostrophe (#466 round-3 MEDIUM-1). The
    # quoted forms anchor on ``at '`` ... ``'`` (last apostrophe
    # on the line); git emits exactly one ``at '<path>'`` token
    # per line, and ``${var%\'*}`` strips back from the LAST
    # apostrophe so embedded apostrophes survive.
    local conflict_holder=""
    _claim_parse_conflict_holder
    # Determine cross-pool by canonicalizing BOTH paths and
    # comparing prefix on a slash-normalized form. Raw string
    # prefix (``"$conflict_holder" != "$WORKTREE_ROOT"/*``) is
    # unsafe because it can misclassify a same-pool collision as
    # cross-pool — and therefore SKIP the slot when the genuine
    # ``quarantine_slot`` path was the correct response — when:
    #   * ``WORKTREE_ROOT`` ends with a trailing slash (the
    #     pattern then expects a DOUBLE slash and never matches
    #     even a same-pool holder) (#466 review HIGH).
    #   * The operator-configured ``WORKTREE_ROOT`` and git's
    #     reported holder path use different symlink spellings
    #     of the same physical directory (e.g. ``/var/...`` vs
    #     ``/private/var/...`` on macOS, or ``/home`` vs the
    #     ``/Users`` autofs alias) (#466 review HIGH).
    # ``cd ... && pwd -P`` resolves symlinks and strips trailing
    # slashes; if either path doesn't exist on disk we fall back
    # to a manual trailing-slash strip on the literal string so
    # the comparison still works without symlink resolution.
    local canonical_root="" canonical_holder=""
    _claim_canonical_pool_root
    # Stale-metadata recovery (#466 round-3 MEDIUM-2): when git
    # reports a holder path that no longer exists on disk, the
    # branch lock is from a deleted worktree whose admin metadata
    # was never pruned. Treating that as a cross-pool collision
    # (and skipping the slot for the rest of this pool's life)
    # is wrong — ``git worktree prune`` reclaims the branch and
    # the original ``worktree add`` would have succeeded if the
    # admin dir had been cleaned. Run ``prune --verbose`` and
    # retry; on success, jump past the cross-pool / quarantine
    # handling and join the normal post-add flow. Only if the
    # holder path EXISTS on disk do we proceed to the cross-pool
    # check below.
    local stale_metadata_recovered=0
    _claim_prune_and_retry_add
    if [[ -n "$conflict_holder" && -d "$conflict_holder" ]]; then
      canonical_holder="$(cd "$conflict_holder" 2>/dev/null && pwd -P)" || canonical_holder=""
    fi
    if [[ -z "$canonical_holder" ]]; then
      canonical_holder="${conflict_holder%/}"
    fi
    local __r__claim_skip_cross_pool_collision=''
    _claim_skip_cross_pool_collision
    [[ -z "$__r__claim_skip_cross_pool_collision" ]] || { __r__claim_recover_failed_add="$__r__claim_skip_cross_pool_collision"; return 0; }
    _claim_quarantine_failed_add
    [[ -z "$__r__claim_try_slot" ]] || { __r__claim_recover_failed_add=0; return 0; }
  fi
  return 0
}

# A non-worktree path already sits at the slot path: quarantine it and abort the claim with recovery steps
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_refuse_non_worktree_path() {
  if [[ -e "$wt_path" ]]; then
    # Preserve the lock dir with failure context instead of rm -rf'ing
    # it. Dropping the lock here loses the token/ownership breadcrumb,
    # leaves the unsafe non-worktree path in place, and forces the
    # next agent to pick this same slot and hit the identical error.
    # Keeping the lock means the next agent sees the slot as held,
    # picks a different one, and the operator has the forensic trail
    # to clean up. hstack#52.
    if ! quarantine_slot "existing_non_worktree_path" "$wt_path"; then
      echo "ERROR: quarantine of slot '$sname' failed (existing non-worktree path at '$wt_path'). Aborting claim so operator can investigate." >&2
      { __r__claim_try_slot=1; return 0; }
    fi
    echo "ERROR: claimed slot '$sname' points to an existing non-worktree path: $wt_path" >&2
    echo "ERROR: recovery: inspect '$wt_path', remove it if spurious, then" \
         "'bash ${_wc_entry} release $sname' before re-claiming." >&2
    { __r__claim_try_slot=1; return 0; }
  fi
  return 0
}

# Git worktree add failed for good: quarantine the slot and abort the claim with recovery steps
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_quarantine_failed_add() {
  if (( stale_metadata_recovered == 0 )); then
    if ! quarantine_slot "worktree_add_failed" "$wt_path"; then
      echo "ERROR: quarantine of slot '$sname' failed (worktree add failed at '$wt_path'). Aborting claim so operator can investigate." >&2
      rm -f "$wt_add_err"
      { __r__claim_try_slot=1; return 0; }
    fi
    [[ -e "$wt_path" ]] && rm -rf "$wt_path"
    echo "ERROR: failed to create worktree for slot '$sname' at $wt_path" >&2
    if [[ -s "$wt_add_err" ]]; then
      echo "ERROR: git worktree add stderr:" >&2
      cat "$wt_add_err" >&2
    fi
    rm -f "$wt_add_err"
    echo "ERROR: recovery: check 'git -C $REPO worktree list' for stale entries," \
         "prune with 'git -C $REPO worktree prune', then" \
         "'bash ${_wc_entry} release $sname' before re-claiming." >&2
    { __r__claim_try_slot=1; return 0; }
  fi
  return 0
}

# A branch held by a worktree outside this pool root makes the slot unusable here: free it and skip
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_skip_cross_pool_collision() {
  local is_cross_pool=0
  if (( stale_metadata_recovered == 0 )) && [[ -n "$canonical_holder" && -n "$canonical_root" ]]; then
    if [[ "$canonical_holder" != "$canonical_root" \
          && "$canonical_holder" != "$canonical_root"/* ]]; then
      is_cross_pool=1
    fi
  fi
  if (( is_cross_pool == 1 )); then
    echo "NOTE: skipping slot '$sname' for this pool root: branch ``worktree-home/${sname}`` is already held by a worktree at ``${conflict_holder}`` — a DIFFERENT pool root (this pool's root: ``${WORKTREE_ROOT}``). Cross-pool branch namespace collision; the slot is permanently unusable from this pool while the other pool holds the branch. Coordinate with the operator who owns the other pool to release it. Continuing to next slot." >&2
    rm -f "$wt_add_err"
    # Drop the lock so the slot stays free in this pool's
    # bookkeeping (we never successfully claimed it). At this
    # point ``$ld`` already contains ``heartbeat``, ``token``,
    # ``claimed_at``, and ``worktree_path`` (mkdir + populate
    # happens earlier in the same iteration), so ``rmdir`` —
    # which only removes empty directories — would always fail
    # and silently leak the lock under the prior ``2>/dev/null
    # || true`` (#466 review HIGH-2). Match the canonical
    # release pattern used at lines 312/362: ``rm -rf "$ld"``.
    rm -rf "$ld"
    [[ -e "$wt_path" ]] && rm -rf "$wt_path"
    slot_skip_reasons+=("  - $sname: cross-pool branch collision (branch ``worktree-home/${sname}`` held by ``${conflict_holder}`` outside this pool's root ``${WORKTREE_ROOT}``); the claim continues with the next slot index")
    { __r__claim_skip_cross_pool_collision=0; return 0; }
  fi
  return 0
}

# A holder that is gone from disk is stale metadata: prune it and retry git worktree add once
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_prune_and_retry_add() {
  if [[ -n "$conflict_holder" && ! -e "$conflict_holder" ]]; then
    local prune_err="${TMPDIR:-/tmp}/hstack-wt-prune-$$.err"
    : > "$prune_err"
    if git -C "$REPO" worktree prune --verbose >&2 2>"$prune_err"; then
      echo "NOTE: pruned stale worktree metadata (holder ``${conflict_holder}`` no longer on disk); retrying ``git worktree add`` for slot '$sname'." >&2
      : > "$wt_add_err"
      if _claim_add_home_worktree; then
        stale_metadata_recovered=1
        conflict_holder=""
        rm -f "$prune_err"
      else
        echo "::warning::worktree-claim: post-prune retry of ``git worktree add`` for slot '$sname' still failed; falling through to cross-pool / quarantine handling. git stderr from retry:" >&2
        cat "$wt_add_err" >&2 || true
        rm -f "$prune_err"
      fi
    else
      echo "::warning::worktree-claim: ``git worktree prune --verbose`` failed for stale holder ``${conflict_holder}``; falling through to cross-pool / quarantine handling. git stderr:" >&2
      cat "$prune_err" >&2 || true
      rm -f "$prune_err"
    fi
  fi
  return 0
}

# The physical path of the pool root, or the literal one when it does not exist
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_canonical_pool_root() {
  if [[ -d "$WORKTREE_ROOT" ]]; then
    canonical_root="$(cd "$WORKTREE_ROOT" 2>/dev/null && pwd -P)" || canonical_root=""
  fi
  if [[ -z "$canonical_root" ]]; then
    canonical_root="${WORKTREE_ROOT%/}"
  fi
  return 0
}

# Read the path of the worktree already holding the slot branch from the git worktree add stderr
# Split out of _claim_try_slot for the size cap (#1489) and called in place, so it runs in _claim_try_slot's
# scope.
_claim_parse_conflict_holder() {
  if [[ -s "$wt_add_err" ]]; then
    local wt_add_err_line wt_add_err_after
    # Process line-by-line so the ``%\'*`` strip can't reach a
    # closing apostrophe on a SUBSEQUENT line (would over-eat).
    while IFS= read -r wt_add_err_line || [[ -n "$wt_add_err_line" ]]; do
      if [[ "$wt_add_err_line" == *"is already used by worktree at '"*"'"* ]]; then
        wt_add_err_after="${wt_add_err_line#*is already used by worktree at \'}"
        conflict_holder="${wt_add_err_after%\'*}"
        break
      elif [[ "$wt_add_err_line" == *"is already used by worktree at \""*"\""* ]]; then
        wt_add_err_after="${wt_add_err_line#*is already used by worktree at \"}"
        conflict_holder="${wt_add_err_after%\"*}"
        break
      elif [[ "$wt_add_err_line" =~ is\ already\ used\ by\ worktree\ at\ ([^[:space:]]+) ]]; then
        conflict_holder="${BASH_REMATCH[1]}"
        break
      fi
    done < "$wt_add_err"
  fi
  return 0
}

# hstack#3733. A fresh claim ends with `git checkout -f -B worktree-home/<slot> origin/main`
# (_claim_bring_to_origin_main), which MOVES an existing home branch: a commit only that branch carried is then
# reachable from the reflog alone, until it expires, and nothing says so. For a slot whose owner died, the branch is
# the last trace of its unpublished work, which the #3341 decision keeps. So an existing home branch is reused only
# when its tip is an ancestor of origin/main. Otherwise, or when that cannot be proven, the branch and the slot are
# left as they are and the slot is skipped like one something holds: it does not count toward the failed-slot stop
# (hstack#3726). Called before a worktree is added on a leftover branch (_claim_create_worktree) and before a
# pre-existing worktree off its home branch is reset. A slot this session already holds is judged too: it gets here
# only when its directory is gone, and the add that rebuilds it moves the branch (`-B`, _claim_add_home_worktree).
# Returns 0 to go on, 1 when the slot was skipped. Runs in _claim_try_slot's scope.
_claim_home_branch_reusable() {
  local branch="worktree-home/${sname}" tip="" why="" rc=0
  tip="$(git -C "$REPO" rev-parse --verify --quiet "refs/heads/${branch}")" || rc=$?
  [[ "$rc" -ne 1 ]] || return 0 # no such branch: nothing for the reset to move
  if [[ "$rc" -ne 0 ]]; then
    why="cannot be read: 'git rev-parse --verify refs/heads/${branch}' exited ${rc}"
  elif ! _home_branch_unproven "$branch" "$tip"; then
    return 0
  fi
  _claim_split_locked _claim_skip_home_branch "$tip" "$why"
  return 1
}

# Succeeds, with the caller's `why` set, when BRANCH at TIP is not proven to be on origin/main and no worktree that
# still exists has it checked out. Fails (go on) when the tip is an ancestor of origin/main, or when a worktree on
# disk holds the branch: git refuses to add or move a branch checked out elsewhere, and the cross-pool and integrity
# paths deal with that. A holder gone from disk does not count, because the stale-metadata path prunes it and reuses
# the branch.
_home_branch_unproven() {
  local branch="$1" tip="$2" check="" held="" line="" count="" rc=0 count_diag
  check="$(git -C "$REPO" merge-base --is-ancestor "$tip" origin/main 2>&1)" || rc=$?
  [[ "$rc" -ne 0 ]] || return 1
  if ! held="$(_held_branch_refs)"; then
    why="is not proven free of a worktree: 'git worktree list' could not be read (its error is above)"
    return 0
  fi
  while IFS= read -r line; do
    if [[ "$line" == "refs/heads/${branch} "* && -e "${line#"refs/heads/${branch} "}" ]]; then return 1; fi
  done <<< "$held"
  if [[ "$rc" -eq 1 ]]; then
    if ! _worktree_capture count count_diag git -C "$REPO" rev-list --count "origin/main..${tip}"; then
      count="an uncounted number of (git rev-list failed: ${count_diag//$'\n'/ })"
    elif [[ ! "$count" =~ ^[0-9]+$ ]]; then
      count="an uncounted number of (invalid integer count from git rev-list: $count)"
    fi
    why="carries ${count} commit(s) that are not on origin/main"
  else
    why="cannot be proven to be on origin/main: 'git merge-base --is-ancestor ${tip} origin/main' exited ${rc}: ${check//$'\n'/ | }"
  fi
  return 0
}

# Skip the slot whose home branch _claim_home_branch_reusable did not clear: the branch, and a worktree that was
# already there, stay as they are; the lock this claim took is released, one this session already held is kept. Says
# why, with the ways to free the index. $1 the branch tip (empty when unreadable), $2 what is wrong with the branch.
_claim_skip_home_branch() {
  local branch="worktree-home/${sname}" subject ways
  subject="branch '${branch}'${1:+ (tip $1)}"
  ways="inspect it with 'git -C ${REPO} log origin/main..${1:-$branch}', then keep the work under another name ('git -C ${REPO} branch -m ${branch} <new-name>', and push it if it matters) or, once it is not needed, delete it ('git -C ${REPO} branch -D ${branch}'); while ${branch} is not proven on origin/main, every claim skips this index"
  echo "NOTE: skipping slot '${sname}': its existing ${subject} ${2}. A claim would move that branch to origin/main with 'git checkout -B', leaving such commits reachable only from the reflog, so the branch and the slot are left untouched and the claim goes on to the next slot index (hstack#3733). To free this index, ${ways}." >&2
  slot_skip_reasons+=("  - ${sname}: existing ${subject} ${2}; left untouched and the index skipped. To free it, ${ways}")
  if [[ "$reused_existing_claim" -eq 0 ]]; then
    rm -rf "$ld"
  else
    echo "NOTE: slot '${sname}' was already held by this session but its directory '${WORKTREE_ROOT}/${sname}' is gone; its lock '${ld}' is kept." >&2
  fi
  return 0
}
