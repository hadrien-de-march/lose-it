#!/usr/bin/env bash
# Owned transactions run inside worktree-claim.sh's host-user kernel mutex.

_owned_error() {
  echo "worktree-claim: $owned_operation '$owned_path': $*; claim preserved" >&2
  return 1
}

_owned_help() {
  case "$1" in
    release-owned) echo "Usage: release-owned PATH --expected-identity DEV:INO --expected-head SHA --restore-ref REF" ;;
    checkout-owned) echo "Usage: checkout-owned PATH --expected-identity DEV:INO --target-sha SHA --fetch-ref REF" ;;
  esac
  echo "Requires an explicit exported claim token; validates ownership under the canonical mutation mutex."
}

# Called BEFORE the host-wide mutation mutex: a missing explicit token is refused from the environment alone,
# so the refusal never queues behind another tool's hold. Main run 46215332360 (29/11) timed this refusal out
# at 30 s in "waiting for kernel mutex" while a neighbour held it. Under the mutex the full check runs again.
_owned_require_explicit_token() {
  case "${1:-}" in release-owned|checkout-owned) ;; *) return 0 ;; esac
  [[ -z "$(resolve_first_nonempty_env "$claim_token_env_var_name" "HSTACK_CLAIM_TOKEN" "")" ]] || return 0
  local owned_operation="$1" owned_path="${2:-}"
  _owned_error "explicit $claim_token_env_var_name or HSTACK_CLAIM_TOKEN is required"
}

# The parsed identity, SHA and ref are well formed. Split out of _owned_parse.
_owned_validate_parsed() {
  [[ "$owned_identity" =~ ^[0-9]+:[0-9]+$ ]] || { _owned_error "--expected-identity must be DEV:INO"; return 1; }
  [[ "$owned_sha" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]] || { _owned_error "a full lowercase commit SHA is required"; return 1; }
  [[ -n "$owned_ref" && "$owned_ref" != -* ]] || { _owned_error "an explicit non-option ref is required"; return 1; }
  git check-ref-format --allow-onelevel "$owned_ref" || { _owned_error "invalid ref name $owned_ref"; return 1; }
}

# Record option $1 = $2 for this operation, refusing a duplicate or unknown one.
# Split out of _owned_parse.
_owned_set_option() {
  case "$owned_operation:$1" in
    *:--expected-identity) [[ -z "$owned_identity" ]] || { _owned_error "duplicate $1"; return 1; }; owned_identity="$2" ;;
    release-owned:--expected-head|checkout-owned:--target-sha) [[ -z "$owned_sha" ]] || { _owned_error "duplicate $1"; return 1; }; owned_sha="$2" ;;
    release-owned:--restore-ref|checkout-owned:--fetch-ref) [[ -z "$owned_ref" ]] || { _owned_error "duplicate $1"; return 1; }; owned_ref="$2" ;;
    *) _owned_error "unknown argument $1"; return 1 ;;
  esac
}

