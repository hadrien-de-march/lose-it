# shellcheck shell=bash
# worktree-claim-classify.sh, part 2 of 8: slot-root recovery steps and the git registration probes (gitdir pointer, admin dir, common dir).
# Sourced by worktree-claim-classify.sh in file order (split for the size cap, #1489); not executable on its
# own.
# shellcheck source=worktree-claim-events.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-events.sh"  # the event log of every removal (actor-budgets-2026-12/1)

# Recover the slot root from the git worktree registry, else keep a claim-time root already absent from disk
# Split out of _expected_slot_root_for_lock for the size cap (#1489) and called in place, so it runs in
# _expected_slot_root_for_lock's scope.
_slot_root_from_registry() {
  local registry_probe_root="${legacy_missing_slot_root:-${WORKTREE_ROOT}/${slot_name}}"
  local registry_derived_wt_path registry_probe_status registry_derived_slot_root
  registry_derived_wt_path="$(_worktree_path_for_slot "$slot_name" "$registry_probe_root")"
  registry_probe_status=$?
  if [[ "$registry_probe_status" -ne 0 ]]; then
    echo "ERROR: $context could not recover a legacy slot root for slot '$slot_name' via the git worktree registry." >&2
    { __r__slot_root_from_registry=1; return 0; }
  fi
  if [[ -n "$registry_derived_wt_path" ]]; then
    registry_derived_slot_root="$(_slot_root_from_registry_match "$registry_derived_wt_path" "$slot_name" "$context registry-slot-root recovery")" || { __r__slot_root_from_registry=1; return 0; }
    printf '%s\n' "$registry_derived_slot_root"
    { __r__slot_root_from_registry=0; return 0; }
  fi
  if [[ -n "$legacy_missing_slot_root" ]]; then
    echo "NOTE: $context preserving lock worktree_path '$legacy_missing_slot_root' as the claim-time slot root because the recorded slot leaf is already absent and no slot-correlated registry match remains." >&2
    printf '%s\n' "$legacy_missing_slot_root"
    { __r__slot_root_from_registry=0; return 0; }
  fi
  return 0
}


# Recover the slot root of a legacy lock from its recorded worktree_path
# Split out of _expected_slot_root_for_lock for the size cap (#1489) and called in place, so it runs in
# _expected_slot_root_for_lock's scope.
_slot_root_from_legacy_worktree_path() {
  local legacy_wt_path legacy_cat_err legacy_cat_rc
  legacy_cat_err="${TMPDIR:-/tmp}/hstack-legacy-slot-root-read-$$.err"
  : >"$legacy_cat_err"
  if legacy_wt_path="$(cat "$slot_dir/worktree_path" 2>"$legacy_cat_err")"; then
    legacy_cat_rc=0
  else
    legacy_cat_rc=$?
  fi
  if [[ "$legacy_cat_rc" -ne 0 ]]; then
    echo "ERROR: $context failed to read lock worktree_path while recovering legacy slot root (exit=$legacy_cat_rc): $(printf '%s' "$(cat "$legacy_cat_err" 2>/dev/null)" | _compact_diag)." >&2
    rm -f "$legacy_cat_err"
    { __r__slot_root_from_legacy_worktree_path=1; return 0; }
  fi
  rm -f "$legacy_cat_err"
  if [[ -n "$legacy_wt_path" ]]; then
    local __r__check_legacy_worktree_path=''
    _check_legacy_worktree_path
    [[ -z "$__r__check_legacy_worktree_path" ]] || { __r__slot_root_from_legacy_worktree_path="$__r__check_legacy_worktree_path"; return 0; }
  fi
  return 0
}


