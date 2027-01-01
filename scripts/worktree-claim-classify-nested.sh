# shellcheck shell=bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# worktree-claim-classify.sh, part 3 of 8: nested git entries, destroying a worktree, the registry lookup for a slot and leftover slot-root cleanup.
# Sourced by worktree-claim-classify.sh in file order (split for the size cap, #1489); not executable on its
# own.

WORKTREE_NESTED_GIT_HIT=""
WORKTREE_NESTED_GIT_ERROR=""

# Classify ONE ``.git`` entry found below a slot root. Prints the refusal
# reason and returns 0 when the entry makes the slot unsafe to delete;
# returns 1 when it is safe to delete around (a submodule pointer) or is
# neither a file nor a directory.
#
# The cleanup decision depends on what ``.git`` is:
#   * DIRECTORY -> standalone clone -> REFUSE: deletion orphans the
#     repo entirely.
#   * FILE w/ ``gitdir: .../worktrees/...`` -> linked worktree (another
#     repo registered this path) -> REFUSE: the OUTER repo
#     ``.git/worktrees/<name>`` still references this path and
#     ``rm -rf`` corrupts that registration.
#   * FILE w/ ``gitdir: .../modules/...`` -> submodule -> SAFE: the real
#     module state lives outside the slot under the host repo
#     ``.git/modules``; the in-tree ``.git`` file is just a pointer.
#   * FILE w/ any other gitdir form -> REFUSE: unknown means unsafe.
#
# The ``case`` MUST stay in this function and out of the caller command
# substitution. Darwin /bin/bash 3.2 reads the bare ``)`` that closes a
# case pattern inside ``$( ... )`` as the end of the substitution, so the
# inline form died with exit 127 on every call there while ``bash -n`` and
# every bash 4+ accepted it (hstack#1832).
# ``tests/test_bash32_case_in_command_substitution.py`` guards the class.
_nested_git_entry_refusal() {
  local git_entry="${1:-}"
  local gitdir_target
  if [[ -d "$git_entry" ]]; then
    printf '%s (standalone repo)\n' "$git_entry"
    return 0
  fi
  [[ -f "$git_entry" ]] || return 1
  gitdir_target="$(sed -n 's/^gitdir: //p' "$git_entry" 2>/dev/null | head -1)"
  case "$gitdir_target" in
    */worktrees/*)
      printf '%s (linked worktree -> %s)\n' "$git_entry" "$gitdir_target"
      return 0
      ;;
    */modules/*)
      return 1
      ;;
    *)
      printf '%s (unknown gitdir form: %s)\n' "$git_entry" "$gitdir_target"
      return 0
      ;;
  esac
}

_probe_nested_git_entry() {
  local root_path="${1:-}"
  WORKTREE_NESTED_GIT_HIT=""
  WORKTREE_NESTED_GIT_ERROR=""
  [[ -d "$root_path" ]] || return 1

  local nested_find_err nested_find_rc=0
  nested_find_err="${TMPDIR:-/tmp}/hstack-nested-git-$$.err"
  : >"$nested_find_err"
  # The first ``.git`` below the root that makes deletion unsafe wins;
  # see ``_nested_git_entry_refusal`` for the per-entry predicate.
  WORKTREE_NESTED_GIT_HIT="$(
    find "$root_path" -mindepth 2 -name .git -print 2>"$nested_find_err" \
      | while IFS= read -r _gp; do
          if _nested_git_entry_refusal "$_gp"; then
            break
          fi
        done
  )" || nested_find_rc=$?
  # 141 beside a hit is the loop's own stop (``find`` lost its reader), so the hit answers. Any other failure is told.
  if [[ "$nested_find_rc" -ne 0 && ! ( "$nested_find_rc" -eq 141 && -n "$WORKTREE_NESTED_GIT_HIT" ) ]]; then
    WORKTREE_NESTED_GIT_ERROR="$(cat "$nested_find_err" 2>/dev/null | _compact_diag)"
    rm -f "$nested_find_err"
    return 2
  fi
  rm -f "$nested_find_err"
  [[ -n "$WORKTREE_NESTED_GIT_HIT" ]]
}

_destroy_git_worktree_registration_or_directory() {
  # Destructive recovery path for slots whose on-disk directory still
  # exists but whose parent-repo ``.git/worktrees/<slot>`` metadata has
  # already disappeared. ``git worktree remove --force`` refuses that
  # shape with "not a working tree"; because the caller passed
  # ``--destroy``, fall back to removing the directory directly and
  # pruning any remaining metadata. Non-destroy callers still use
  # ``_remove_git_worktree_registration`` and fail closed.
  local wt_path="${1:-}"
  local expected_slot_root="${2:-}"
  local slot_name="${3:-}"
  local context="${4:-worktree destroy}"
  if [[ -z "$wt_path" ]]; then
    _remove_git_worktree_registration "$wt_path" "$context"
    return $?
  fi

  if ! _worktree_path_matches_expected_root "$wt_path" "$expected_slot_root" "$context"; then
    return 1
  fi
  _wc_restore_before_prune "$context" "$wt_path" || return 1  # restore or refuse BEFORE any prune (hstack#6255)

  local __r__destroy_worktree_directory='' wc_event_private; wc_event_private="$(_wc_event_measure "$wt_path")"
  _destroy_worktree_directory
  [[ -z "$__r__destroy_worktree_directory" ]] || return "$__r__destroy_worktree_directory"

  local prune_output
  prune_output="$(git -C "$REPO" worktree prune --expire now 2>&1)" || {
    echo "ERROR: $context failed to prune git worktree metadata for '$wt_path': $(printf '%s' "$prune_output" | _compact_diag)" >&2
    return 1
  }
  _wc_event_removed "$context" "$wt_path" "$wc_event_private"
  return 0
}

# Unregister the worktree directory; when git refuses because its admin dir is already gone, remove the
# validated slot directory itself
# Split out of _destroy_git_worktree_registration_or_directory for the size cap (#1489) and called in place,
# so it runs in _destroy_git_worktree_registration_or_directory's scope.
_destroy_worktree_directory() {
  if [[ -e "$wt_path" || -L "$wt_path" ]]; then
    local remove_output
    if remove_output="$(git -C "$REPO" worktree remove --force "$wt_path" 2>&1)"; then
      :
    else
      local missing_expected_admin_status
      if _worktree_git_admin_dir_matches_missing_expected_slot "$wt_path" "$slot_name" "$context"; then
        echo "NOTE: $context could not unregister '$wt_path' because '$wt_path/.git' still points at the expected now-missing admin dir for slot '$slot_name'; removing the validated slot directory directly because --destroy was requested." >&2
        rm -rf "$wt_path" || {
          echo "ERROR: $context failed to remove orphaned worktree directory '$wt_path'." >&2
          { __r__destroy_worktree_directory=1; return 0; }
        }
      else
        missing_expected_admin_status=$?
        if [[ "$missing_expected_admin_status" -eq 2 ]]; then
          { __r__destroy_worktree_directory=1; return 0; }
        fi
        echo "ERROR: $context failed to unregister git worktree '$wt_path': $(printf '%s' "$remove_output" | _compact_diag)" >&2
        { __r__destroy_worktree_directory=1; return 0; }
      fi
    fi
  fi
  return 0
}


_worktree_path_for_slot() {
  local list_output_diag
  # Cross-check the linked-worktree registry for ANY registration that
  # plausibly belongs to a slot whose breadcrumb metadata has been
  # lost, without trusting the lock's ``worktree_path`` file. Two
  # matchers — either is sufficient, so an operator who manually
  # switched the worktree off ``worktree-home/<slot>`` can still be
  # reconciled as long as the registration path stayed under the
  # slot's canonical ``WORKTREE_ROOT/<slot>`` directory:
  #
  #   1. branch ``refs/heads/worktree-home/<slot>`` matches.
  #   2. worktree path == ``WORKTREE_ROOT/<slot>`` (or descends from it).
  #
  # Prints the matched path on stdout (empty if no match). Exit codes:
  #
  #   0 — probe succeeded; stdout holds the matched path, or is empty
  #        when nothing matched
  #   1 — ``git worktree list --porcelain`` itself failed (the caller
  #        MUST refuse to drop the lock; a silent probe failure could
  #        leave a live registration stranded)
  local slot_name="${1:-}"
  local expected_slot_root="${2:-}"
  [[ -n "$slot_name" ]] || return 1
  [[ -n "$expected_slot_root" ]] || expected_slot_root="${WORKTREE_ROOT}/${slot_name}"
  local list_output
  _worktree_capture list_output list_output_diag git -C "$REPO" worktree list --porcelain || return 1
  # ``git worktree list --porcelain`` emits realpaths — on macOS the
  # configured ``WORKTREE_ROOT`` may live behind ``/var ->
  # /private/var`` or any other symlink indirection, so comparing the
  # raw concatenation would miss a live registration even though the
  # slot root is the same physical directory. Resolve the expected
  # path through ``pwd -P`` before comparing. Three cases:
  #   1. path does not exist on disk → raw compare is safe (a live
  #      registration at a non-existent path is impossible).
  #   2. path exists AND ``cd`` + ``pwd -P`` succeeds → use resolved.
  #   3. path exists BUT ``cd`` fails (permission/I/O) → probe error,
  #      fail loud so the caller refuses to drop the lock.
  local expected_path="$expected_slot_root"
  local expected_real
  local __r__resolve_expected_slot_path=''
  _resolve_expected_slot_path
  [[ -z "$__r__resolve_expected_slot_path" ]] || return "$__r__resolve_expected_slot_path"
  local branch_ref="refs/heads/worktree-home/${slot_name}"
  # ``expected`` is a PATH and travels through ``ENVIRON`` for the reason
  # spelled out at ``_worktree_tree_verdict``: ``-v`` would escape-decode a
  # path containing a literal ``\t``, the comparison below would miss, and this
  # function would report NO worktree for a slot that has one. ``branch_ref``
  # stays a ``-v`` assignment because a ref cannot carry the escape --
  # ``git check-ref-format 'refs/heads/a\tb'`` refuses it (measured).
  printf '%s\n' "$list_output" \
    | HSTACK_SLOT_EXPECTED_PATH="$expected_real" \
      awk -v branch_ref="$branch_ref" '
    BEGIN { expected = ENVIRON["HSTACK_SLOT_EXPECTED_PATH"] }
    /^worktree / {
      path = substr($0, 10)
      if (path == expected || index(path, expected "/") == 1) {
        print path
        found = 1
        exit
      }
    }
    $0 == "branch " branch_ref {
      if (path != "") { print path; found = 1; exit }
    }
    END { if (!found) exit 0 }
  '
  return 0
}

# The physical path of the expected slot root, or the literal one when it does not exist
# Split out of _worktree_path_for_slot for the size cap (#1489) and called in place, so it runs in
# _worktree_path_for_slot's scope.
_resolve_expected_slot_path() {
  if [[ -e "$expected_path" ]]; then
    local cd_err
    cd_err="$(cd "$expected_path" 2>&1 >/dev/null)" || {
      echo "ERROR: _worktree_path_for_slot could not resolve '$expected_path' (cd failed: $(printf '%s' "$cd_err" | _compact_diag))." >&2
      { __r__resolve_expected_slot_path=1; return 0; }
    }
    expected_real="$(cd "$expected_path" && pwd -P)" || { __r__resolve_expected_slot_path=1; return 0; }
  else
    expected_real="$expected_path"
  fi
  return 0
}


_cleanup_slot_root_leftover() {
  # Inspect and, when safe, remove ``${WORKTREE_ROOT}/<slot>`` after
  # the git-side cleanup in the degraded-recovery path. Used by both
  # the registry-match branch (derived_wt_path may be a descendant,
  # leaving the parent slot root behind) and the no-registry branch
  # (git never saw the slot or it was externally pruned).
  #
  # Args: $1 = expected slot-root path; $2 = context string for
  #       diagnostics; $3 = require_safe flag (1 = refuse
  #       non-disposable leftover,
  #            0 = operator-explicit bypass, rm unconditionally);
  #       $4 = allow_non_git_leftover_rm flag (1 = a targeted
  #            ``release <slot> --force`` may wipe a readable non-git
  #            leftover dir once no git registration matches,
  #            0 = bulk cleanup must preserve the breadcrumb when a
  #            non-git leftover dir is non-empty).
  #
  # Return codes:
  #   0 — slot root is absent or was safely removed.
  #   1 — inspection refused the rm (caller must surface the failure
  #       and preserve the lock) OR ``rm`` itself failed loud.
  local slot_root="${1:-}"
  local context="${2:-slot-root cleanup}"
  local require_safe="${3:-0}"
  local allow_non_git_leftover_rm="${4:-0}"
  [[ -n "$slot_root" ]] || return 0
  [[ -e "$slot_root" ]] || return 0
  if (( require_safe == 1 )); then
    # Same inspection as the dedicated no-registry branch in
    # ``_force_release_slot_with_lost_metadata`` (see that function's
    # comments for the shape taxonomy).
    if [[ -e "$slot_root/.git" ]]; then
      if ! _worktree_lock_is_safe_to_reclaim "$slot_root"; then
        echo "ERROR: $context found a non-disposable worktree at '$slot_root' (uncommitted changes, unpublished commits, or live CWD). Refusing to drop the lock — inspect '$slot_root' and use 'release <slot> --force' once the work is saved." >&2
        return 1
      fi
    else
      local __r__require_disposable_non_git_leftover=''
      _require_disposable_non_git_leftover
      [[ -z "$__r__require_disposable_non_git_leftover" ]] || return "$__r__require_disposable_non_git_leftover"
      # A targeted ``release <slot> --force`` is allowed to clear a
      # readable non-git leftover dir once the git-side probe proves no
      # registration matches this slot. Bulk cleanup commands above keep
      # the breadcrumb instead. The nested-git probe below still rejects
      # any standalone clone or linked worktree before ``rm -rf``.
    fi
  fi
  local __r__refuse_nested_git_entry=''
  _refuse_nested_git_entry
  [[ -z "$__r__refuse_nested_git_entry" ]] || return "$__r__refuse_nested_git_entry"
  local rm_err
  rm_err="$(rm -rf "$slot_root" 2>&1)" || {
    echo "ERROR: $context failed to remove leftover slot root '$slot_root': $(printf '%s' "$rm_err" | _compact_diag); next claim may fail with 'existing non-worktree path'." >&2
    return 1
  }
  return 0
}

# Refuse to remove a slot root holding a nested git entry, or whose subtree could not be probed
# Split out of _cleanup_slot_root_leftover for the size cap (#1489) and called in place, so it runs in
# _cleanup_slot_root_leftover's scope.
_refuse_nested_git_entry() {
  # Nested-git probe — applies even under the operator-explicit
  # ``release --force`` bypass. ``_worktree_path_for_slot`` matches
  # any registered worktree whose path is a DESCENDANT of
  # ``$WORKTREE_ROOT/<slot>``, so a degraded recovery can land here
  # with the parent slot root still containing UNRELATED nested git
  # registrations or standalone clones. ``rm -rf`` would
  # collateral-delete that nested data and corrupt its git
  # metadata. Refuse loudly; operator can run
  # ``git -C <nested> worktree move ...`` to relocate before
  # retrying. (QTP #1598)
  if [[ -d "$slot_root" ]]; then
    local nested_probe_status
    if _probe_nested_git_entry "$slot_root"; then
      echo "ERROR: $context refuses to remove '$slot_root' because a nested git entry lives there ('$WORKTREE_NESTED_GIT_HIT'). 'rm -rf' would corrupt nested linked worktrees or standalone clones. Investigate manually." >&2
      { __r__refuse_nested_git_entry=1; return 0; }
    else
      nested_probe_status=$?
    fi
    if [[ "$nested_probe_status" -eq 2 ]]; then
      echo "ERROR: $context nested-git probe of '$slot_root' failed: ${WORKTREE_NESTED_GIT_ERROR:-unknown probe error}. Refusing to drop the lock — an unreadable subtree could hide a nested registration." >&2
      { __r__refuse_nested_git_entry=1; return 0; }
    fi
  fi
  return 0
}


# A leftover without .git may be dropped only when it is a readable directory that is empty or explicitly
# allowed to go
# Split out of _cleanup_slot_root_leftover for the size cap (#1489) and called in place, so it runs in
# _cleanup_slot_root_leftover's scope.
_require_disposable_non_git_leftover() {
  if [[ ! -d "$slot_root" ]]; then
    echo "ERROR: $context found leftover content at '$slot_root' (path exists but is not a directory). Refusing to drop the lock — inspect the path and use 'release <slot> --force' once safe." >&2
    { __r__require_disposable_non_git_leftover=1; return 0; }
  fi
  local __r__require_readable_slot_root=''
  _require_readable_slot_root
  [[ -z "$__r__require_readable_slot_root" ]] || { __r__require_disposable_non_git_leftover="$__r__require_readable_slot_root"; return 0; }
  local first_leftover_entry find_err find_rc=0
  local __r__find_first_leftover_entry=''
  _find_first_leftover_entry
  [[ -z "$__r__find_first_leftover_entry" ]] || { __r__require_disposable_non_git_leftover="$__r__find_first_leftover_entry"; return 0; }
  if [[ -n "$first_leftover_entry" ]] && (( allow_non_git_leftover_rm == 0 )); then
    echo "ERROR: $context found leftover non-git content under '$slot_root'. Refusing to drop the lock — bulk cleanup cannot prove those files are disposable, so the ownership breadcrumb must remain for operator review." >&2
    { __r__require_disposable_non_git_leftover=1; return 0; }
  fi
  return 0
}


# The first entry under the leftover slot root, refusing when the scan fails
# Split out of _cleanup_slot_root_leftover for the size cap (#1489) and called in place, so it runs in
# _cleanup_slot_root_leftover's scope.
_find_first_leftover_entry() {
  find_err="${TMPDIR:-/tmp}/hstack-degrade-find-$$.err"
  : >"$find_err"
  if first_leftover_entry="$(
    find "$slot_root" -mindepth 1 -maxdepth 1 -print -quit 2>"$find_err"
  )"; then
    find_rc=0
  else
    find_rc=$?
  fi
  if [[ "$find_rc" -ne 0 ]]; then
    echo "ERROR: $context could not enumerate '$slot_root' after the readability probe (find exit=$find_rc: $(printf '%s' "$(cat "$find_err" 2>/dev/null)" | _compact_diag)). Refusing to drop the lock — a partial scan could hide operator data." >&2
    rm -f "$find_err"
    { __r__find_first_leftover_entry=1; return 0; }
  fi
  rm -f "$find_err"
  return 0
}


# Refuse when the leftover slot root cannot be listed: an unreadable leftover could hide operator data
# Split out of _cleanup_slot_root_leftover for the size cap (#1489) and called in place, so it runs in
# _cleanup_slot_root_leftover's scope.
_require_readable_slot_root() {
  local ls_err ls_rc=0
  ls_err="${TMPDIR:-/tmp}/hstack-degrade-ls-$$.err"
  : >"$ls_err"
  ls -A "$slot_root" >/dev/null 2>"$ls_err" || ls_rc=$?
  if [[ "$ls_rc" -ne 0 ]]; then
    echo "ERROR: $context could not probe '$slot_root' (ls exit=$ls_rc: $(printf '%s' "$(cat "$ls_err" 2>/dev/null)" | _compact_diag)). Refusing to drop the lock — an unreadable leftover could hide operator data." >&2
    rm -f "$ls_err"
    { __r__require_readable_slot_root=1; return 0; }
  fi
  rm -f "$ls_err"
  return 0
}