_owned_parse() {
  [[ $# -ge 1 && "$1" != -* ]] || { _owned_error "an explicit PATH is required"; return 1; }
  owned_path="$1"; shift
  while (( $# > 0 )); do
    [[ $# -ge 2 && -n "$2" ]] || { _owned_error "missing value for $1"; return 1; }
    _owned_set_option "$1" "$2" || return 1
    shift 2
  done
  _owned_validate_parsed
}

_owned_identity_matches() {
  python3 - "$owned_path" "$owned_identity" <<'PY'
import os
import stat
import sys

path, expected = sys.argv[1:]
try:
    if not os.path.isabs(path):
        raise ValueError("an absolute worktree path is required")
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("path must name a physical directory, not a symlink")
    observed = f"{info.st_dev}:{info.st_ino}"
    if observed != expected:
        raise ValueError(f"directory identity mismatch: expected {expected}, observed {observed}")
except (OSError, ValueError) as exc:
    print(f"worktree-claim: owned identity check for {path}: {exc}; claim preserved", file=sys.stderr)
    raise SystemExit(1) from exc
PY
}

_owned_find_claim() {
  local slot_dir candidate matches=0
  for slot_dir in "${LOCK_PREFIX}"-*.lock; do
    [[ -d "$slot_dir" ]] || continue
    candidate="$(cat "$slot_dir/worktree_path")" || {
      _owned_error "cannot read $slot_dir/worktree_path; claim uniqueness is unknown"
      return 1
    }
    if [[ "$owned_path" -ef "$candidate" ]]; then
      owned_lock="$slot_dir"
      matches=$((matches + 1))
    fi
  done
  [[ "$matches" -eq 1 ]] || { _owned_error "expected one matching claim under $LOCK_PREFIX, found $matches"; return 1; }
}

# The explicit claim token matches both the lock's token and the persisted
# marker (after the identity and claim checks). Split out of _owned_authenticate.
_owned_claim_token_matches() {
  local explicit_token saved_token marker_token
  explicit_token="$(resolve_first_nonempty_env "$claim_token_env_var_name" "HSTACK_CLAIM_TOKEN" "")"
  [[ -n "$explicit_token" ]] || { _owned_error "explicit $claim_token_env_var_name or HSTACK_CLAIM_TOKEN is required"; return 1; }
  _owned_identity_matches || return 1
  _owned_find_claim || return 1
  saved_token="$(cat "$owned_lock/token")" || { _owned_error "cannot read $owned_lock/token"; return 1; }
  marker_token="$(cat "$owned_path/.hstack-session-token")" || { _owned_error "cannot read persisted claim marker"; return 1; }
  [[ "$saved_token" == "$explicit_token" && "$marker_token" == "$explicit_token" ]] || { _owned_error "claim token mismatch"; return 1; }
}

_owned_authenticate() {
  local expected_root sname
  _owned_claim_token_matches || return 1
  sname="$(_slot_from_lock_dir "$owned_lock")"
  expected_root="$(cat "$owned_lock/slot_root_path")" || { _owned_error "cannot read exact claim-time slot root"; return 1; }
  _worktree_path_matches_expected_root "$owned_path" "$expected_root" "$owned_operation" || return 1
  _worktree_gitdir_matches_expected_slot "$owned_path" "$sname" "$owned_operation" || { _owned_error "Git registration does not match this repo and slot"; return 1; }
  local top
  top="$(git -C "$owned_path" rev-parse --show-toplevel)" || return 1
  [[ "$top" -ef "$owned_path" ]] || { _owned_error "path is not the Git worktree root"; return 1; }
}

_owned_require_clean() {
  local result
  if _worktree_has_tracked_or_staged_changes "$owned_path"; then
    _owned_error "tracked or staged changes prevent mutation"
    return 1
  else
    result=$?
  fi
  [[ "$result" -eq 1 ]] || { _owned_error "tracked/index state could not be inspected (exit=$result)"; return 1; }
}

# No nested Git entry lives in the worktree, and the probe itself succeeded.
# Split out of _owned_release_preflight.
_owned_no_nested_git() {
  local nested_status
  if _probe_nested_git_entry "$owned_path"; then
    _owned_error "nested Git entry $WORKTREE_NESTED_GIT_HIT prevents release"
    return 1
  else
    nested_status=$?
  fi
  [[ "$nested_status" -eq 1 ]] || { _owned_error "nested Git probe failed: ${WORKTREE_NESTED_GIT_ERROR:-unknown}"; return 1; }
}

_owned_release_preflight() {
  local actual cleanable published_refs
  actual="$(git -C "$owned_path" rev-parse --verify HEAD)" || return 1
  [[ "$actual" == "$owned_sha" ]] || { _owned_error "HEAD mismatch: expected $owned_sha, observed $actual"; return 1; }
  published_refs="$(git -C "$owned_path" for-each-ref --format='%(refname)' --contains="$owned_sha" refs/remotes/origin/)" || { _owned_error "cannot inspect published reachability of $owned_sha"; return 1; }
  [[ -n "$published_refs" ]] || { _owned_error "HEAD $owned_sha is not retained by an origin ref; push/fetch its source before release"; return 1; }
  owned_restore="$(git -C "$owned_path" rev-parse --verify "$owned_ref^{commit}")" || { _owned_error "restore ref $owned_ref cannot be resolved"; return 1; }
  git -C "$owned_path" merge-base --is-ancestor "$owned_restore" origin/main || { _owned_error "restore ref $owned_ref is not published in origin/main"; return 1; }
  _owned_no_nested_git || return 1
  cleanable="$(_worktree_cleanable_paths "$owned_path")" || { _owned_error "untracked paths could not be inspected"; return 1; }
}

_owned_release() {
  _owned_release_preflight || return 1
  git -C "$owned_path" switch --detach --quiet "$owned_restore" || { _owned_error "restore to $owned_restore failed"; return 1; }
  cmd_release "$(_slot_from_lock_dir "$owned_lock")"
}

_owned_checkout() {
  # Only FETCH_HEAD is read: --refmap= keeps the shared refs/remotes/origin/* out of it (hstack#5742).
  git -C "$owned_path" fetch --no-tags --refmap= origin "$owned_ref" || { _owned_error "fetch of $owned_ref failed"; return 1; }
  git -C "$owned_path" cat-file -e "$owned_sha^{commit}" || { _owned_error "requested commit $owned_sha is absent"; return 1; }
  git -C "$owned_path" merge-base --is-ancestor "$owned_sha" FETCH_HEAD || { _owned_error "requested commit $owned_sha is not reachable from fetched $owned_ref"; return 1; }
  git -C "$owned_path" switch --detach --quiet "$owned_sha" || { _owned_error "checkout of $owned_sha failed"; return 1; }
  cmd_touch_heartbeat "$(_slot_from_lock_dir "$owned_lock")"
}

cmd_owned() {
  local owned_operation="$1" owned_path="" owned_identity="" owned_sha="" owned_ref="" owned_lock="" owned_restore=""
  shift
  _owned_parse "$@" || return 1
  _owned_authenticate || return 1
  _owned_require_clean || return 1
  case "$owned_operation" in
    release-owned) _owned_release ;;
    checkout-owned) _owned_checkout ;;
  esac
}
