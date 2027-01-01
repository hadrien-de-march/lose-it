# shellcheck shell=bash
# worktree-claim helpers: the ``sweep-orphans`` subcommand and its parts. Sourced by
# worktree-claim.sh (split out of worktree-claim-status.sh for the size cap, #1489).
#
# LOCKING (hstack#2981, the ``prune`` / ``reclaim-unused`` shape of #3008). A top-level ``sweep-orphans``
# holds NO mutex while it surveys: the per-worktree probes (``lsof +D``, ``git status``, unpublished-commit
# checks) are slow on a loaded host, and ``--dry-run`` never takes it at all. Each worktree the survey would
# remove is handed to ``sweep-orphan-locked``, a re-execution of worktree-claim.sh under the mutex for that one
# path, bounded by HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS. The locked step re-reads ``git worktree
# list`` and re-runs the unchanged ``_sweep_one_worktree`` for that path from scratch -- still registered,
# still not the main checkout, still unclaimed, every safety probe again -- so a claim or new work that landed
# between the survey and the removal keeps the worktree. Started inside a caller's transaction, the sweep
# decides and removes in-process, as before.
SWEEP_PER_CANDIDATE_MUTEX=0

# Write ``git worktree list --porcelain -z`` for $REPO to a new temp file and print its path.
# ``-z``, read back with ``read -r -d ''``, because a worktree path may hold a newline that a
# line read splits into two bogus entries. Returns 1, naming the cause, when git fails.
_sweep_capture_worktree_list() {
  local out err rc=0
  out="$(mktemp "${TMPDIR:-/tmp}/sweep-orphans-list.XXXXXX")" || { echo "ERROR: sweep-orphans: mktemp failed" >&2; return 1; }
  err="$(mktemp "${TMPDIR:-/tmp}/sweep-orphans-err.XXXXXX")" || { rm -f "$out"; echo "ERROR: sweep-orphans: mktemp failed" >&2; return 1; }
  git -C "$REPO" worktree list --porcelain -z >"$out" 2>"$err" || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo "ERROR: 'git -C $REPO worktree list --porcelain -z' failed (rc=$rc): $(tr '\n' ' ' <"$err")" >&2
    rm -f "$out" "$err"
    return 1
  fi
  rm -f "$err"
  printf '%s' "$out"
}

# True for a top-level ``sweep-orphans``: no mutex context inherited from a caller's transaction.
_sweep_orphans_surveys_unlocked() {
  [[ "${1:-}" == sweep-orphans ]] || return 1
  [[ -z "${HSTACK_WORKTREE_MUTATION_FD+x}" && -z "${HSTACK_WORKTREE_MUTATION_PID+x}" ]]
}

# Unlocked survey only: run the locked step for the current candidate and fold its verdict into the
# sweep's counters. Returns 1 to END the sweep when the step ended with something other than a verdict.
_sweep_orphan_run_candidate() {
  local rc=0 force_arg=()
  [[ "$force" -eq 1 ]] && force_arg=(--force)
  python3 "$_wc_dir/worktree_mutation_lock.py" --exec-bounded "$MAINTENANCE_HOLD_BOUND_SECONDS" \
    "$BASH" "$_wc_entry" sweep-orphan-locked "$wt_path" ${force_arg[@]+"${force_arg[@]}"} || rc=$?
  case "$rc" in
    0) removed=$((removed + 1)) ;;
    4) skipped=$((skipped + 1)) ;;
    3) failed=$((failed + 1)) ;;
    *)
      failed=$((failed + 1))
      echo "ERROR: sweep-orphans: the locked step for '$wt_path' ended with status $rc (124 = held the mutex past the ${MAINTENANCE_HOLD_BOUND_SECONDS}s hold bound, HSTACK_WORKTREE_MAINTENANCE_HOLD_BOUND_SECONDS), which is not a verdict (0 removed, 3 failed, 4 kept); the sweep ended without touching later worktrees." >&2
      return 1
      ;;
  esac
  return 0
}

# ``sweep-orphan-locked <path> [--force]``: internal to a top-level sweep-orphans, always run under the mutex
# (the entry point takes it for this subcommand). Exit 0 removed; 3 the removal failed; 4 kept: no longer
# registered, now claimed, or no longer safe (the step prints its own skip line).
# Return 0 when <path> is still a LINKED worktree of $REPO, read NUL-delimited so its exact bytes match.
# 4 = no longer registered (removed by someone else since the survey: nothing left to decide), or the main
# checkout (an internal entry point is not authorisation: the FIRST entry is never swept); 3 = list unreadable.
_sweep_locked_target_is_linked() {
  local list_file attr first=1 found=0
  list_file="$(_sweep_capture_worktree_list)" || return 3
  while IFS= read -r -d '' attr; do
    case "$attr" in
      "worktree $1") found=$((2 - first)); break ;;
      "worktree "*) first=0 ;;
    esac
  done <"$list_file"
  rm -f "$list_file"
  [[ "$found" -ne 0 ]] || return 4
  if [[ "$found" -eq 1 ]]; then
    echo "ERROR: sweep-orphan-locked: refusing '$1': it is the main checkout of $REPO, not a linked worktree." >&2
    return 4
  fi
  return 0
}

