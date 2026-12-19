# shellcheck shell=bash
# shellcheck source=worktree-claim-ownership.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-ownership.sh"
# worktree-claim helpers: the ``release`` subcommand and its parts. Sourced by
# worktree-claim.sh (split out of worktree-claim-status.sh for the size cap, #1489).

cmd_release() {
  # Parse args order-independently so all historical forms work:
  #   release [path_or_slot] [--force]
  #   release --force [path_or_slot]
  #   release [path_or_slot] --quarantine-on-refusal
  #   release [path_or_slot] --destroy
  #   release <path_or_slot> --token=<claim token>   # from OUTSIDE the worktree (hstack#4316)
  # ``path_or_slot`` defaults to $PWD.
  #
  # Flag contract (hstack#251):
  #   * normal release: refuses tracked/staged changes and unpublished
  #     commits, but drops untracked-only leftovers once those probes
  #     are clean. Auto-reclaim paths stay stricter because they are
  #     not an explicit operator release.
  #   * ``--force``: bypass the session-token ownership check ONLY.
  #     Stale foreign-session locks are exactly what --force exists for.
  #     Work-preservation guards still run; if a guard would refuse,
  #     --force AUTO-QUARANTINES to the incidents sidecar (the
  #     recoverable path operators reaching for --force already
  #     wanted). --force does NOT destroy work.
  #   * ``--quarantine-on-refusal``: explicit daemon-child cleanup
  #     contract — same auto-quarantine behavior, but without the
  #     token-bypass that --force grants. Used by the own-pr daemon's
  #     trap so a child cleanly releases its own slot and migrates
  #     unpushed work instead of leaking the slot.
  #   * ``--destroy``: the ONLY flag that wipes recoverable work.
  #     Skips work-preservation guards entirely (token check still
  #     gates non-force callers). Use only when the operator has
  #     already inspected the worktree and confirmed the unpublished
  #     commits / dirty tree are not worth keeping. ``--destroy`` is
  #     mutually exclusive with ``--quarantine-on-refusal`` — pick the
  #     intent explicitly.
  #
  # Ownership proof, from inside or outside the worktree (hstack#4316): the claim token (``--token=<T>``, the
  # exported claim token, or the one persisted in the worktree) OR the agent session id recorded at claim. A
  # caller that proves neither is refused as before.
  #
  # Live recovery incident driving this contract: 2026-04-25 QTP daemon
  # leak of slot ``morpheus-6`` (commit ``d848184c`` was about to be
  # destroyed by ``release --force`` because --force pre-#251 silently
  # bypassed the unpublished-commit guard, leaving operators no safe
  # way to clear a foreign-token lock without losing work).
  local target=""
  local force=0
  local quarantine_on_refusal=0
  local destroy=0 release_token=""
  local __r__release_parse_args=''
  _release_parse_args "$@"
  [[ -z "$__r__release_parse_args" ]] || return "$__r__release_parse_args"
  local __r__release_check_intent=''
  _release_check_intent
  [[ -z "$__r__release_check_intent" ]] || return "$__r__release_check_intent"

  # Track slots whose ``worktree_path`` was present but unreadable
  # — if the target is a path we can't match otherwise, we must
  # surface the loud read failure for those slots instead of
  # degrading to "not found" (review round 3 MEDIUM on #208).
  local -a unreadable_slots=()
  for slot_dir in "${LOCK_PREFIX}"-*.lock; do
    [[ -d "$slot_dir" ]] || continue
    local wt_path sname
    sname="$(_slot_from_lock_dir "$slot_dir")"
    _release_read_candidate_path
    # Exact match, OR descendant boundary (``$wt_path/`` prefix) —
    # NOT a plain ``$wt_path*`` prefix, which was matching sibling
    # slots that happened to share a numeric-suffix prefix string
    # (e.g. ``/tmp/worktrees/imu-nerona-10`` releasing the lock for
    # ``imu-nerona-1`` because the latter's path is a string prefix
    # of the former). The ``/`` boundary ensures only a true
    # descendant matches.
    if [[ "$target" == "$wt_path" ]] \
       || [[ -n "$wt_path" && "$target" == "$wt_path/"* ]] \
       || [[ "$target" == "$sname" ]]; then
      local __r__release_matched_slot=''
      _release_matched_slot
      [[ -z "$__r__release_matched_slot" ]] || return "$__r__release_matched_slot"
    fi
  done
  local __r__release_report_unreadable_slots=''
  _release_report_unreadable_slots
  [[ -z "$__r__release_report_unreadable_slots" ]] || return "$__r__release_report_unreadable_slots"
  echo "No matching slot found." >&2
  return 1
}