# A legacy lock's worktree_path is the slot root when its gitdir proves it; otherwise remember it when it may
# be a missing slot root
# Split out of _expected_slot_root_for_lock for the size cap (#1489) and called in place, so it runs in
# _expected_slot_root_for_lock's scope.
_check_legacy_worktree_path() {
  local legacy_match_status
  if _worktree_gitdir_matches_expected_slot "$legacy_wt_path" "$slot_name" "$context legacy-slot-root validation"; then
    printf '%s\n' "$legacy_wt_path"
    { __r__check_legacy_worktree_path=0; return 0; }
  else
    legacy_match_status=$?
  fi
  if [[ "$legacy_match_status" -eq 2 ]]; then
    { __r__check_legacy_worktree_path=1; return 0; }
  fi
  local legacy_slot_root_status
  if _legacy_worktree_path_can_be_missing_slot_root "$legacy_wt_path" "$slot_name" "$context legacy-slot-root fallback"; then
    legacy_missing_slot_root="$legacy_wt_path"
  else
    legacy_slot_root_status=$?
  fi
  if [[ "${legacy_slot_root_status:-0}" -eq 2 ]]; then
    { __r__check_legacy_worktree_path=1; return 0; }
  fi
  return 0
}


# Use the lock's slot_root_path when it can be read and proven to belong to the slot
# Split out of _expected_slot_root_for_lock for the size cap (#1489) and called in place, so it runs in
# _expected_slot_root_for_lock's scope.
_slot_root_from_slot_root_path() {
  local cat_err cat_rc slot_root
  _read_lock_slot_root_path
  [[ -z "$__r__slot_root_from_slot_root_path" ]] || return 0
  if [[ -z "$slot_root" ]]; then
    echo "ERROR: $context found an empty lock slot_root_path file." >&2
    { __r__slot_root_from_slot_root_path=1; return 0; }
  fi
  local __r__accept_recorded_slot_root=''
  _accept_recorded_slot_root
  [[ -z "$__r__accept_recorded_slot_root" ]] || { __r__slot_root_from_slot_root_path="$__r__accept_recorded_slot_root"; return 0; }
  echo "NOTE: $context ignoring lock slot_root_path '$slot_root' because it could not be proven to belong to slot '$slot_name'; falling back to legacy recovery." >&2
  return 0
}

# Read the lock's slot_root_path file, reporting a failed read
# Split out of _slot_root_from_slot_root_path for the size cap (#1489) and called in place, so it runs in
# _slot_root_from_slot_root_path's scope.
_read_lock_slot_root_path() {
  cat_err="${TMPDIR:-/tmp}/hstack-slot-root-read-$$.err"
  : >"$cat_err"
  if slot_root="$(cat "$slot_dir/slot_root_path" 2>"$cat_err")"; then
    cat_rc=0
  else
    cat_rc=$?
  fi
  if [[ "$cat_rc" -ne 0 ]]; then
    echo "ERROR: $context failed to read lock slot_root_path (exit=$cat_rc): $(printf '%s' "$(cat "$cat_err" 2>/dev/null)" | _compact_diag)." >&2
    rm -f "$cat_err"
    { __r__slot_root_from_slot_root_path=1; return 0; }
  fi
  rm -f "$cat_err"
  return 0
}


# Print the recorded slot root and stop when its gitdir, home branch or claim-time worktree proves it belongs
# to the slot
# Split out of _expected_slot_root_for_lock for the size cap (#1489) and called in place, so it runs in
# _expected_slot_root_for_lock's scope.
_accept_recorded_slot_root() {
  local proof_status=0
  _recorded_slot_root_is_registered || proof_status=$?
  if [[ "$proof_status" -ne 0 && "$proof_status" -ne 2 ]]; then
    proof_status=0
    _lock_slot_root_matches_missing_claim_time_worktree "$slot_dir" "$slot_root" "$slot_name" "$context slot-root fallback" || proof_status=$?
    [[ "$proof_status" -ne 0 ]] || echo "NOTE: $context preserving lock slot_root_path '$slot_root' as the claim-time slot root because the matching recorded worktree is already absent." >&2
  fi
  case "$proof_status" in
    0)
      printf '%s\n' "$slot_root"
      __r__accept_recorded_slot_root=0
      ;;
    2) __r__accept_recorded_slot_root=1 ;;
  esac
  return 0
}

