#!/usr/bin/env bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# worktree-claim helpers: classification + safety-probe predicates.
#
# Sourced by ``worktree-claim.sh``; not intended for standalone execution.
# Functions here probe the on-disk worktree state (live CWD, dirty tracked
# files, unpublished commits, cleanable untracked paths) and classify
# whether a slot is safe to reclaim, force-reset, or release. Globals read:
#   REPO, WORKTREE_ROOT, LOCK_PREFIX, HSTACK_PROC_ROOT, plus _compact_diag
# and _slot_from_lock_dir defined in worktree-claim-locks.sh, and survey_nice
# from cmd_clean's scope (see _survey_probe).

# Run one live-process probe command, at ``nice -n $survey_nice`` when the caller set it. Only a top-level
# ``clean --low-priority`` sets it (hstack#3947), and only for its UNLOCKED survey: there an ``lsof +D`` per
# slot competes with every other process on a loaded host for nothing urgent. The locked re-validation is a
# separate ``clean-locked-slot`` process, which never sets it: it holds the mutex every ``claim`` waits on,
# and a lowered priority there would hold it longer. Lowering a whole sweep's own priority would reach that
# child too, which is why this is a flag and not a ``renice`` of the caller.
_survey_probe() {
  if [[ -n "${survey_nice:-}" ]]; then
    nice -n "$survey_nice" "$@"
  else
    "$@"
  fi
}

_has_live_fd_cwd_in_worktree() {
  local wt_path="${1:-}"
  [[ -n "$wt_path" && -d "$wt_path" ]] || return 1

  # The /proc fallback path is overridable via HSTACK_PROC_ROOT so
  # macOS and other /proc-less environments can point at a synthesized
  # mount (e.g. mkfifo-backed test fixture, NFS-exported mirror from a
  # Linux peer). Default to /proc on Linux. (hstack#285 — port-up of
  # the QTP downstream improvement that v0.10.0 sync had overwritten.)
  local proc_root="${HSTACK_PROC_ROOT:-/proc}"

  # When BOTH lsof and /proc are available, lsof failure should not be
  # fatal — try /proc first, then surface the lsof error only if /proc
  # ALSO fails. macOS has no /proc; Linux runners often have both.
  # Pre-fix, the first lsof failure (e.g. permission denied on a foreign
  # process's cwd) blocked the entire claim path even when /proc would
  # have answered cleanly. Save the lsof transcript so the operator
  # still sees it on the all-failed path.
  local lsof_probe_error=""
  local __r__live_cwd_lsof_probe=''
  _live_cwd_lsof_probe
  [[ -z "$__r__live_cwd_lsof_probe" ]] || return "$__r__live_cwd_lsof_probe"

  local __r__live_cwd_proc_probe=''
  _live_cwd_proc_probe
  [[ -z "$__r__live_cwd_proc_probe" ]] || return "$__r__live_cwd_proc_probe"

  if [[ -n "$lsof_probe_error" ]]; then
    echo "worktree-claim: REFUSAL_REASON=PROBE_FAILURE_LSOF_ONLY refusing to auto-reclaim '$wt_path': lsof live-CWD probe failed and $proc_root is unavailable:" >&2
    printf '%s\n' "$lsof_probe_error" >&2
    return 2
  fi

  echo "worktree-claim: refusing to auto-reclaim '$wt_path': no live-CWD probe is available (lsof missing, $proc_root unavailable)." >&2
  return 2
}

