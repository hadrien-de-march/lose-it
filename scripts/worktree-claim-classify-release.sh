# shellcheck shell=bash
# worktree-claim-classify.sh, part 4 of 8: force-release with lost metadata, lock worktree_path reads, the claimed-path probe and cleanable paths.
# Sourced by worktree-claim-classify.sh in file order (split for the size cap, #1489); not executable on its
# own.

# shellcheck source=worktree-claim-detach.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-detach.sh"

_force_release_slot_with_lost_metadata() {
  # Degraded-recovery path for slots whose ``worktree_path`` metadata
  # is missing or unreadable. Strategy:
  #   1. Probe ``git worktree list --porcelain`` for a registration we
  #      can attribute to this slot (via slot-root path OR canonical
  #      branch). A probe failure (``git`` error, not "no match") means
  #      we cannot tell whether a live registration exists, so we MUST
  #      refuse to drop the lock — a silent probe failure could strand
  #      a live worktree.
  #   2. If a registration is found AND the caller requires safety
  #      (non-destroy ``release --force`` / ``prune`` /
  #      ``reclaim-unused``), honor
  #      ``_worktree_lock_is_safe_to_reclaim`` before unregistering to
  #      avoid deleting a worktree with uncommitted / unpublished work
  #      (data-loss regression). Only the operator-explicit wipe path
  #      (``release --force --destroy``) skips that guard by design.
  #   3. If no registration matches, global-prune + drop lock (safe —
  #      prune only removes registrations whose disk path is gone).
  # Invoked ONLY from operator-explicit cleanup paths.
  local slot_dir="${1:-}"
  local context="${2:-force release with lost metadata}"
  # Optional flags:
  #   ``--require-safe`` — caller demands the reclaim-safety guard.
  #   Non-destroy ``release --force`` plus ``prune`` / ``reclaim-unused``
  #   supply it so we never silently delete uncommitted or unpublished
  #   work. The explicit wipe path ``release --force --destroy`` omits
  #   it because the operator chose to discard the slot.
  #   ``--allow-non-git-leftover-rm`` — once no git registration
  #   matches, a direct ``release <slot> --force`` may wipe a readable
  #   non-git leftover slot dir to clear the wedge. Bulk cleanup paths
  #   omit this flag so they preserve the lock breadcrumb instead.
  local require_safe=0 allow_non_git_leftover_rm=0
  _force_release_read_options "$context" "${@:3}" || return 1
  [[ -n "$slot_dir" ]] || {
    echo "ERROR: $context missing slot_dir argument." >&2
    return 1
  }
  local sname derived_wt_path expected_slot_root probe_rc
  sname="$(_slot_from_lock_dir "$slot_dir")"
  if [[ -n "$sname" ]]; then
    local __r__force_release_via_registry=''
    _force_release_via_registry
    [[ -z "$__r__force_release_via_registry" ]] || return "$__r__force_release_via_registry"
  else
    echo "ERROR: $context cannot resolve slot name from lock dir '$slot_dir'." >&2
    return 1
  fi
  # No registered worktree for this slot. BEFORE dropping the lock,
  # check the on-disk slot root: the git admin entry may be gone
  # while the ``${WORKTREE_ROOT}/<slot>`` directory still exists with
  # uncommitted or unpublished work. ``_cleanup_slot_root_leftover``
  # applies the ``--require-safe`` inspection and performs the
  # ``rm -rf`` under one roof, returning 1 loud when anything is
  # non-disposable (under --require-safe) or when the rm itself fails.
  # Then, before the global prune (a no-op for live registrations, so concurrent unrelated worktrees are
  # untouched), put back any checkout an interrupted removal staged: it is not live (hstack#6255).
  if ! _cleanup_slot_root_leftover "$expected_slot_root" "$context" "$require_safe" "$allow_non_git_leftover_rm" ||
    ! _wc_restore_staged_peers "$context"; then
    return 1
  fi
  local prune_output
  prune_output="$(git -C "$REPO" worktree prune --expire now 2>&1)" || {
    echo "ERROR: $context failed to prune dangling git worktree registrations: $(printf '%s' "$prune_output" | _compact_diag)" >&2
    return 1
  }
  _drop_slot_lock_loud "$slot_dir" "$context" || return 1
  return 0
}

