# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 5 of 25 (child-records). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# The two cleanup calls that run BEFORE this drive has a child record. Both
# strand the session; only one of them also has a verdict to carry forward, and
# telling them apart is the whole reason cleanup answers 2 rather than 1.
# Sets ``_claude_stranded`` and, on an UNACCOUNTED exit, ``_claude_unaccounted``.
_own_pr_cleanup_before_record() {
  local pid="$1" why="$2" rc=0
  _terminate_child_claude_for_cleanup "" "$pid" || rc=$?
  (( rc == 0 )) && return 0
  if (( rc == 2 )); then
    _claude_unaccounted=1
  else
    log_err "$why"
  fi
  _claude_stranded=1
  return 0
}


_terminate_child_claude_for_cleanup() {
  local pid_file="${1:-}" own_pid="${2:-}" first="" _raw="" _read_rc=0 wait_rc=0 pr=""
  _read_child_claude_record
  if [[ -z "$own_pid" ]]; then
    if [[ -n "$first" ]]; then
      log_err "child-claude: cleanup has no in-scope claude PID; terminating nothing (record ${pid_file} naming PID ${first} is left to the accounting sweep)"
    fi
    return 0
  fi
  # ``kill -0`` is enough HERE and nowhere else: this pid is this shell's own
  # un-reaped child, so the kernel cannot have given the number to anybody
  # else -- the property the whole lifeline design rests on.
  #
  # A wrapper that has ALREADY exited used to return 0 right here, and that is
  # the bug: its exit STATUS was never collected, so an exit 144 -- "claude is
  # gone and I could not account for its process group" -- was invisible on
  # this path, and cleanup went on to release the worktree slot, the lease and
  # the records over descendants that may still be running. Whether the verdict
  # was recorded depended on whether cleanup or ``drive_pr`` looked first
  # (agent-review HIGH on hstack#1633 round 39). It is an un-reaped child
  # either way, so its status is still there to be collected.
  if kill -0 "$own_pid" 2>/dev/null; then
    kill -TERM "$own_pid" 2>/dev/null || true
  fi
  # rc=127 here means "not a child of this shell" -- somebody already reaped it,
  # and 127 is not 144, so this reads exactly as it did before.
  wait "$own_pid" 2>/dev/null || wait_rc=$?
  if kill -0 "$own_pid" 2>/dev/null; then
    log_err "child-claude: claude session wrapper PID ${own_pid} did not exit after SIGTERM; it is NOT SIGKILLed (that would leave claude running with nothing holding it), so this session is STRANDED and its worktree slot is kept"
    return 1
  fi
  local __r__strand_unaccounted_child=''
  _strand_unaccounted_child
  [[ -z "$__r__strand_unaccounted_child" ]] || return "$__r__strand_unaccounted_child"
  return 0
}

# The wrapper could not account for its process group: persist the UNACCOUNTED verdict and report the session
# stranded
# Split out of _terminate_child_claude_for_cleanup for the size cap (#1489) and called in place, so it runs in
# _terminate_child_claude_for_cleanup's scope.
_strand_unaccounted_child() {
  if (( wait_rc == OWN_PR_CHILD_UNACCOUNTED )); then
    pr="$(basename "${pid_file:-unknown}")"
    pr="${pr%%.*}"
    log_err "child-claude: cleanup reaped claude session wrapper PID ${own_pid} at exit ${wait_rc} -- it could not account for claude's process group, so this session is STRANDED: the record, its mark, the lease and the worktree slot are all KEPT"
    # Only against a record that EXISTS. Two of this function's three callers
    # run BEFORE the record is created (no start token, or creation failed), and
    # marking "" there wrote nothing and escalated straight to the daemon-wide
    # stranded record -- pre-empting the per-record mark the caller writes as
    # soon as it HAS a path, which is what a later stop actually reads
    # (found by the full-suite end-to-end guard, hstack#1633).
    if [[ -n "$pid_file" ]]; then
      _own_pr_persist_unaccounted_verdict "$pr" "$own_pid" "$pid_file" "$wait_rc"
    else
      log_err "child-claude: cleanup has no record path for the UNACCOUNTED wrapper PID ${own_pid}, so the verdict is reported to the caller instead of written here; the caller records it once the record exists"
    fi
    # 2, not 1: the caller must be able to tell "the wrapper would not die" from
    # "the wrapper died UNACCOUNTED", because only the second one is a verdict
    # that still has to be written down.
    __r__strand_unaccounted_child=2
    return 0
  fi
  return 0
}