# Default the target to $PWD and refuse --destroy together with --quarantine-on-refusal
# Split out of cmd_release for the size cap (#1489) and called in place, so it runs in cmd_release's scope.
_release_check_intent() {
  target="${target:-$PWD}"
  if (( destroy == 1 && quarantine_on_refusal == 1 )); then
    echo "ERROR: --destroy and --quarantine-on-refusal are mutually exclusive; pick one explicit intent." >&2
    { __r__release_check_intent=1; return 0; }
  fi
  return 0
}

# Read a candidate slot quietly: an unreadable worktree_path is remembered in unreadable_slots and read as
# empty
# Split out of cmd_release for the size cap (#1489) and called in place, so it runs in cmd_release's scope.
_release_read_candidate_path() {
  # Quiet read: siblings iterated before the target can have
  # corrupt metadata without killing the whole release.
  if [[ -e "$slot_dir/worktree_path" ]] \
       && ! wt_path=$(cat "$slot_dir/worktree_path" 2>/dev/null); then
    wt_path=""
    unreadable_slots+=("$slot_dir")
  fi
  [[ -n "${wt_path+x}" ]] || wt_path=""
  return 0
}

# Parse the release flags (--force, --quarantine-on-refusal, --destroy) and the optional path_or_slot target
# Split out of cmd_release for the size cap (#1489) and called in place, so it runs in cmd_release's scope.
_release_parse_args() {
  while (($# > 0)); do
    case "$1" in
      --force) force=1 ;;
      --quarantine-on-refusal) quarantine_on_refusal=1 ;;
      --destroy) destroy=1 ;;
      --) shift; [[ $# -gt 0 ]] && target="$1" && shift; break ;;
      -*) _release_take_other_flag "$1" ;;
      *) _release_take_target "$1" ;;
    esac
    [[ -z "$__r__release_parse_args" ]] || return 0
    shift
  done
  return 0
}

# A flag release has no arm for: ``--token=<T>``, else an error that sets __r__release_parse_args=1.
_release_take_other_flag() {
  case "$1" in
    --token=*) _release_take_token "${1#--token=}" ;;
    *)
      echo "ERROR: unknown flag to release: $1" >&2
      __r__release_parse_args=1
      ;;
  esac
}

# ``--token=<T>``: the claim token that proves ownership from outside the worktree. An empty value sets
# __r__release_parse_args=1.
_release_take_token() {
  if [[ -z "$1" ]]; then
    echo "ERROR: release --token=<T> needs the claim token printed at claim time (the HSTACK_CLAIM_TOKEN export)." >&2
    __r__release_parse_args=1
    return 0
  fi
  release_token="$1"
}

# A positional path_or_slot: the first becomes ``target``; a second sets __r__release_parse_args=1.
_release_take_target() {
  if [[ -z "$target" ]]; then
    target="$1"
  else
    echo "ERROR: release takes at most one path_or_slot argument; got extra: $1" >&2
    __r__release_parse_args=1
  fi
  return 0
}