# When the git worktree registry still holds the slot's own worktree, unregister it, clean the slot root and
# drop the lock
# Split out of _force_release_slot_with_lost_metadata for the size cap (#1489) and called in place, so it runs
# in _force_release_slot_with_lost_metadata's scope.
_force_release_via_registry() {
  expected_slot_root="$(_expected_slot_root_for_lock "$slot_dir" "$sname" "$context")" || { __r__force_release_via_registry=1; return 0; }
  derived_wt_path="$(_worktree_path_for_slot "$sname" "$expected_slot_root")"
  probe_rc=$?
  if [[ "$probe_rc" -ne 0 ]]; then
    echo "ERROR: $context could not probe git worktree registry (git exit=$probe_rc). Refusing to drop the lock so a live registration is not stranded." >&2
    { __r__force_release_via_registry=1; return 0; }
  fi
  if [[ -n "$derived_wt_path" ]]; then
    # Symlink-aware exact-root guard. ``_worktree_path_for_slot`` is
    # a prefix-matching probe — it can return ANY registered worktree
    # whose path is a descendant of ``${WORKTREE_ROOT}/${slot}``,
    # not just the slot root itself. If we proceed to unregister and
    # ``rm -rf`` the slot root based on a descendant match, we
    # collateral-delete unrelated nested repos / linked worktrees
    # that merely live under the slot dir. The fail-loud guard
    # canonicalizes both paths via ``pwd -P`` (handles symlink-spelt
    # equivalents like ``/var/...`` vs ``/private/var/...``) and
    # refuses degraded cleanup when they differ. (QTP #1604 reviewer
    # round-2 HIGH: v0.7.5 release shipped this regression by
    # dropping the guard; restored here for v0.7.6.)
    local slot_root="$expected_slot_root" slot_root_real derived_wt_path_real
    local __r__resolve_slot_root_and_derived_path='' __r__release_registry_derived_worktree=''
    _resolve_slot_root_and_derived_path
    [[ -z "$__r__resolve_slot_root_and_derived_path" ]] || { __r__force_release_via_registry="$__r__resolve_slot_root_and_derived_path"; return 0; }
    _release_registry_derived_worktree
    [[ -z "$__r__release_registry_derived_worktree" ]] || { __r__force_release_via_registry="$__r__release_registry_derived_worktree"; return 0; }
  fi
  return 0
}


# Unregister the slot's own registry-derived worktree when that is safe, clean the leftover slot root and drop
# the lock
# Split out of _force_release_slot_with_lost_metadata for the size cap (#1489) and called in place, so it runs
# in _force_release_slot_with_lost_metadata's scope.
_release_registry_derived_worktree() {
  if [[ "$derived_wt_path_real" != "$slot_root_real" ]]; then
    echo "ERROR: $context found nested git content via descendant worktree '$derived_wt_path' under slot root '$slot_root_real'. Refusing degraded cleanup — removing the slot root could delete unrelated nested repos/worktrees alongside that descendant." >&2
    { __r__release_registry_derived_worktree=1; return 0; }
  fi
  if (( require_safe == 1 )) && ! _worktree_lock_is_safe_to_reclaim "$derived_wt_path"; then
    echo "ERROR: $context found a live registration at '${derived_wt_path}' that is not safe to reclaim (uncommitted changes, unpublished commits, or live CWD). Refusing to drop the lock — use 'release <slot> --force' only after inspecting the worktree." >&2
    { __r__release_registry_derived_worktree=1; return 0; }
  fi
  if ! _remove_git_worktree_registration "$derived_wt_path" "$context (registry-derived)"; then
    echo "ERROR: $context refused to drop lock because the registry-derived unregister failed; investigate ${derived_wt_path} before retrying." >&2
    { __r__release_registry_derived_worktree=1; return 0; }
  fi
  # The derived path may have been a descendant of
  # ``$WORKTREE_ROOT/<slot>`` (the matcher accepts either the slot
  # root itself or a path under it), so ``_remove_git_worktree_
  # registration`` cleans the linked dir but can leave the parent
  # slot root behind — the next claim would then fail with
  # "points to an existing non-worktree path". Run the same slot-
  # root inspection the no-registry branch uses.
  if ! _cleanup_slot_root_leftover "$expected_slot_root" "$context" "$require_safe" "$allow_non_git_leftover_rm"; then
    { __r__release_registry_derived_worktree=1; return 0; }
  fi
  _drop_slot_lock_loud "$slot_dir" "$context" \
    && __r__release_registry_derived_worktree=0 || __r__release_registry_derived_worktree=1
  return 0
}