# Resolve $2 with ``pwd -P`` into the variable named $1, byte for byte. A bare ``$(...)`` strips EVERY
# trailing newline, so a path ending in one resolved to a different string (hstack#2981): repo_real and wt_real
# are compared byte for byte, so both go through here. Returns non-zero, assigning nothing, when cd fails.
_sweep_resolve_real() {
  local __sweep_resolved
  __sweep_resolved="$(CDPATH='' cd -- "$2" && pwd -P && printf x)" || return 1
  __sweep_resolved="${__sweep_resolved%x}"
  printf -v "$1" '%s' "${__sweep_resolved%$'\n'}"
}

cmd_sweep_orphan_locked() {
  if [[ $# -lt 1 || $# -gt 2 || -z "$1" || ( $# -eq 2 && "$2" != --force ) ]]; then
    echo "ERROR: sweep-orphan-locked is internal to sweep-orphans: expected <worktree-path> [--force], got $# argument(s): '$*'." >&2
    return 1
  fi
  local dry_run=0 force=0 repo_real line="worktree $1" wt_path wt_real
  local inspected=0 removed=0 skipped=0 failed=0
  [[ $# -eq 2 ]] && force=1
  _sweep_locked_target_is_linked "$1" || return $?
  # Checked: this step runs in the sweep's ``|| rc`` context (errexit off), and an empty repo_real would stop
  # _sweep_one_worktree from recognising the main checkout.
  if ! _sweep_resolve_real repo_real "$REPO" || [[ -z "$repo_real" ]]; then
    echo "ERROR: sweep-orphan-locked: cannot resolve the real path of REPO='$REPO'; keeping '$1'." >&2
    return 3
  fi
  _sweep_one_worktree
  [[ "$failed" -eq 0 ]] || return 3
  [[ "$removed" -ne 0 ]] || return 4
}

cmd_sweep_orphans() {
  # Remove git worktree registrations that no longer have a backing
  # claim lock. Covers two distinct zombie modes the per-slot
  # cleanup paths cannot:
  #   1. Worktrees in pools the claim system never managed (e.g.
  #      ``CodexWorktrees/...`` populated by direct ``codex exec -C
  #      <path>`` invocations).
  #   2. Worktrees whose lock dir was rm'd by hand or by an earlier
  #      version of this script before the ``_remove_git_worktree_
  #      registration`` cleanup landed.
  #
  # Safety: a worktree is only swept when ALL of these hold:
  #   - no live claim lock points at its path
  #   - the path is gone from disk OR ``_worktree_lock_is_safe_to_reclaim``
  #     returns true (no live CWD, no uncommitted state or state git
  #     cannot see, no unpublished commits, no nested repository)
  # This means a stray Codex worktree with WIP that was never
  # committed stays put; the operator has to clear it explicitly.
  #
  # Modes:
  #   --dry-run   list what would be removed, change nothing
  #   --force     remove even when ``_worktree_lock_is_safe_to_reclaim``
  #               refuses (use only when you've eyeballed the listed
  #               paths yourself)
  local dry_run=0 force=0
  local __r__sweep_orphans_parse_args=''
  _sweep_orphans_parse_args "$@"
  [[ -z "$__r__sweep_orphans_parse_args" ]] || return "$__r__sweep_orphans_parse_args"

  local list_file
  list_file="$(_sweep_capture_worktree_list)" || return 1
  local repo_real
  if ! _sweep_resolve_real repo_real "$REPO" || [[ -z "$repo_real" ]]; then
    echo "ERROR: sweep-orphans: cannot resolve the real path of REPO='$REPO'; nothing was swept." >&2
    rm -f "$list_file"
    return 1
  fi

  local inspected=0 removed=0 skipped=0 failed=0 line wt_path wt_real
  while IFS= read -r -d '' line; do
    _sweep_one_worktree || break
  done <"$list_file"
  rm -f "$list_file"

  local action_label="removed"
  [[ "$dry_run" -eq 1 ]] && action_label="would-remove"
  echo "sweep-orphans summary: inspected=$inspected $action_label=$removed skipped=$skipped failed=$failed force=$force dry_run=$dry_run"
  [[ "$failed" -eq 0 ]]
}

# Parse the sweep-orphans flags (--dry-run, --force) into the caller's dry_run and force
# Split out of cmd_sweep_orphans for the size cap (#1489) and called in place, so it runs in
# cmd_sweep_orphans's scope.
_sweep_orphans_parse_args() {
  while (($# > 0)); do
    case "$1" in
      --dry-run) dry_run=1; shift ;;
      --force) force=1; shift ;;
      --) shift; break ;;
      -*) echo "ERROR: unknown flag to sweep-orphans: $1" >&2; { __r__sweep_orphans_parse_args=1; return 0; } ;;
      *) echo "ERROR: sweep-orphans takes no positional arguments; got: $1" >&2; { __r__sweep_orphans_parse_args=1; return 0; } ;;
    esac
  done
  return 0
}

# Inspect one entry of the porcelain worktree list and sweep it when it is an unclaimed, safe orphan
# Split out of cmd_sweep_orphans for the size cap (#1489) and called in place, so it runs in
# cmd_sweep_orphans's scope (one iteration of its loop).
_sweep_one_worktree() {
  [[ "$line" == worktree\ * ]] || return 0
  wt_path="${line#worktree }"
  [[ -n "$wt_path" ]] || return 0
  # Skip the main repo worktree (no ``.git`` file marker, can't be
  # safely removed via ``git worktree remove``).
  # An absent path (the commonest orphan) is compared as registered; any other resolve failure says why.
  if [[ ! -d "$wt_path" ]] || ! _sweep_resolve_real wt_real "$wt_path"; then
    wt_real="$wt_path"
  fi
  [[ "$wt_real" == "$repo_real" ]] && return 0
  # Skip currently claimed slots — yanking those would kill a live
  # session.
  if _path_is_currently_claimed "$wt_path"; then
    return 0
  fi

  inspected=$((inspected + 1))
  local why_skip=""
  _sweep_orphan_skip_reason
  if [[ -n "$why_skip" ]]; then
    echo "skip $wt_path ($why_skip — re-run with --force after inspection)"
    skipped=$((skipped + 1))
    return 0
  fi
  _sweep_orphan_dispose
}

# Dispose of one worktree the sweep may remove: report it on a dry run, hand it to the locked step from an
# unlocked survey (its status ends the sweep), or remove it in-process. Split out of _sweep_one_worktree for
# the size cap and called in place, so it runs in that scope.
_sweep_orphan_dispose() {
  if [[ "$dry_run" -eq 1 ]]; then
    echo "would remove $wt_path"
    removed=$((removed + 1))
    return 0
  fi
  if [[ "$SWEEP_PER_CANDIDATE_MUTEX" -eq 1 ]]; then
    _sweep_orphan_run_candidate
    return
  fi
  if _remove_git_worktree_registration "$wt_path" "sweep-orphans"; then
    removed=$((removed + 1))
    echo "removed orphan worktree: $wt_path"
  else
    failed=$((failed + 1))
  fi
  return 0
}

# Set why_skip when a worktree may not be swept: a probe of _worktree_lock_is_safe_to_reclaim's list said yes, or
# failed
# Split out of cmd_sweep_orphans for the size cap (#1489) and called in place, so it runs in
# cmd_sweep_orphans's scope.
_sweep_orphan_skip_reason() {
  [[ -d "$wt_path" && "$force" -eq 0 ]] || return 0
  # Probe each safety predicate explicitly so a probe ERROR
  # (lsof/git failure → exit 2) is treated as UNSAFE, not as
  # the same as ``no live CWD / clean / no unpublished``. Bash
  # ``elif`` only fires on exit 0; without the explicit ``-eq 1``
  # check, exit 2 silently fell through and let the worktree
  # be removed (hstack#196). The ``if/else`` wrapping is also load-bearing under ``set -e``:
  # bare ``func; status=$?`` exits the script when the function
  # returns non-zero, so callers must use the conditional form.
  # The predicates run in this order and the first one that answers decides: exit 0 means the
  # worktree is in use (skip, naming why), any exit other than 0 or 1 is a probe error (skip).
  local entry probe_status
  for entry in \
    "_has_live_cwd_in_worktree|live CWD inside|live-CWD" \
    "_worktree_lost_its_git_link|files but no .git, so git cannot tell what is unsaved|git-link" \
    "_worktree_has_uncommitted_changes|uncommitted changes|uncommitted-changes" \
    "_worktree_has_flag_hidden_files|a tracked file marked assume-unchanged or skip-worktree|hidden-file" \
    "_worktree_has_unpublished_commits|unpublished commits|unpublished-commits" \
    "_probe_nested_git_entry|a nested git repository|nested-git"; do
    local probe="${entry%%|*}" rest="${entry#*|}"
    if "$probe" "$wt_path"; then
      probe_status=0
    else
      probe_status=$?
    fi
    if [[ "$probe_status" -eq 0 ]]; then
      why_skip="${rest%%|*}"
      return 0
    fi
    if [[ "$probe_status" -ne 1 ]]; then
      why_skip="${rest#*|} probe error (exit=$probe_status)"
      return 0
    fi
  done
  return 0
}
