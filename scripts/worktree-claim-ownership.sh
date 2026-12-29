# shellcheck shell=bash
# worktree-claim helpers: when an agent is OVER and when a caller may release a slot it does not stand in
# (hstack#4316). Sourced by worktree-claim-clean.sh and worktree-claim-release.sh. Also which slot a path names
# (_path_is_in_worktree), for ``release`` and ``status``.
#
# Operator ruling 2026-11-14 ~15:05 Paris: a slot is released when its agent
# ends, the reaper takes the CLEAN, PUSHED trees of finished agents (their PR may still be open: the branch stays
# on the remote, so nothing is lost and the tree is recreated on demand), and a full checkout stays the default.
#
# Two ideas live here:
#   * _slot_owner_ended_reap: the proof `clean --auto-safe` (the hourly reclaimer) needs to release a slot
#     WITHOUT waiting for the heartbeat to go stale and the 24 h activity window to pass. The owner must be
#     PROVEN dead (its recorded session pid is gone, or the pid was reused by another process), and the tree must
#     be provably disposable: no process inside, no tracked, staged or non-disposable untracked change, nothing
#     unpublished, no nested repository, no keep marker, no git lock. Anything that cannot be read KEEPS the
#     tree, and the kept tree says why (ENDED_KEEP_REASON).
#   * _release_ownership_proven: `release` from OUTSIDE the worktree. The claim token printed at claim time
#     (--token, or exported), or the same agent session id the claim recorded, proves the caller owns the slot.

# The `owner_ended=kept(why)` token for the last slot _slot_owner_ended_reap kept although its owner had ended; empty
# when the owner is alive or unproven (the ordinary active/stale classification then speaks for the slot).
ENDED_KEEP_REASON=""
# A lock younger than this is a claim in progress, never an ended one (the same grace as _is_stale).
ENDED_CLAIM_GRACE_SECONDS=30