# The physical slot root and registry-derived worktree path (literal when absent), for the nested-content
# check
# Split out of _force_release_slot_with_lost_metadata for the size cap (#1489) and called in place, so it runs
# in _force_release_slot_with_lost_metadata's scope.
_resolve_slot_root_and_derived_path() {
  if [[ -e "$slot_root" ]]; then
    slot_root_real="$(cd "$slot_root" && pwd -P)" || {
      echo "ERROR: $context could not resolve slot root '$slot_root' while inspecting registry-derived path '$derived_wt_path'." >&2
      { __r__resolve_slot_root_and_derived_path=1; return 0; }
    }
  else
    slot_root_real="$slot_root"
  fi
  if [[ -e "$derived_wt_path" ]]; then
    derived_wt_path_real="$(cd "$derived_wt_path" && pwd -P)" || {
      echo "ERROR: $context could not resolve registry-derived path '$derived_wt_path' while inspecting slot root '$slot_root_real'." >&2
      { __r__resolve_slot_root_and_derived_path=1; return 0; }
    }
  else
    derived_wt_path_real="$derived_wt_path"
  fi
  return 0
}


# Read _force_release_slot_with_lost_metadata's options into its require_safe / allow_non_git_leftover_rm;
# 1 (reported, naming CONTEXT) on an unknown option. Split out of that function for the size cap (#1489).
_force_release_read_options() {
  local context="$1"
  shift
  local opt
  for opt in "$@"; do
    case "$opt" in
      --require-safe)
        require_safe=1
        ;;
      --allow-non-git-leftover-rm)
        allow_non_git_leftover_rm=1
        ;;
      *)
        echo "ERROR: $context received unknown option '$opt'." >&2
        return 1
        ;;
    esac
  done
}

# Drop a slot's lock dir and PROVE it is gone (hstack#2406). An unchecked
# ``rm -rf`` let release print "Released." and exit 0 while the lock dir
# survived, so the slot stayed claimed behind a success.
_drop_slot_lock_loud() {
  local slot_dir="$1" context="$2" diag=""
  if ! diag="$(rm -rf -- "$slot_dir" 2>&1)" || [[ -e "$slot_dir" ]]; then
    echo "ERROR: $context could not remove lock dir '$slot_dir' (${diag:-it still exists after rm -rf}); the slot is STILL CLAIMED." >&2
    return 1
  fi
}

_read_slot_worktree_path_loud() {
  local slot_dir="${1:-}"
  local context="${2:-worktree path read}"
  local cat_err cat_rc wt_path
  [[ -n "$slot_dir" ]] || {
    echo "ERROR: $context missing slot_dir argument." >&2
    return 1
  }
  if [[ ! -e "$slot_dir/worktree_path" ]]; then
    echo "ERROR: $context cannot identify the git worktree to unregister (lock's worktree_path file is missing)." >&2
    return 1
  fi
  local __r__cat_lock_worktree_path=''
  _cat_lock_worktree_path
  [[ -z "$__r__cat_lock_worktree_path" ]] || return "$__r__cat_lock_worktree_path"
  if [[ -z "$wt_path" ]]; then
    echo "ERROR: $context cannot identify the git worktree to unregister (lock's worktree_path file is empty)." >&2
    return 1
  fi
  printf '%s\n' "$wt_path"
}

# Read the lock's worktree_path file, reporting a failed read
# Split out of _read_slot_worktree_path_loud for the size cap (#1489) and called in place, so it runs in
# _read_slot_worktree_path_loud's scope.
_cat_lock_worktree_path() {
  cat_err="${TMPDIR:-/tmp}/hstack-wt-read-$$.err"
  : >"$cat_err"
  if wt_path=$(cat "$slot_dir/worktree_path" 2>"$cat_err"); then
    cat_rc=0
  else
    cat_rc=$?
  fi
  if [[ "$cat_rc" -ne 0 ]]; then
    echo "ERROR: $context failed to read lock worktree_path (exit=$cat_rc):" >&2
    cat "$cat_err" >&2 || true
    rm -f "$cat_err"
    { __r__cat_lock_worktree_path=1; return 0; }
  fi
  rm -f "$cat_err"
  return 0
}