# Read the first PID of the child record, noting when it is not this drive's claude
# Split out of _terminate_child_claude_for_cleanup for the size cap (#1489) and called in place, so it runs in
# _terminate_child_claude_for_cleanup's scope.
_read_child_claude_record() {
  # The record is CROSS-CHECKED, never the thing signalled (round-16 review
  # HIGH): a record naming another pid describes a child this drive did not
  # launch, and the only pid signalled here is the in-scope one.
  if [[ -n "$pid_file" && -f "$pid_file" ]]; then
    _raw="$(cat "$pid_file" 2>&1)" || _read_rc=$?
    if (( _read_rc != 0 )); then
      log_err "child-claude: cleanup could not read ${pid_file} (rc=${_read_rc}): ${_raw}; acting only on the in-scope PID '${own_pid}'"
    else
      first="$(_own_pr_signalable_pid "${_raw%%$'\t'*}")" || first=""
      if [[ -n "$first" && "$first" != "$own_pid" ]]; then
        log_err "child-claude: cleanup record ${pid_file} names PID ${first}, not this drive's claude PID '${own_pid}'; that record is NOT acted on here"
      fi
    fi
  fi
  return 0
}


# Fail-closed guard (hstack#1330): the ``/own-pr`` child MUST run in an
# external worktree, never the shared Dropbox checkout. Returns 0 only
# when ``child_cwd`` is a non-empty path that neither equals the shared
# checkout root nor has it as its git toplevel. An empty ``child_cwd``
# (allocation failed) fails closed by design.
_assert_child_cwd_not_shared() {
  local child_cwd="${1:-}"
  local shared_root
  shared_root="$(_daemon_shared_checkout_root)"
  if [[ -z "$child_cwd" ]]; then
    log_err "drive_pr: REFUSING to spawn /own-pr child — no external worktree was claimed; the shared checkout '${shared_root}' must never host a /own-pr git checkout (grow the worktree pool or set ${_var_daemon_repo_path}) (hstack#1330)"
    return 1
  fi
  local child_canon="$child_cwd"
  if [[ -d "$child_cwd" ]]; then
    child_canon="$( cd "$child_cwd" 2>/dev/null && pwd -P )" || child_canon="$child_cwd"
  fi
  if [[ -n "$shared_root" && "$child_canon" == "$shared_root" ]]; then
    log_err "drive_pr: REFUSING to spawn /own-pr child in the shared checkout '${shared_root}' (resolved child cwd '${child_canon}'); a git checkout there corrupts every agent's Dropbox-synced copy (hstack#1330)"
    return 1
  fi
  local git_top git_rc=0
  git_top="$(git -C "$child_cwd" rev-parse --show-toplevel 2>/dev/null)" || git_rc=$?
  if (( git_rc == 0 )) && [[ -n "$git_top" && -n "$shared_root" ]]; then
    local git_top_canon="$git_top"
    if [[ -d "$git_top" ]]; then
      git_top_canon="$( cd "$git_top" 2>/dev/null && pwd -P )" || git_top_canon="$git_top"
    fi
    if [[ "$git_top_canon" == "$shared_root" ]]; then
      log_err "drive_pr: REFUSING to spawn /own-pr child — git toplevel of '${child_cwd}' is the shared checkout '${shared_root}' (hstack#1330)"
      return 1
    fi
  fi
  return 0
}