# 0 when the recorded slot root's gitdir, or else its home branch, proves it belongs to the slot; 2 on a probe
# error, which stops the search; otherwise the home-branch probe's own status. Runs in
# _accept_recorded_slot_root's scope (#1489).
_recorded_slot_root_is_registered() {
  local gitdir_status=0
  _worktree_gitdir_matches_expected_slot "$slot_root" "$slot_name" "$context slot-root validation" || gitdir_status=$?
  [[ "$gitdir_status" -ne 0 && "$gitdir_status" -ne 2 ]] || return "$gitdir_status"
  _worktree_home_branch_lives_under_slot_root "$slot_root" "$slot_name" "$context slot-root validation"
}


_path_is_missing_without_ambiguity() {
  local target_path="${1:-}"
  local context="${2:-path existence probe}"
  [[ -n "$target_path" ]] || {
    echo "ERROR: $context missing target path." >&2
    return 2
  }
  local probe_output probe_rc
  # The lstat probe lives next to this file (#1489 moved it out of a heredoc); exit 0/1/2 = missing/exists/error.
  if probe_output="$(python3 "$WORKTREE_CLASSIFY_DIR/worktree_claim_missing_path_probe.py" "$target_path")"; then
    probe_rc=0
  else
    probe_rc=$?
  fi
  case "$probe_rc" in
    0) return 0 ;;
    1) return 1 ;;
    2)
      echo "ERROR: $context could not determine whether '$target_path' is missing: $(printf '%s' "$probe_output" | _compact_diag)." >&2
      return 2
      ;;
    *)
      echo "ERROR: $context existence probe for '$target_path' failed unexpectedly (python exit=$probe_rc: $(printf '%s' "$probe_output" | _compact_diag))." >&2
      return 2
      ;;
  esac
}