# Ask lsof whether a process uses the worktree; on a probe error keep its transcript in lsof_probe_error for the
# /proc fallback. Split out for the size cap (#1489), called in place: it runs in _has_live_cwd_in_worktree's scope.
_live_cwd_lsof_probe() {
  local lsof_output_diag
  if command -v lsof >/dev/null 2>&1; then
    # An unlocked survey first asks the shared open-file snapshot (hstack#5680, worktree-claim-classify-trees.sh).
    _survey_snapshot_answers && return 0
    local lsof_output lsof_status=0
    # Every descriptor, not only ``cwd``: a process working through absolute
    # paths holds files open inside the slot while its CWD is elsewhere, and
    # a CWD-only probe reads that slot as free (hstack#1682).
    _worktree_capture lsof_output lsof_output_diag _wc_few_files _survey_probe lsof +D "$wt_path" -F p || lsof_status=$?
    # macOS lsof can emit matching CWDs and still exit 1. A structured
    # process record is positive evidence regardless of the exit status.
    if printf '%s\n' "$lsof_output" | grep -E '^p[0-9]+$' >/dev/null; then
      { __r__live_cwd_lsof_probe=0; return 0; }
    fi
    if [[ ( "$lsof_status" -eq 0 || "$lsof_status" -eq 1 ) && -z "$lsof_output" && ( "$lsof_status" -eq 0 || -z "$lsof_output_diag" ) ]]; then
      { __r__live_cwd_lsof_probe=1; return 0; }
    fi
    lsof_probe_error="lsof exit=$lsof_status: ${lsof_output_diag:-$lsof_output}"
  fi
  return 0
}


# Scan /proc (or HSTACK_PROC_ROOT) for a process using the worktree, folding in an earlier lsof failure
# Split out of _has_live_cwd_in_worktree for the size cap (#1489) and called in place, so it runs in
# _has_live_cwd_in_worktree's scope.
_live_cwd_proc_probe() {
  [[ -d "$proc_root" ]] || return 0
  local proc_status
  # The scan lives next to this file (#1489 moved it out of a heredoc); exit 0/3/2 = live/none/incomplete.
  if _survey_probe python3 "$WORKTREE_CLASSIFY_DIR/worktree_claim_live_cwd_probe.py" "$wt_path" "$proc_root"
  then
    { __r__live_cwd_proc_probe=0; return 0; }
  else
    proc_status=$?
  fi
  if [[ "$proc_status" -eq 3 ]]; then
    # /proc found no live cwd. But if lsof ALSO errored on a real
    # probe failure (not the lsof=1 "no match" exit, which we already
    # short-circuit above as a clean answer), the OVERALL probe is
    # incomplete: lsof and /proc enumerate different process surfaces
    # (foreign-uid restrictions, container namespaces, kernel threads),
    # so a /proc miss does NOT prove the absence of a process whose
    # cwd lsof would have caught. Fail closed: surface the lsof error
    # and refuse to declare the worktree safe to reclaim.
    # (hstack#284 — surfaced by QTP #1646 v0.10.2 review HIGH.)
    if [[ -n "$lsof_probe_error" ]]; then
      echo "worktree-claim: REFUSAL_REASON=PROBE_FAILURE_LSOF_AND_PROC refusing to auto-reclaim '$wt_path': lsof live-CWD probe failed and $proc_root fallback found no match — the absence cannot be trusted because lsof and $proc_root enumerate different process surfaces. lsof transcript:" >&2
      printf '%s\n' "$lsof_probe_error" >&2
      { __r__live_cwd_proc_probe=2; return 0; }
    fi
    { __r__live_cwd_proc_probe=1; return 0; }
  fi
  if [[ -n "$lsof_probe_error" ]]; then
    echo "worktree-claim: REFUSAL_REASON=PROBE_FAILURE_BOTH_LIVE_CWD refusing to auto-reclaim '$wt_path': both live-CWD probes failed (NOT a confirmed live process — both probes errored out). lsof output:" >&2
    printf '%s\n' "$lsof_probe_error" >&2
  fi
  { __r__live_cwd_proc_probe=2; return 0; }
}


_worktree_is_inactive() {
  local wt_path="${1:-}" context="${2:-slot mutation}" probe_status
  if _has_live_cwd_in_worktree "$wt_path"; then
    WORKTREE_CLAIM_AUTO_CLEAN_REFUSED=1
    echo "worktree-claim: REFUSAL_REASON=LIVE_CWD refusing $context for '$wt_path': a live process has its CWD, an open file, or its command line / PYTHONPATH / VIRTUAL_ENV in the worktree; leave its path and ownership intact." >&2
    return 1
  else
    probe_status=$?
  fi
  if [[ "$probe_status" -ne 1 ]]; then
    WORKTREE_CLAIM_AUTO_CLEAN_REFUSED=1
    echo "worktree-claim: REFUSAL_REASON=LIVE_CWD_UNKNOWN refusing $context for '$wt_path': process liveness could not be established (probe exit=$probe_status); leave its path and ownership intact." >&2
    return 1
  fi
  return 0
}