# Adopt ``$PIDFILE`` for THIS loop process (hstack#1330). ``cmd_start``
# writes the pid file when it ``nohup``-forks the loop, but the launchd
# ``_service-run`` entry exec's ``bash $0 _loop`` directly and never
# touches it — leaving ``status`` reporting "not running" for a live
# launchd-owned loop and ``stop`` short-circuiting on the missing file.
# Recording ``$$`` here makes BOTH entry paths converge on the same pid
# file, so ``status``/``stop`` work regardless of who launched the loop.
# In the ``cmd_start`` fork path this re-writes the SAME pid (``$!`` ==
# this loop's ``$$``), so it is idempotent. A DIFFERENT live owner is left
# untouched so a genuine concurrent instance is never clobbered.
_adopt_pidfile() {
  mkdir -p "$STATE_DIR"
  if [[ -f "$PIDFILE" ]]; then
    # THREE answers, not two. ``2>/dev/null || echo ""`` turned every read
    # failure into "no owner", and the write below then put this loop's pid
    # over it -- but a pid file that is write-only, or on a filesystem
    # answering EIO, may name another LIVE loop. Both then poll and spend, and
    # ``status``/``stop`` reach only whichever pid wrote last (agent-review
    # HIGH on hstack#1633 round 45). A file that exists and cannot be read
    # says NOTHING about its owner, so this loop refuses rather than assume.
    local existing
    if ! existing="$(cat "$PIDFILE" 2>&1)"; then
      log_err "cmd_loop: PID file ${PIDFILE} exists and could NOT be read (${existing:-no diagnostic}); refusing to adopt it for this loop (PID $$), because an unreadable file may name another live daemon and overwriting it would leave two loops polling with only one of them stoppable"
      return 1
    fi
    existing="${existing%%$'\n'*}"
    # Readable but not a pid: a truncated or corrupt write of a live daemon's
    # number looks exactly like this, so it is refused too rather than
    # overwritten.
    #
    # EMPTY is in that set, and used not to be. `-n "$existing"` exempted it,
    # so a pid file truncated to zero bytes -- which is what a crash mid-write
    # leaves, and the very case this refusal was written for -- fell through
    # every check and was overwritten. A second loop then polled and spent
    # beside the first until the original reached its next ownership check
    # (agent-review HIGH on hstack#1633 round 47).
    #
    # The remedy is stated because refusing here stops the daemon starting:
    # an operator who knows no loop is running deletes the file.
    if [[ "$existing" != "$$" && ! "$existing" =~ ^[0-9]+$ ]]; then
      log_err "cmd_loop: PID file ${PIDFILE} contains '${existing}', which is not a pid; refusing to adopt it for this loop (PID $$) -- a truncated or empty write of a live daemon's pid reads exactly like this. If no daemon is running, delete ${PIDFILE} and start again."
      return 1
    fi
    if [[ -n "$existing" && "$existing" != "$$" ]] && kill -0 "$existing" 2>/dev/null; then
      # rc=1, NOT 0. Returning success let a loop that had lost the pidfile to
      # another LIVE daemon carry on untracked: both loops kept polling, both
      # spent, and a later stop reached only the one named in the file
      # (agent-review HIGH on hstack#1633 round 39). The caller ends this loop
      # instead. A different live owner is still never clobbered.
      log_err "cmd_loop: PID file ${PIDFILE} already owned by live PID ${existing}; not adopting it for this loop (PID $$)"
      return 1
    fi
  fi
  printf '%s\n' "$$" >"$PIDFILE"
}