# Print the physical path of $REPO's git common dir; 2 (reported, naming CONTEXT) when git cannot tell or
# the path cannot be resolved. Shared by the two registration probes, which carried it verbatim (#1489).
_repo_git_common_dir_real() {
  local context="$1"
  local git_common_dir_output git_common_dir_err git_common_dir_rc git_common_dir
  git_common_dir_err="${TMPDIR:-/tmp}/hstack-git-common-dir-$$.err"
  : >"$git_common_dir_err"
  if git_common_dir_output="$(git -C "$REPO" rev-parse --git-common-dir 2>"$git_common_dir_err")"; then
    git_common_dir_rc=0
  else
    git_common_dir_rc=$?
  fi
  if [[ "$git_common_dir_rc" -ne 0 ]]; then
    echo "ERROR: $context could not resolve git common dir for repo '$REPO' (git exit=$git_common_dir_rc: $(printf '%s' "$(cat "$git_common_dir_err" 2>/dev/null)" | _compact_diag))." >&2
    rm -f "$git_common_dir_err"
    return 2
  fi
  rm -f "$git_common_dir_err"
  git_common_dir="${git_common_dir_output%%$'\n'*}"
  if [[ "$git_common_dir" != /* ]]; then
    git_common_dir="${REPO}/${git_common_dir}"
  fi
  git_common_dir="$(_realpath_even_if_missing "$git_common_dir")" || {
    echo "ERROR: $context could not resolve git common dir '$git_common_dir' for repo '$REPO'." >&2
    return 2
  }
  printf '%s\n' "$git_common_dir"
}

_worktree_gitdir_matches_expected_slot() {
  local wt_path="${1:-}"
  local slot_name="${2:-}"
  local context="${3:-worktree registration probe}"
  [[ -n "$wt_path" && -n "$slot_name" ]] || return 1

  local git_common_dir expected_admin_dir expected_admin_dir_real gitdir_path gitdir_read_status gitdir_path_real
  git_common_dir="$(_repo_git_common_dir_real "$context")" || return 2

  local __r__resolve_expected_admin_dir=''
  _resolve_expected_admin_dir
  [[ -z "$__r__resolve_expected_admin_dir" ]] || return "$__r__resolve_expected_admin_dir"

  [[ -f "$wt_path/.git" ]] || return 1
  local __r__read_worktree_gitdir_pointer=''
  _read_worktree_gitdir_pointer
  [[ -z "$__r__read_worktree_gitdir_pointer" ]] || return "$__r__read_worktree_gitdir_pointer"
  if [[ "$gitdir_path" != /* ]]; then
    gitdir_path="${wt_path}/${gitdir_path}"
  fi
  gitdir_path_real="$(_realpath_even_if_missing "$gitdir_path")" || {
    echo "ERROR: $context could not resolve gitdir path '$gitdir_path' from '$wt_path/.git'." >&2
    return 2
  }
  [[ "$gitdir_path_real" == "$expected_admin_dir_real" ]]
}

# Read the gitdir pointer of the worktree's .git file
# Split out of _worktree_gitdir_matches_expected_slot for the size cap (#1489) and called in place, so it runs
# in _worktree_gitdir_matches_expected_slot's scope.
_read_worktree_gitdir_pointer() {
  if gitdir_path="$(_read_gitdir_pointer_path_loud "$wt_path/.git" "$context")"; then
    :
  else
    gitdir_read_status=$?
  fi
  if [[ "${gitdir_read_status:-0}" -eq 1 ]]; then
    { __r__read_worktree_gitdir_pointer=1; return 0; }
  fi
  if [[ "${gitdir_read_status:-0}" -eq 2 ]]; then
    { __r__read_worktree_gitdir_pointer=2; return 0; }
  fi
  return 0
}


# Resolve the slot's admin dir under the common dir; a missing one means no match
# Split out of _worktree_gitdir_matches_expected_slot for the size cap (#1489) and called in place, so it runs
# in _worktree_gitdir_matches_expected_slot's scope.
_resolve_expected_admin_dir() {
  expected_admin_dir="${git_common_dir}/worktrees/${slot_name}"
  if expected_admin_dir_real="$(_realpath_even_if_missing "$expected_admin_dir")"; then
    :
  else
    local missing_expected_admin_status
    if _path_is_missing_without_ambiguity "$expected_admin_dir" "$context expected-admin-dir probe"; then
      { __r__resolve_expected_admin_dir=1; return 0; }
    else
      missing_expected_admin_status=$?
    fi
    if [[ "$missing_expected_admin_status" -eq 2 ]]; then
      { __r__resolve_expected_admin_dir=2; return 0; }
    fi
    echo "ERROR: $context could not resolve expected admin dir '$expected_admin_dir' for slot '$slot_name'." >&2
    { __r__resolve_expected_admin_dir=2; return 0; }
  fi
  return 0
}


_worktree_git_admin_dir_matches_missing_expected_slot() {
  local wt_path="${1:-}"
  local slot_name="${2:-}"
  local context="${3:-worktree registration probe}"
  [[ -n "$wt_path" && -n "$slot_name" ]] || return 1

  local expected_match_status=0
  _worktree_gitdir_matches_expected_slot "$wt_path" "$slot_name" "$context" || expected_match_status=$?
  [[ "$expected_match_status" -ne 1 && "$expected_match_status" -ne 2 ]] || return "$expected_match_status"
  local git_common_dir
  git_common_dir="$(_repo_git_common_dir_real "$context")" || return 2

  local expected_admin_dir
  expected_admin_dir="${git_common_dir}/worktrees/${slot_name}"
  local missing_expected_admin_status
  if _path_is_missing_without_ambiguity "$expected_admin_dir" "$context expected-admin-dir probe"; then
    return 0
  else
    missing_expected_admin_status=$?
  fi
  if [[ "$missing_expected_admin_status" -eq 1 ]]; then
    return 1
  fi
  return 2
}