# 0 when the path $1 is the worktree $2 or lies inside it. Whole path components are compared, so ``imu-1`` never
# names ``imu-10``, and an empty worktree names nothing. ``-ef`` compares the folder itself: a macOS disk opens a
# folder under any letter case, so git's path of a worktree can differ from the one its claim recorded.
_path_is_in_worktree() {
  local at="$1" worktree="$2"
  [[ -n "$worktree" ]] || return 1
  while [[ -n "$at" ]]; do
    [[ "$at" != "$worktree" && ! "$at" -ef "$worktree" ]] || return 0
    [[ "$at" == */* ]] || return 1
    at="${at%/*}"
  done
  return 1
}

# 0 when the lock records a session pid that is PROVEN gone; 1 otherwise (alive, unprovable, or not recorded).
# The liveness tokens are _slot_session_pid_keep_reason's, so the two cannot disagree about what "alive" means.
_slot_owner_proven_dead() {
  local lock_dir="$1"
  [[ -e "$lock_dir/session_pid" ]] || return 1
  _slot_session_pid_keep_reason "$lock_dir" >/dev/null && return 1
  return 0
}

# Prints the reason of the lock (it may be empty) and returns 0 when git reports an operator lock on the worktree at
# $1; 1 when it does not; 2 when the list could not be read or searched (the caller keeps the tree).
_ended_git_lock_state() {
  local wt="$1" real listing why rc=0
  real="$(cd "$wt" && pwd -P)" || return 2
  listing="$(git -C "$REPO" worktree list --porcelain)" || rc=$?
  [[ "$rc" -eq 0 ]] || return 2
  why="$(awk -v a="worktree $wt" -v b="worktree $real" '
      $0 == a || $0 == b { found = 1; next }
      found && /^locked/ { print "locked:" substr($0, 8) }
      found && /^$/ { exit }' <<< "$listing")" || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo "WARNING: worktree-claim: git's list of worktrees could not be searched for '$wt' (awk exit $rc); its lock is unknown." >&2
    return 2
  fi
  [[ "$why" == locked:* ]] || return 1
  printf '%s\n' "${why#locked:}"
}

# Print the `keep_reason=...` token and return 0 when git holds the worktree at $1 locked, or cannot say. The lock is
# a human decision that outranks every proof of idleness, and git refuses to unregister a locked worktree: a release
# would save the work, move the checkout, fail and put it back on every run.
_slot_git_lock_keep_reason() {
  local why rc=0
  why="$(_ended_git_lock_state "$1")" || rc=$?
  case "$rc" in
    0) why="$(printf '%s' "${why:-no reason given}" | tr -cs '[:alnum:]._:#/-' '_')"
       echo "keep_reason=git-locked(${why:0:80})" ;;
    1) return 1 ;;
    *) echo "keep_reason=git-lock-unreadable" ;;
  esac
}

# Prints the name of a `.<name>-keep` marker at the worktree root and returns 0; 1 when none; 2 when unreadable.
# Any such marker keeps the tree, expired or not: a marker is an explicit "not this one".
_ended_keep_marker() {
  local wt="$1" found
  found="$(find "$wt" -maxdepth 1 -type f -name '.*-keep' -print)" || return 2
  [[ -n "$found" ]] || return 1
  printf '%s\n' "$(basename "${found%%$'\n'*}")"
}

# Print `owner_ended=kept(<name>)` and return 0 when probe $2 on worktree $3 reports its condition (status 0), or
# `owner_ended=kept(<name>-unprovable)` when it cannot answer (any status but 0 and 1). Returns 1 when it says no.
_ended_probe() {
  local name="$1" probe="$2" wt="$3" rc=0
  "$probe" "$wt" >/dev/null || rc=$?
  case "$rc" in
    0) echo "owner_ended=kept($name)" ;;
    1) return 1 ;;
    *) echo "owner_ended=kept($name-unprovable)" ;;
  esac
}

# Name WHY the tree of an ended owner is not disposable: print the keep token and return 0, or return 1 when no
# blocker is found. Only called after _worktree_lock_is_safe_to_reclaim said no, to put words on its verdict.
_ended_tree_blocker() {
  local wt="$1"
  _ended_probe live-process-in-worktree _has_live_cwd_in_worktree "$wt" && return 0
  _ended_probe uncommitted-or-untracked-changes _worktree_has_uncommitted_changes "$wt" && return 0
  _ended_probe unpublished-commits _worktree_has_unpublished_commits "$wt"
}

# Print the keep token and return 0 when a `.<name>-keep` marker is at the worktree root or cannot be read.
_ended_marker_reason() {
  local marker rc=0
  marker="$(_ended_keep_marker "$1")" || rc=$?
  case "$rc" in
    0) echo "owner_ended=kept(keep-marker:$marker)" ;;
    1) return 1 ;;
    *) echo "owner_ended=kept(keep-marker-unreadable)" ;;
  esac
}

# Print the keep token and return 0 when git reports an operator lock on the worktree or the list cannot be read.
_ended_git_lock_reason() {
  local rc=0
  _ended_git_lock_state "$1" >/dev/null || rc=$?
  case "$rc" in
    0) echo "owner_ended=kept(git-locked)" ;;
    1) return 1 ;;
    *) echo "owner_ended=kept(git-lock-unreadable)" ;;
  esac
}

# The proofs besides the tree itself: not an in-progress claim, no live claim pid, no keep marker, no git lock.
# Prints a keep token and returns 0 when one of them keeps the tree.
_ended_guard_reason() {
  local lock_dir="$1" wt="$2" reason
  if [[ "$(_lock_dir_age_seconds "$lock_dir")" -lt "$ENDED_CLAIM_GRACE_SECONDS" ]]; then
    echo "owner_ended=kept(claim-in-progress)"
    return 0
  fi
  reason="$(_slot_claim_pid_keep_reason "$wt")" && { echo "owner_ended=kept(${reason#keep_reason=})"; return 0; }
  _ended_marker_reason "$wt" && return 0
  _ended_git_lock_reason "$wt"
}

# Decide whether the slot of $1 (lock dir) at $2 (worktree) may be released because its owner ENDED. Returns 0
# only when every proof holds. Otherwise returns 1 and, when the owner HAD ended, leaves the reason in
# ENDED_KEEP_REASON. Runs unlocked in the survey and again under the mutex in clean-locked-slot.
_slot_owner_ended_reap() {
  local lock_dir="$1" wt="$2" nested_rc=0
  ENDED_KEEP_REASON=""
  _slot_owner_proven_dead "$lock_dir" || return 1
  [[ -d "$wt" && ( -d "$wt/.git" || -f "$wt/.git" ) ]] || { ENDED_KEEP_REASON="owner_ended=kept(worktree-path-unreadable)"; return 1; }
  ENDED_KEEP_REASON="$(_ended_guard_reason "$lock_dir" "$wt")" && return 1
  if ! _worktree_lock_is_safe_to_reclaim "$wt"; then
    ENDED_KEEP_REASON="$(_ended_tree_blocker "$wt")" || ENDED_KEEP_REASON="owner_ended=kept(tree-not-provably-disposable)"
    return 1
  fi
  _probe_nested_git_entry "$wt" || nested_rc=$?
  if [[ "$nested_rc" -ne 1 ]]; then
    ENDED_KEEP_REASON="owner_ended=kept(nested-git-entry)"
    return 1
  fi
  ENDED_KEEP_REASON=""
  return 0
}

# 0 when the caller PROVES it owns the slot of lock dir $1 for `release`: the claim token (--token, exported, or
# persisted in the worktree) equals the lock's, or the agent session id equals the one recorded at claim. An
# empty session id proves nothing. Prints which proof held on stderr so the log says how a release was allowed.
_release_ownership_proven() {
  local lock_dir="$1" locked_token="" caller_token locked_session="" caller_session
  # A lock field that is absent or unreadable proves nothing: it stays empty and never matches.
  [[ ! -r "$lock_dir/token" ]] || locked_token="$(<"$lock_dir/token")"
  caller_token="${release_token:-$(_session_token)}"
  if [[ -n "$locked_token" && "$locked_token" == "$caller_token" ]]; then
    return 0
  fi
  caller_session="${CLAUDE_CODE_SESSION_ID:-${CODEX_SESSION_ID:-}}"
  [[ ! -r "$lock_dir/session_id" ]] || locked_session="$(<"$lock_dir/session_id")"
  locked_session="${locked_session//[[:space:]]/}"
  if [[ -n "$caller_session" && "$caller_session" == "$locked_session" ]]; then
    echo "NOTE: release of slot '$(_slot_from_lock_dir "$lock_dir")' authorised by the agent session id recorded at claim (no claim token given)." >&2
    return 0
  fi
  return 1
}