acquire_pr_writer_lease() {
  local pr="$1" context="$2"
  if [[ ! -f "$LEASE_SCRIPT" ]]; then
    log_err "${context}: PR #$pr skipped because PR writer lease script is missing at $LEASE_SCRIPT"
    return 75
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    log_err "${context}: PR #$pr skipped because python3 is required for PR writer leases"
    return 75
  fi
  local lease_env
  if ! lease_env="$(python3 "$LEASE_SCRIPT" acquire "$pr" \
    --repo-root "$DRIVE_REPO_PATH" \
    --owner "${OWN_PR_DAEMON_AGENT:-claude}" \
    --engine claude \
    --holder-kind claude-own-pr-daemon \
    --owner-pid "$$" \
    --format shell 2>&1)"; then
    log_err "${context}: PR #$pr skipped because another writer owns the PR lease: $(_clip_last_line_for_log "$lease_env" 240)"
    return 75
  fi
  printf '%s\n' "$lease_env"
}

release_pr_writer_lease() {
  local pr="$1" token="$2" context="$3"
  [[ -n "$token" ]] || return 0
  if [[ ! -f "$LEASE_SCRIPT" ]]; then
    log_err "${context}: PR #$pr could not release writer lease because $LEASE_SCRIPT is missing"
    return 1
  fi
  local release_output
  if ! release_output="$(python3 "$LEASE_SCRIPT" release "$pr" \
    --repo-root "$DRIVE_REPO_PATH" \
    --token "$token" 2>&1)"; then
    log_err "${context}: PR #$pr failed to release writer lease: $(_clip_last_line_for_log "$release_output" 240)"
    return 1
  fi
  return 0
}

_ci_retry_count_file() {
  local pr="$1"
  printf '%s/ci-retry-count-%s\n' "$STATE_DIR" "$pr"
}

_ci_retry_branch_cache_file() {
  local pr="$1"
  printf '%s/ci-retry-branch-%s\n' "$STATE_DIR" "$pr"
}

_ci_retry_fallback_comment_file() {
  local pr="$1"
  printf '%s/ci-retry-fallback-comment-%s\n' "$STATE_DIR" "$pr"
}

# Phase 3d. INFRA-class CI failure state.
#
# ``ci-infra-retry-count-<pr>`` — numeric counter of consecutive
# infra-classified CI failures we've auto-re-run via ``gh run rerun
# --failed``. Bumped by ``drive_pr`` on each rerun; cap is
# ``$INFRA_RETRY_CAP``. Cleared on ANY non-infra outcome (PASS, FAIL,
# STALE, INPROGRESS, CI_FAILED [code]) so a real CODE failure on the
# next commit gets a fresh infra budget.
#
# ``ci-cancel-rerun-count-<pr>`` — numeric counter of consecutive
# ``cancelled_no_failure`` CI runs we've re-run via whole-run
# ``gh run rerun <id>``. This uses the dedicated low
# ``$CANCEL_RERUN_CAP`` budget so persistent cancelled-only runs
# escalate as likely workflow timeouts without consuming the generic
# infra retry budget.
#
# ``ci-classification-<pr>`` — JSON cache of the most recent
# classification, written by ``is_actionable`` and consumed by
# ``drive_pr`` on the SAME poll cycle. Lets us avoid re-issuing the
# (cheap but non-zero) ``gh api jobs`` + ``gh run view --log-failed``
# pair when we transition straight from classification to action.
#
# ``ci-infra-cap-comment-<pr>`` — marker that the cap-reached
# escalation comment was posted, so a stuck-at-cap loop doesn't spam
# the PR thread on every poll.
_ci_infra_retry_count_file() {
  local pr="$1"
  printf '%s/ci-infra-retry-count-%s\n' "$STATE_DIR" "$pr"
}

_ci_cancel_rerun_count_file() {
  local pr="$1"
  printf '%s/ci-cancel-rerun-count-%s\n' "$STATE_DIR" "$pr"
}

_ci_classification_cache_file() {
  local pr="$1"
  printf '%s/ci-classification-%s\n' "$STATE_DIR" "$pr"
}

_ci_infra_cap_comment_marker() {
  local pr="$1"
  printf '%s/ci-infra-cap-comment-%s\n' "$STATE_DIR" "$pr"
}