_worktree_has_tracked_or_staged_changes() {
  local wt_path="${1:-}"
  [[ -n "$wt_path" && -d "$wt_path" ]] || return 1
  [[ -d "$wt_path/.git" || -f "$wt_path/.git" ]] || return 1

  local diff_status=0
  _worktree_diff_reports_changes "$wt_path" || diff_status=$?
  [[ "$diff_status" -eq 1 ]] || return "$diff_status"
  diff_status=0
  _worktree_diff_reports_changes "$wt_path" --cached || diff_status=$?
  return "$diff_status"
}

# ``git diff [--cached] --quiet`` in WT_PATH: 0 = changes, 1 = none, 2 = git failed (stderr shown). The
# unstaged and staged probes of _worktree_has_tracked_or_staged_changes, stated once (#1489).
_worktree_diff_reports_changes() {
  local wt_path="$1"
  shift
  local git_err git_rc
  git_err="${TMPDIR:-/tmp}/hstack-wt-dirty-$$.err"
  : > "$git_err"
  if git -C "$wt_path" diff "$@" --quiet --ignore-submodules --exit-code 2>"$git_err"; then
    git_rc=0
  else
    git_rc=$?
  fi
  if [[ "$git_rc" -eq 1 ]]; then
    rm -f "$git_err"
    return 0
  elif [[ "$git_rc" -ne 0 ]]; then
    echo "worktree-claim: refusing to auto-reclaim '$wt_path': git diff${1:+ $1} failed:" >&2
    cat "$git_err" >&2 || true
    rm -f "$git_err"
    return 2
  fi
  rm -f "$git_err"
  return 1
}

_worktree_has_uncommitted_changes() {
  local wt_path="${1:-}"
  local tracked_status
  if _worktree_has_tracked_or_staged_changes "$wt_path"; then
    return 0
  else
    tracked_status=$?
  fi
  if [[ "$tracked_status" -ne 1 ]]; then
    return "$tracked_status"
  fi

  local untracked_status
  if _worktree_has_untracked_changes "$wt_path"; then
    return 0
  else
    untracked_status=$?
  fi
  return "$untracked_status"
}