# No slot matched: when some slots have unreadable worktree_path files, surface each loud cause and refuse
# Split out of cmd_release for the size cap (#1489) and called in place, so it runs in cmd_release's scope.
_release_report_unreadable_slots() {
  # Target didn't match any slot. If one or more slots had an
  # UNREADABLE ``worktree_path`` file, any of them could have been
  # the target — surface the loud cause so ``release <path>``
  # doesn't degrade to a generic "not found" (review round 3
  # MEDIUM on #208).
  if [[ "${#unreadable_slots[@]}" -gt 0 ]]; then
    local u_slot u_sname
    for u_slot in "${unreadable_slots[@]}"; do
      u_sname="$(_slot_from_lock_dir "$u_slot")"
      _read_slot_worktree_path_loud "$u_slot" "release candidate slot '$u_sname'" >/dev/null || true
    done
    echo "ERROR: release could not match target '$target' AND one or more slots have unreadable worktree_path files (see above). Aborting so the operator can investigate the unreadable slot(s) before releasing by a fallback route." >&2
    { __r__release_report_unreadable_slots=1; return 0; }
  fi
  return 0
}

# Release the slot cmd_release matched: degraded recovery for lost metadata, the slot-root and token checks,
# the work-preservation guards, then the worktree and lock removal
# Split out of cmd_release for the size cap (#1489) and called in place, so it runs in cmd_release's scope.
_release_matched_slot() {
  # We matched the slot we intend to release. Read the recorded
  # worktree_path so we can unregister it precisely. If metadata
  # is missing/unreadable, normal release still refuses (silent
  # corruption must not take down a live worktree registration)
  # but ``--force`` unlocks a degraded-recovery path: best-effort
  # ``git worktree prune --expire now`` globally plus lock removal,
  # so operators can reclaim a slot wedged by a corrupt lock dir.
  local release_wt_read_err=0
  wt_path="$(_read_slot_worktree_path_loud "$slot_dir" "release slot '$sname'")" || release_wt_read_err=1
  _release_slot_with_lost_metadata
  [[ -z "$__r__release_matched_slot" ]] || return 0
  local expected_slot_root
  _release_check_slot_ownership
  [[ -z "$__r__release_matched_slot" ]] || return 0
  _release_guard_local_work
  [[ -z "$__r__release_matched_slot" ]] || return 0
  _release_remove_worktree
  [[ -z "$__r__release_matched_slot" ]] || return 0
  _drop_slot_lock_loud "$slot_dir" "release slot '$sname'" || { __r__release_matched_slot=1; return 0; }
  echo "Released."
  { __r__release_matched_slot=0; return 0; }
  return 0
}

# The matched slot must sit under its expected slot root, and without --force the lock's session token must be
# ours
# Split out of _release_matched_slot for the size cap (#1489) and called in place, so it runs in
# _release_matched_slot's scope.
_release_check_slot_ownership() {
  expected_slot_root="$(_expected_slot_root_for_lock "$slot_dir" "$sname" "release slot '$sname'")" || { __r__release_matched_slot=1; return 0; }
  if [[ -n "$wt_path" ]]; then
    if ! _worktree_path_matches_expected_root "$wt_path" "$expected_slot_root" "release slot '$sname'"; then
      { __r__release_matched_slot=1; return 0; }
    fi
  fi
  # Session-token ownership check: bypass requires --force. The
  # token check and the work-preservation guards used to be bundled
  # in a single ``if (( force == 0 ))`` block, which meant --force
  # silently destroyed unpublished commits. They are now split:
  # --force only bypasses the token check; preservation runs below.
  if (( force == 0 )); then
    if ! _release_ownership_proven "$slot_dir"; then
      echo "ERROR: $(_session_token_mismatch_reason "$sname")" >&2
      { __r__release_matched_slot=1; return 0; }
    fi
  fi
  return 0
}

# Remove the matched slot's worktree: --destroy wipes registration or directory, a normal release unregisters
# it
# Split out of _release_matched_slot for the size cap (#1489) and called in place, so it runs in
# _release_matched_slot's scope.
_release_remove_worktree() {
  if (( destroy == 1 )); then
    if ! _destroy_git_worktree_registration_or_directory "$wt_path" "$expected_slot_root" "$sname" "release --destroy slot '$sname'"; then
      { __r__release_matched_slot=1; return 0; }
    fi
  else
    if ! _remove_git_worktree_registration "$wt_path" "release slot '$(_slot_from_lock_dir "$slot_dir")'"; then
      { __r__release_matched_slot=1; return 0; }
    fi
  fi
  return 0
}