# Read the per-PR INFRA retry counter (default 0). Failure modes
# mirror ``read_ci_retry_count`` — the caller treats a read failure
# as a hard refusal to act on the PR until the state dir is repaired.
read_ci_infra_retry_count() {
  local pr="$1" context="$2"
  local count_file prior
  count_file="$(_ci_infra_retry_count_file "$pr")"
  if [[ ! -e "$count_file" ]]; then
    printf '0\n'
    return 0
  fi
  if [[ -d "$count_file" || ! -r "$count_file" ]]; then
    log_err "${context}: PR #$pr could not read infra retry counter $count_file — treating the PR as USERBLOCKED until the state dir is repaired."
    return 1
  fi
  if ! prior=$(<"$count_file"); then
    log_err "${context}: PR #$pr could not read infra retry counter $count_file — treating the PR as USERBLOCKED until the state dir is repaired."
    return 1
  fi
  if [[ ! "$prior" =~ ^[0-9]+$ ]]; then
    log_err "${context}: PR #$pr infra retry counter $count_file contains non-numeric value '${prior}' — treating the PR as USERBLOCKED until the state dir is repaired."
    return 1
  fi
  # BASE TEN at the producer, so no consumer can read this counter as octal.
  printf '%s\n' "$(( 10#$prior ))"
}

# Read the per-PR cancelled-only rerun counter (default 0). Failure
# modes mirror ``read_ci_infra_retry_count``.
read_ci_cancel_rerun_count() {
  local pr="$1" context="$2"
  local count_file prior
  count_file="$(_ci_cancel_rerun_count_file "$pr")"
  if [[ ! -e "$count_file" ]]; then
    printf '0\n'
    return 0
  fi
  if [[ -d "$count_file" || ! -r "$count_file" ]]; then
    log_err "${context}: PR #$pr could not read cancel rerun counter $count_file — treating the PR as USERBLOCKED until the state dir is repaired."
    return 1
  fi
  if ! prior=$(<"$count_file"); then
    log_err "${context}: PR #$pr could not read cancel rerun counter $count_file — treating the PR as USERBLOCKED until the state dir is repaired."
    return 1
  fi
  if [[ ! "$prior" =~ ^[0-9]+$ ]]; then
    log_err "${context}: PR #$pr cancel rerun counter $count_file contains non-numeric value '${prior}' — treating the PR as USERBLOCKED until the state dir is repaired."
    return 1
  fi
  # BASE TEN at the producer, so no consumer can read this counter as octal.
  printf '%s\n' "$(( 10#$prior ))"
}

# Clear all INFRA-class state files for a PR. Mirrors
# ``clear_ci_retry_state``'s contract: rc=0 on full success, rc=1 if
# any single file could not be removed (with each failure logged).
clear_ci_infra_retry_state() {
  local pr="$1" context="$2"
  local count_file cancel_count_file cache_file marker_file failed=0
  count_file="$(_ci_infra_retry_count_file "$pr")"
  cancel_count_file="$(_ci_cancel_rerun_count_file "$pr")"
  cache_file="$(_ci_classification_cache_file "$pr")"
  marker_file="$(_ci_infra_cap_comment_marker "$pr")"
  if [[ -e "$count_file" ]] && ! rm -f "$count_file"; then
    log_err "${context}: PR #$pr could not clear infra retry counter $count_file"
    failed=1
  fi
  if [[ -e "$cancel_count_file" ]] && ! rm -f "$cancel_count_file"; then
    log_err "${context}: PR #$pr could not clear cancel rerun counter $cancel_count_file"
    failed=1
  fi
  if [[ -e "$cache_file" ]] && ! rm -f "$cache_file"; then
    log_err "${context}: PR #$pr could not clear classification cache $cache_file"
    failed=1
  fi
  if [[ -e "$marker_file" ]] && ! rm -f "$marker_file"; then
    log_err "${context}: PR #$pr could not clear infra cap-comment marker $marker_file"
    failed=1
  fi
  return "$failed"
}