_cleanable_path_is_disposable() {
  local wt_path="${1:-}"
  local rel_path="${2:-}"
  case "$rel_path" in
    .hstack-session-token|.hstack-claim-pid|.claude/scheduled_tasks.lock)
      return 0
      ;;
    # Python bytecode caches: universally .gitignored runtime debris,
    # never user work. ``git status --porcelain --untracked-files=all``
    # emits the FILES inside the dir (e.g. ``__pycache__/foo.pyc`` or
    # ``scripts/codex_own_pr/__pycache__/bar.cpython-312.pyc``), not
    # the directory itself, so we match the file-path shape at every
    # depth. Without this entry, the codex own-pr daemon's auto-claim
    # release path hard-fails on startup because importing the
    # codex_own_pr package creates __pycache__ directories in the
    # claimed worktree that the release refusal then flags as
    # "uncommitted local changes" — even though git classifies them
    # as ignored. hstack canonical fix for the daemon-startup blocker
    # surfaced when ``bash codex-own-pr-daemon.sh start --all`` is
    # invoked from outside an existing dedicated worktree.
    __pycache__|__pycache__/|__pycache__/*|*/__pycache__|*/__pycache__/|*/__pycache__/*)
      return 0
      ;;
    # Python bytecode files anywhere on the tree. ``__pycache__/`` is
    # the dominant location, but a stray ``foo.pyc`` next to a source
    # module (e.g. py2 leftovers, manual artifacts) is the same class
    # of regenerable runtime debris and never user work. Without this
    # entry, a single .pyc outside ``__pycache__/`` blocks auto-safe
    # release of an otherwise clean cache-only-dirty slot. (hstack#595)
    *.pyc|*.pyo)
      return 0
      ;;
    # Tool caches: mypy, ruff, pytest. Same class as ``__pycache__/`` —
    # always .gitignored, always regenerable on next tool run, never
    # user work. Quarantined slots whose only dirt is one of these
    # directories used to block daemon progress for days because
    # ``clean --auto-safe`` refused to release them; the recovery
    # path required a manual ``release <slot> --force`` per slot.
    # See QTP morpheus pool 2026-05-02 → 2026-05-10 quarantine
    # incident in hstack#595.
    .mypy_cache|.mypy_cache/|.mypy_cache/*|*/.mypy_cache|*/.mypy_cache/|*/.mypy_cache/*)
      return 0
      ;;
    .ruff_cache|.ruff_cache/|.ruff_cache/*|*/.ruff_cache|*/.ruff_cache/|*/.ruff_cache/*)
      return 0
      ;;
    .pytest_cache|.pytest_cache/|.pytest_cache/*|*/.pytest_cache|*/.pytest_cache/|*/.pytest_cache/*)
      return 0
      ;;
    .claude|.claude/)
      _claude_dir_is_disposable "$wt_path" && return 0 || return $?
      ;;
  esac
  return 1
}

# .claude/ is disposable when it holds nothing but the scheduled-tasks lock: 0 = disposable, 1 = not,
# 2 = the inspection failed (reported). The ``.claude`` arm of _cleanable_path_is_disposable (#1489).
_claude_dir_is_disposable() {
  local wt_path="$1"
  [[ -d "$wt_path/.claude" ]] || return 1
  local extra_entries find_err find_rc
  find_err="${TMPDIR:-/tmp}/hstack-wt-claude-inspect-$$.err"
  : > "$find_err"
  if extra_entries="$(
    find "$wt_path/.claude" -mindepth 1 \
      ! -path "$wt_path/.claude/scheduled_tasks.lock" \
      -print -quit 2>"$find_err"
  )"; then
    find_rc=0
  else
    find_rc=$?
  fi
  if [[ "$find_rc" -ne 0 ]]; then
    echo "worktree-claim: refusing to auto-reclaim '$wt_path': failed to inspect '.claude/' contents (find exit=$find_rc). find stderr:" >&2
    cat "$find_err" >&2 || true
    rm -f "$find_err"
    return 2
  fi
  rm -f "$find_err"
  if [[ -n "$extra_entries" ]]; then
    return 1
  fi
  return 0
}

_filter_disposable_untracked_paths() {
  local wt_path="${1:-}"
  local rel_path
  local disposable_rc
  while IFS= read -r rel_path; do
    [[ -n "$rel_path" ]] || continue
    if _cleanable_path_is_disposable "$wt_path" "$rel_path"; then
      continue
    fi
    disposable_rc=$?
    if [[ "$disposable_rc" -eq 2 ]]; then
      return 2
    fi
    printf '%s\n' "$rel_path"
  done
}

_remove_git_worktree_registration() {
  # Drop both the on-disk worktree (if present) AND the git
  # bookkeeping that binds the slot's branch to it. Without the
  # ``git worktree remove`` + ``prune`` pair, the registration in
  # ``.git/worktrees/<slot>`` lingers after the lock dir is gone,
  # and the next claim attempt fails with
  # ``fatal: '<branch>' is already used by worktree at '<old-path>'``
  # (hstack#196). Fail loudly instead of swallowing git's stderr:
  # callers must keep the lock in place whenever unregister fails so
  # the operator sees the blocker instead of silently re-wedging the
  # slot.
  local wt_path="${1:-}"
  local context="${2:-worktree cleanup}"
  # Empty wt_path means we don't know which path to unregister.
  # Returning 0 here is dangerous: callers that branch on success
  # (release/prune/reclaim/clean) would then drop the lock dir, and
  # any registered worktree whose disk directory still exists stays
  # in ``.git/worktrees/<slot>`` — the next claim of that branch
  # fails with ``already used by worktree`` while the lock breadcrumb
  # is gone (hstack#196 review round 5 MEDIUM). Fail closed: emit a
  # loud diagnostic and return 1 so the caller keeps the lock and
  # the operator sees that worktree_path metadata was lost. The
  # ``--expire now`` prune is best-effort to clear any registration
  # whose disk path was already missing; it cannot identify still-
  # present worktrees the slot owned.
  if [[ -z "$wt_path" ]]; then
    local prune_only_output
    _wc_restore_staged_peers "$context" || return 1  # the prune drops every missing path (hstack#6255)
    prune_only_output="$(git -C "$REPO" worktree prune --expire now 2>&1)" || {
      echo "ERROR: $context failed to prune git worktree metadata after losing wt_path: $(printf '%s' "$prune_only_output" | _compact_diag)" >&2
      return 1
    }
    echo "ERROR: $context cannot identify the git worktree to unregister (lock's worktree_path file is missing or empty); kept best-effort prune --expire now but the lock should remain in place pending operator review." >&2
    return 1
  fi
  _wc_restore_before_prune "$context" "$wt_path" || return 1  # restore or refuse BEFORE any prune (hstack#6255)
  local wc_event_private="${RELEASE_SURVEY_PRIVATE:-}"; [[ -n "$wc_event_private" ]] || wc_event_private="$(_wc_event_measure "$wt_path")"  # before git deletes it
  if [[ -d "$wt_path" ]]; then
    _wc_remove_checkout "$context" "$wt_path" || return 1  # moved aside, deleted after the mutex (worktree-claim-detach.sh)
  fi
  # ``--expire now`` is load-bearing — without it ``git worktree
  # prune`` only expires entries older than ``gc.worktreePruneExpire``
  # (3 months by default). The exact zombie shape this code is
  # supposed to clear (lock removed, path missing) is freshly
  # prunable, so the next claim still sees ``already used by
  # worktree`` until the age threshold rolls past. Forcing immediate
  # expiry closes the gap (hstack#196 review round 3).
  local prune_output
  prune_output="$(git -C "$REPO" worktree prune --expire now 2>&1)" || {
    echo "ERROR: $context failed to prune git worktree metadata for '$wt_path': $(printf '%s' "$prune_output" | _compact_diag)" >&2
    _wc_undo_detached "$wt_path"
    return 1
  }
  _wc_finish_detached "$context" "$wt_path" || return 1
  _wc_event_removed "$context" "$wt_path" "$wc_event_private"
  return 0
}

# The other classification helpers live in sibling parts (size cap, #1489), sourced here in their original
# order so every assignment and definition happens exactly as before. Every part is checked before any loads:
# a missing one stops the caller instead of leaving it half-defined.
# This file's directory, found without dirname (test harnesses source it under a PATH holding only the
# tools they stub) and made absolute, so the Python probes next to it still resolve after a cd.
WORKTREE_CLASSIFY_DIR="${BASH_SOURCE[0]%/*}"
[[ "$WORKTREE_CLASSIFY_DIR" != "${BASH_SOURCE[0]}" ]] || WORKTREE_CLASSIFY_DIR=.
[[ "$WORKTREE_CLASSIFY_DIR" == /* ]] || WORKTREE_CLASSIFY_DIR="$PWD/$WORKTREE_CLASSIFY_DIR"
_wcc_dir="$WORKTREE_CLASSIFY_DIR"
for _wcc_part in slot-root registration nested release trees published force diag; do
  if [[ ! -f "$_wcc_dir/worktree-claim-classify-$_wcc_part.sh" ]]; then
    printf 'worktree-claim-classify: required part %s is missing; refusing to load partially\n' \
      "$_wcc_dir/worktree-claim-classify-$_wcc_part.sh" >&2
    exit 1
  fi
done
# shellcheck source=worktree-claim-classify-slot-root.sh
source "$_wcc_dir/worktree-claim-classify-slot-root.sh"
# shellcheck source=worktree-claim-classify-registration.sh
source "$_wcc_dir/worktree-claim-classify-registration.sh"
# shellcheck source=worktree-claim-classify-nested.sh
source "$_wcc_dir/worktree-claim-classify-nested.sh"
# shellcheck source=worktree-claim-classify-release.sh
source "$_wcc_dir/worktree-claim-classify-release.sh"
# shellcheck source=worktree-claim-classify-trees.sh
source "$_wcc_dir/worktree-claim-classify-trees.sh"
# shellcheck source=worktree-claim-classify-published.sh
source "$_wcc_dir/worktree-claim-classify-published.sh"
# shellcheck source=worktree-claim-classify-force.sh
source "$_wcc_dir/worktree-claim-classify-force.sh"
# shellcheck source=worktree-claim-classify-diag.sh
source "$_wcc_dir/worktree-claim-classify-diag.sh"
unset _wcc_dir _wcc_part