_path_is_currently_claimed() {
  # True when *some* live claim lock points at ``$1``. Used by the
  # orphan-sweep path to skip worktrees that an active session owns
  # — sweeping those would yank the rug out from under a running
  # codex/claude child.
  #
  # Compares REAL paths (after symlink resolution) because
  # ``git worktree list --porcelain`` emits paths through realpath
  # while the claim's ``worktree_path`` file stores the literal
  # path the caller passed in. On macOS, ``/tmp/foo`` resolves to
  # ``/private/tmp/foo``; without realpath normalisation, every
  # ``/tmp``-rooted slot would look unclaimed and get swept on top
  # of a running session.
  local target="${1:-}"
  [[ -n "$target" ]] || return 1
  local target_real
  target_real="$(_realpath_even_if_missing "$target")"
  local slot_dir wp wp_real cat_rc cat_err
  for slot_dir in "${LOCK_PREFIX}"-*.lock; do
    [[ -d "$slot_dir" ]] || continue
    # Distinguish "path file missing" (slot existed but never wrote
    # its worktree_path — treat as not-this-target) from "path file
    # unreadable" (transient I/O error or bad permissions — fail
    # closed by claiming a match so sweep refuses to remove a slot
    # whose ownership we cannot verify). Previously
    # ``cat ... 2>/dev/null || echo ""`` collapsed both into
    # "no claim", letting sweep delete a held worktree on transient
    # I/O failure (hstack#196 review round 5 HIGH).
    if [[ ! -e "$slot_dir/worktree_path" ]]; then
      continue
    fi
    local __r__read_claimed_worktree_path=''
    _read_claimed_worktree_path
    [[ -z "$__r__read_claimed_worktree_path" ]] || return "$__r__read_claimed_worktree_path"
    [[ -n "$wp" ]] || continue
    if [[ "$wp" == "$target" ]]; then
      return 0
    fi
    wp_real="$(_realpath_even_if_missing "$wp")"
    if [[ "$wp_real" == "$target_real" ]]; then
      return 0
    fi
  done
  return 1
}

# Read one lock's worktree_path; an unreadable one counts as claimed (fail closed)
# Split out of _path_is_currently_claimed for the size cap (#1489) and called in place, so it runs in
# _path_is_currently_claimed's scope.
_read_claimed_worktree_path() {
  cat_err="${TMPDIR:-/tmp}/hstack-wt-claim-probe-$$.err"
  : >"$cat_err"
  if wp=$(cat "$slot_dir/worktree_path" 2>"$cat_err"); then
    cat_rc=0
  else
    cat_rc=$?
  fi
  if [[ "$cat_rc" -ne 0 ]]; then
    echo "worktree-claim: refusing to classify slot at '$slot_dir' as orphan-eligible: read of worktree_path failed (exit=$cat_rc):" >&2
    cat "$cat_err" >&2 || true
    rm -f "$cat_err"
    { __r__read_claimed_worktree_path=0; return 0; }
  fi
  rm -f "$cat_err"
  return 0
}


_worktree_cleanable_paths() {
  local wt_path="${1:-}"
  [[ -n "$wt_path" && -d "$wt_path" ]] || return 1
  [[ -d "$wt_path/.git" || -f "$wt_path/.git" ]] || return 1

  # Route stderr to a separate file so we can distinguish a clean
  # enumeration from one where git emitted warnings (e.g. "could not
  # open directory '.claude/': Permission denied" when the worktree
  # contains a 0o000 directory). ``git status --porcelain`` exits 0
  # in that scenario with EMPTY stdout — so without surfacing stderr,
  # an unreadable scratch directory would be silently classified as
  # safe-to-reset and destroyed by the subsequent ``git clean -fdx``.
  # hstack#185 review round 16 follow-up.
  local status_output status_err status_rc
  local __r__cleanable_git_status=''
  _cleanable_git_status
  [[ -z "$__r__cleanable_git_status" ]] || return "$__r__cleanable_git_status"
  printf '%s\n' "$status_output" \
    | while IFS= read -r status_line; do
        case "$status_line" in
          "?? "*)
            printf '%s\n' "${status_line:3}"
            ;;
          "!! "*)
            _ignored_path_is_in_python_build_env "$wt_path" "${status_line:3}" \
              || printf '%s\n' "${status_line:3}"
            ;;
        esac
      done \
    | _filter_disposable_untracked_paths "$wt_path"
}