# The work-preservation guards (skipped by --destroy): refuse, or quarantine to the incidents sidecar, a
# worktree with local changes, unpublished commits or a nested repo
# Split out of _release_matched_slot for the size cap (#1489) and called in place, so it runs in
# _release_matched_slot's scope.
_release_guard_local_work() {
  # Work-preservation guards: run unless --destroy was passed.
  # When a guard would refuse, --force OR --quarantine-on-refusal
  # both auto-migrate to the incidents sidecar (preserves the
  # unpushed work for operator recovery via 'incidents' subcommand
  # and frees the slot for the next claim). Without either flag
  # the historical refuse-and-leak behavior is preserved so
  # interactive operators still see the loud guard.
  if (( destroy == 0 )); then
    local effective_quarantine="$quarantine_on_refusal"
    if (( force == 1 )); then
      effective_quarantine=1
    fi
    if [[ ! -e "$wt_path" && ! -L "$wt_path" ]]; then
      echo "NOTE: release found no worktree at '$wt_path'; pruning dangling git worktree registration." >&2
    else
      _release_check_tracked_changes
      [[ -z "$__r__release_matched_slot" ]] || return 0
      _release_check_unpublished_commits
      [[ -z "$__r__release_matched_slot" ]] || return 0
      _release_check_nested_and_untracked
      [[ -z "$__r__release_matched_slot" ]] || return 0
    fi
  fi
  return 0
}

# Refuse a worktree holding a nested git entry (or whose probe failed), then note untracked-only leftovers
# that release drops
# Split out of _release_guard_local_work for the size cap (#1489) and called in place, so it runs in
# _release_guard_local_work's scope.
_release_check_nested_and_untracked() {
  # Probe nested repos BEFORE filtering disposable leftovers:
  # a standalone repo hidden under ``__pycache__/`` or any
  # other disposable path is still a nested git repo that plain
  # ``git worktree remove --force`` would delete.
  local nested_probe_status
  if _probe_nested_git_entry "$wt_path"; then
    echo "ERROR: release refuses to remove worktree '$wt_path' because a nested git entry lives there ('$WORKTREE_NESTED_GIT_HIT'). Plain 'release' would delete that nested repo via 'git worktree remove --force'; inspect the nested repo or pass --destroy only if you intentionally want to wipe the entire slot." >&2
    { __r__release_matched_slot=1; return 0; }
  else
    nested_probe_status=$?
  fi
  if [[ "$nested_probe_status" -eq 2 ]]; then
    echo "ERROR: release nested-git probe of '$wt_path' failed: ${WORKTREE_NESTED_GIT_ERROR:-unknown probe error}. Refusing to remove the worktree." >&2
    { __r__release_matched_slot=1; return 0; }
  fi
  local untracked_only_paths
  if ! untracked_only_paths="$(_worktree_cleanable_paths "$wt_path")"; then
    echo "ERROR: could not confirm whether worktree '$wt_path' has only untracked local files." >&2
    { __r__release_matched_slot=1; return 0; }
  fi
  if [[ -n "$untracked_only_paths" ]]; then
    echo "NOTE: release is dropping untracked-only files in '$wt_path' (tracked/staged diff and unpublished-commit checks are clean)." >&2
  fi
  return 0
}

# Refuse (or quarantine) a worktree with unpublished commits, or whose probe failed
# Split out of _release_guard_local_work for the size cap (#1489) and called in place, so it runs in
# _release_guard_local_work's scope.
_release_check_unpublished_commits() {
  local unpublished_status
  if _worktree_has_unpublished_commits "$wt_path"; then
    if (( effective_quarantine == 1 )); then
      echo "NOTE: release would refuse on unpublished commits in '$wt_path'; quarantining to incidents sidecar (operator recovery via 'incidents' subcommand)." >&2
      if _migrate_slot_to_incident "$slot_dir" "$wt_path" "release_refused_unpublished_commits" "$wt_path"; then
        { __r__release_matched_slot=0; return 0; }
      fi
      echo "ERROR: quarantine-on-refusal migration failed for '$wt_path'; original lock preserved." >&2
      { __r__release_matched_slot=1; return 0; }
    fi
    echo "ERROR: release would remove worktree '$wt_path' with unpublished commits; pass --quarantine-on-refusal to migrate the work to the incidents sidecar, or --destroy to wipe it (irreversible). Merged-PR proof: ${WORKTREE_MERGED_PR_PROOF_NOTE:-not attempted}." >&2
    { __r__release_matched_slot=1; return 0; }
  else
    unpublished_status=$?
  fi
  if [[ "$unpublished_status" -ne 1 ]]; then
    echo "ERROR: could not confirm whether worktree '$wt_path' has unpublished commits: ${WORKTREE_UNPUBLISHED_COMMITS_ERROR:-unknown probe error}. Refusing to remove the worktree." >&2
    { __r__release_matched_slot=1; return 0; }
  fi
  return 0
}

# Refuse (or quarantine) a worktree whose tracked or staged diff is non-empty, or whose probe failed
# Split out of _release_guard_local_work for the size cap (#1489) and called in place, so it runs in
# _release_guard_local_work's scope.
_release_check_tracked_changes() {
  local tracked_status
  if _worktree_has_tracked_or_staged_changes "$wt_path"; then
    if (( effective_quarantine == 1 )); then
      echo "NOTE: release would refuse on uncommitted local changes in '$wt_path'; quarantining to incidents sidecar (operator recovery via 'incidents' subcommand)." >&2
      if _migrate_slot_to_incident "$slot_dir" "$wt_path" "release_refused_uncommitted_changes" "$wt_path"; then
        { __r__release_matched_slot=0; return 0; }
      fi
      echo "ERROR: quarantine-on-refusal migration failed for '$wt_path'; original lock preserved." >&2
      { __r__release_matched_slot=1; return 0; }
    fi
    echo "ERROR: release would remove worktree '$wt_path' with local changes (tracked or staged diff is non-empty); pass --quarantine-on-refusal to migrate the work to the incidents sidecar, or --destroy to wipe it (irreversible)." >&2
    { __r__release_matched_slot=1; return 0; }
  else
    tracked_status=$?
  fi
  if [[ "$tracked_status" -ne 1 ]]; then
    echo "ERROR: could not confirm whether worktree '$wt_path' has tracked or staged local changes." >&2
    { __r__release_matched_slot=1; return 0; }
  fi
  return 0
}

# The matched slot's worktree_path metadata is unreadable: only --force may release it, through the degraded
# prune + lock removal
# Split out of _release_matched_slot for the size cap (#1489) and called in place, so it runs in
# _release_matched_slot's scope.
_release_slot_with_lost_metadata() {
  if [[ "$release_wt_read_err" -ne 0 ]]; then
    if (( force == 1 )); then
      local degraded_release_context="release --force slot '$sname'"
      local -a degraded_release_args=()
      if (( destroy == 1 )); then
        degraded_release_context="release --force --destroy slot '$sname'"
      else
        degraded_release_args+=(--require-safe)
        degraded_release_args+=(--allow-non-git-leftover-rm)
      fi
      if _force_release_slot_with_lost_metadata "$slot_dir" "$degraded_release_context" "${degraded_release_args[@]}"; then
        echo "Released (degraded: worktree_path metadata was lost; pruned dangling registrations)."
        { __r__release_matched_slot=0; return 0; }
      fi
      { __r__release_matched_slot=1; return 0; }
    fi
    echo "ERROR: re-run with --force to release this slot through the degraded recovery path (best-effort prune + lock removal)." >&2
    { __r__release_matched_slot=1; return 0; }
  fi
  return 0
}
