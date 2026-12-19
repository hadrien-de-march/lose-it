# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 18 of 25 (lifeline-and-wrapper). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# When the daemon was started with ``--ultramerge`` (state-dir marker
# present), apply the ``ultramerge`` label to the named PR before
# driving it. Idempotent — gh ignores a re-add of an existing label.
# This is the auto-labeler-convenience semantic: the daemon flag is
# now a "label every PR I drive" helper, with the per-PR label
# remaining the single source of truth for the actual prompt token
# injection downstream.
_maybe_auto_label_ultramerge() {
  local pr="$1"
  [[ -f "$STATE_DIR/ultramerge" ]] || return 0
  if _pr_has_ultramerge_label "$pr"; then
    return 0
  fi
  local add_output=""
  if add_output="$(gh pr edit "$pr" --repo "$REPO" --add-label ultramerge 2>&1)"; then
    return 0
  fi
  if _pr_has_ultramerge_label "$pr"; then
    return 0
  fi
  log_err "_maybe_auto_label_ultramerge: PR #$pr repo=$REPO could not add ultramerge label: $(_clip_last_line_for_log "$add_output" 200)"
  return 1
}

# Phase 3d. CI_FAILED_INFRA handler — short-circuit drive_pr.
#
# Called once the bash daemon has already acquired the writer lease
# (so concurrent codex/claude daemons can't race us into a half-rerun
# state on the same PR). Reads the cached classification JSON, bumps
# the matching retry counter, and either:
#   * invokes ``gh run rerun --failed`` on the failed run-id for
#     ordinary infra signals,
#   * invokes whole-run ``gh run rerun`` for ``cancelled_no_failure``,
#     which has no failed jobs for ``--failed`` to target, or
#   * (if at the selected cap) posts a USER DECISION REQUIRED
#     escalation comment.
#
# Either way, emits a ``ci_classification`` registry event with the
# matched signal / evidence excerpt so the dashboard can surface
# patterns ("PR #N auto-re-run 3× for runner-disk-full"). Releases the
# lease before returning; never spawns an LLM child.
#
# Returns 0 on success or on a non-fatal gh-rerun failure (we re-try
# on the next poll). Returns 1 only when the daemon's own state is so
# broken we can't safely proceed — caller releases the lease.
# Release the PR writer lease with REASON when this drive acquired it (``lease_acquired`` of the caller, which
# runs it in place); a failed release is tolerated, as at each of the 16 places this used to be written out (#1489).
_release_writer_lease_if_held() {
  if [[ "$lease_acquired" -eq 1 ]]; then
    release_pr_writer_lease "$pr" "$HSTACK_PR_WRITER_LEASE_TOKEN" "$1" || true
  fi
}

# Record the infra classification of run_id with ACTION in the registry (best effort), for
# _drive_pr_ci_failed_infra, which reports it on both of its paths (#1489).
_record_infra_classification() {
  if [[ -n "${REGISTRY_DAEMON_ID:-}" ]]; then
    _registry_safe_call ci-classification \
      --daemon-id="$REGISTRY_DAEMON_ID" \
      --pr="$pr" \
      --run-id="$run_id" \
      --category=infra \
      --action="$1" \
      --matched-signal="${matched_signal:-unknown}" \
      --evidence-excerpt="$evidence_excerpt" >/dev/null || true
  fi
}

_drive_pr_ci_failed_infra() {
  local pr="$1" lease_acquired="$2"
  local cache_file cache_json run_id matched_signal evidence_excerpt head_sha
  cache_file="$(_ci_classification_cache_file "$pr")"
  local __r__infra_read_classification_cache='' __r__infra_retry_budget='' __r__infra_require_valid_cap='' __r__infra_escalate_at_cap='' __r__infra_count_this_rerun=''
  _infra_read_classification_cache
  [[ -z "$__r__infra_read_classification_cache" ]] || return "$__r__infra_read_classification_cache"

  local is_cancel=0
  [[ "$matched_signal" == "cancelled_no_failure" ]] && is_cancel=1

  local retry_prior retry_after retry_cap count_file budget_label
  _infra_retry_budget
  [[ -z "$__r__infra_retry_budget" ]] || return "$__r__infra_retry_budget"

  _infra_require_valid_cap
  [[ -z "$__r__infra_require_valid_cap" ]] || return "$__r__infra_require_valid_cap"

  retry_cap=$(( 10#$retry_cap ))
  _infra_escalate_at_cap
  [[ -z "$__r__infra_escalate_at_cap" ]] || return "$__r__infra_escalate_at_cap"

  retry_after=$((retry_prior + 1))
  _infra_count_this_rerun
  [[ -z "$__r__infra_count_this_rerun" ]] || return "$__r__infra_count_this_rerun"

  _infra_rerun_run

  _record_infra_classification rerun_infra

  _release_writer_lease_if_held "ci_infra rerun done"
  return 0
}

# Count this rerun before running it, refusing when the counter cannot be written
# Split out of _drive_pr_ci_failed_infra for the size cap (#1489) and called in place, so it runs in
# _drive_pr_ci_failed_infra's scope.
_infra_count_this_rerun() {
  if ! printf '%s\n' "$retry_after" > "$count_file"; then
    log_err "_drive_pr_ci_failed_infra: PR #$pr could not write $count_file — refusing to rerun without an enforceable cap."
    _release_writer_lease_if_held "ci_infra count write fail"
    __r__infra_count_this_rerun=1
    return 0
  fi
  return 0
}


# Refuse to rerun without an enforceable numeric cap
# Split out of _drive_pr_ci_failed_infra for the size cap (#1489) and called in place, so it runs in
# _drive_pr_ci_failed_infra's scope.
_infra_require_valid_cap() {
  if [[ ! "$retry_cap" =~ ^[0-9]+$ || "$retry_cap" == "0" ]]; then
    log_err "_drive_pr_ci_failed_infra: PR #$pr retry cap for signal=${matched_signal:-unknown} is invalid (${retry_cap}); refusing to rerun without an enforceable cap."
    _release_writer_lease_if_held "ci_infra invalid cap"
    __r__infra_require_valid_cap=1
    return 0
  fi
  return 0
}


# Rerun the run (the whole run after a cancel, else its failed jobs) unless reruns are disabled
# Split out of _drive_pr_ci_failed_infra for the size cap (#1489) and called in place, so it runs in
# _drive_pr_ci_failed_infra's scope.
_infra_rerun_run() {
  if [[ "${HSTACK_DAEMON_INFRA_RERUN_DISABLED:-0}" == "1" ]]; then
    log "PR #$pr CI_FAILED_INFRA: HSTACK_DAEMON_INFRA_RERUN_DISABLED=1 — classified as infra (signal=${matched_signal:-unknown}, run=$run_id) but NOT invoking gh run rerun. ${budget_label}=${retry_after}/${retry_cap}"
  else
    local rerun_out
    local -a rerun_cmd
    rerun_cmd=("$GH" run rerun "$run_id")
    if [[ "$is_cancel" -eq 0 ]]; then
      rerun_cmd+=(--failed)
    fi
    rerun_cmd+=(--repo "$REPO")
    if rerun_out=$("${rerun_cmd[@]}" 2>&1); then
      if [[ "$is_cancel" -eq 1 ]]; then
        log "PR #$pr CI_FAILED_INFRA: re-ran whole cancelled run $run_id (signal=${matched_signal:-unknown}); ${budget_label}=${retry_after}/${retry_cap}. evidence: $(_clip_for_log "$evidence_excerpt" 200)"
      else
        log "PR #$pr CI_FAILED_INFRA: re-ran failed jobs of run $run_id (signal=${matched_signal:-unknown}); ${budget_label}=${retry_after}/${retry_cap}. evidence: $(_clip_for_log "$evidence_excerpt" 200)"
      fi
    else
      log_err "PR #$pr CI_FAILED_INFRA: gh run rerun failed for run $run_id (signal=${matched_signal:-unknown}); will retry next cycle. detail: $(_clip_last_line_for_log "$rerun_out" 200)"
    fi
  fi
  return 0
}


# At the cap: post USER DECISION REQUIRED once, record it and release the lease
# Split out of _drive_pr_ci_failed_infra for the size cap (#1489) and called in place, so it runs in
# _drive_pr_ci_failed_infra's scope.
_infra_escalate_at_cap() {
  # Cap-reached BEFORE bumping. ``$retry_cap`` is the number of
  # consecutive auto-reruns allowed for this signal; once we've used
  # them all, the next CI_FAILED_INFRA classification on this PR is
  # the escalation point, not another rerun.
  if (( retry_prior >= retry_cap )); then
    if post_ci_infra_cap_escalation_comment "$pr" "$run_id" "$matched_signal" "$retry_prior" "_drive_pr_ci_failed_infra" "$head_sha" "$retry_cap"; then
      log "PR #$pr CI_FAILED_INFRA cap reached (${retry_prior}/${retry_cap}) — posted USER DECISION REQUIRED for run $run_id signal=${matched_signal}"
    else
      log_err "PR #$pr CI_FAILED_INFRA at cap (${retry_prior}/${retry_cap}) but escalation comment post failed; will retry next poll."
    fi
    _record_infra_classification escalate_infra_cap
    _release_writer_lease_if_held "ci_infra escalate"
    __r__infra_escalate_at_cap=0
    return 0
  fi
  return 0
}


# The retry budget of this signal: the cancel-rerun cap and counter, or the infra ones
# Split out of _drive_pr_ci_failed_infra for the size cap (#1489) and called in place, so it runs in
# _drive_pr_ci_failed_infra's scope.
_infra_retry_budget() {
  if [[ "$is_cancel" -eq 1 ]]; then
    retry_cap="$CANCEL_RERUN_CAP"
    count_file="$(_ci_cancel_rerun_count_file "$pr")"
    budget_label="cancel-count"
    if ! retry_prior=$(read_ci_cancel_rerun_count "$pr" "_drive_pr_ci_failed_infra"); then
      _release_writer_lease_if_held "ci_infra counter unreadable"
      __r__infra_retry_budget=1
      return 0
    fi
  else
    retry_cap="$INFRA_RETRY_CAP"
    count_file="$(_ci_infra_retry_count_file "$pr")"
    budget_label="infra-count"
    if ! retry_prior=$(read_ci_infra_retry_count "$pr" "_drive_pr_ci_failed_infra"); then
      _release_writer_lease_if_held "ci_infra counter unreadable"
      __r__infra_retry_budget=1
      return 0
    fi
  fi
  return 0
}


# Read the cached infra classification (run id, head, signal, evidence), refusing to act without a run id
# Split out of _drive_pr_ci_failed_infra for the size cap (#1489) and called in place, so it runs in
# _drive_pr_ci_failed_infra's scope.
_infra_read_classification_cache() {
  if [[ ! -r "$cache_file" ]]; then
    log_err "_drive_pr_ci_failed_infra: PR #$pr classification cache $cache_file missing or unreadable; refusing to act. Will reclassify on next poll."
    _release_writer_lease_if_held "ci_infra cache missing"
    __r__infra_read_classification_cache=1
    return 0
  fi
  if ! cache_json=$(<"$cache_file"); then
    log_err "_drive_pr_ci_failed_infra: PR #$pr could not read $cache_file."
    _release_writer_lease_if_held "ci_infra cache read fail"
    __r__infra_read_classification_cache=1
    return 0
  fi
  run_id=$(printf '%s' "$cache_json" | jq -r '.run_id // 0' 2>/dev/null || echo "0")
  head_sha=$(printf '%s' "$cache_json" | jq -r '.head_sha // ""' 2>/dev/null || echo "")
  matched_signal=$(printf '%s' "$cache_json" | jq -r '.matched_signal // ""' 2>/dev/null || echo "")
  evidence_excerpt=$(printf '%s' "$cache_json" | jq -r '.evidence_excerpt // ""' 2>/dev/null || echo "")
  if [[ -z "$run_id" || "$run_id" == "0" ]]; then
    log_err "_drive_pr_ci_failed_infra: PR #$pr cache $cache_file missing run_id; refusing to rerun an unknown run."
    _release_writer_lease_if_held "ci_infra no run_id"
    __r__infra_read_classification_cache=1
    return 0
  fi
  return 0
}


# ── The lifeline: how this daemon ends a claude session without naming a pid ──
#
# A pid is a NAME, and the kernel reuses names. Between "this pid is still my
# child" and "kill <pid>" the child can exit and the number can be handed to an
# unrelated process, which then receives the signal meant for the child. Rounds
# 8 to 27 of hstack#1633 narrowed that window over and over -- a start-instant
# identity, then a launch-argv identity, then a per-member start-instant
# ownership window -- and each one left a window, for reasons that were finally
# MEASURED rather than argued:
#
#   * ``ps -o lstart=`` is one-second precise and ``etime`` no better; BSD ps
#     has no ``etimes``. A pid recycled inside that second presents the same
#     instant, and a second own-pr invocation carries the same launch argv.
#   * a member's start instant proves when the process EXISTED, never when it
#     JOINED the group: reproduced on this host, a process started at 23:32:46
#     joined group 11279 whose leader started at 23:32:49, so ``pgrep -g``
#     listed a live member three seconds OLDER than its own group leader.
#   * and no finer observation is reachable here: macOS has no ``/proc`` and no
#     pidfd, the session id is shared (and the join attack needs the same
#     session anyway), the ppid chain is destroyed by reparenting -- which is
#     the orphan case's definition -- and an environment nonce is not readable,
#     because ``ps -Eww`` prints zero environment variables for a same-uid
#     process (macOS redacts that region for non-root).
#
# So this daemon does not signal process groups by name at all. The poll loop
# holds the WRITE end of an unnamed FIFO on descriptor 9; every claude session
# is launched under the RESIDENT wrapper below, which inherits the READ end on
# descriptor 8 and watches it while claude runs. Closing descriptor 9 -- on
# purpose in the kill-switch path, or by the kernel the instant the loop dies by
# ANY means, SIGKILL included -- delivers EOF to exactly the processes holding a
# read end, and each wrapper then ends the process group of its OWN, still
# un-reaped child. A pid that is your un-reaped child cannot be recycled, so
# there is no snapshot and no window: the set of sessions ended is the set that
# inherited the lifeline, by construction.
#
# What the lifeline cannot reach is REPORTED, never raced by name: see
# ``_own_pr_account_for_recorded_child``.
#
# The wrapper's EXIT STATUS carries one extra fact: ``$OWN_PR_CHILD_UNACCOUNTED``
# (144) means "claude exited and I could not account for its process group" --
# either something is still in it that I may not signal, or the process table
# could not be read at all. ``drive_pr`` turns that into a STRANDED session, so
# the record, the marker and the worktree slot are all kept. Every other status
# is claude's own (or the signal that ended it).
#
# Fixed descriptor numbers, because bash 3.2 has no ``{fd}`` allocation; 7, 8
# and 9 are used nowhere else in this script.
#
# THE WRITE END IS NOT HELD BY THE LOOP. A descriptor open in the loop is
# inherited by everything the loop runs -- a poll ``sleep``, a hung ``gh``, any
# helper -- and each of those then holds the FIFO open. A SIGKILLed loop would
# therefore NOT deliver EOF until that unrelated process happened to exit, which
# defeats the whole mechanism (agent-review HIGH on hstack#1633 round 33).
# Closing it per spawn is an enumeration nobody can keep correct, so it is done
# by CONSTRUCTION instead: one dedicated HOLDER process owns the write end, the
# loop closes its own copy immediately, and from then on no descendant of the
# loop can inherit what the loop does not have. The holder watches its own
# PARENT -- ``getppid()`` changing is the loop dying, an observation that needs
# no pid identity and no snapshot -- and closes the write end when it does. The
# deliberate cut is a SIGTERM to the holder, which is the loop's own un-reaped
# child, the one pid this daemon may always signal.
# The program lives next to this script, byte for byte as the heredoc that used to carry it (#1489), in two
# halves kept under the 400-line file cap (#2809): its subs, then its main body. Read both, in that order, as
# ONE program; ``$(...)`` drops only the final newline, which Perl does not see.
OWN_PR_CHILD_WRAPPER="$(cat "${_claude_own_pr_daemon_dir}/claude-own-pr-daemon-child-wrapper-subs.pl" \
  "${_claude_own_pr_daemon_dir}/claude-own-pr-daemon-child-wrapper-main.pl")" || {
  printf 'claude-own-pr-daemon: could not read the child-wrapper program %s + %s\n' \
    "${_claude_own_pr_daemon_dir}/claude-own-pr-daemon-child-wrapper-subs.pl" \
    "${_claude_own_pr_daemon_dir}/claude-own-pr-daemon-child-wrapper-main.pl" >&2
  exit 1
}
if [[ -z "${OWN_PR_CHILD_WRAPPER}" ]]; then
  # A claude launched without the wrapper holds no lifeline, so nothing could
  # end it but a signal by name -- which is the whole class this removes.
  printf 'claude-own-pr-daemon: the resident child-wrapper program is empty; a claude session could not be ended by the lifeline\n' >&2
  exit 1
fi

# The loop's end of the lifeline. Opened read-write FIRST so that neither
# dedicated open can block (a FIFO open waits for the other side), then the read
# and write ends on their fixed numbers, then the read-write descriptor is
# closed and the path unlinked at once: the lifeline lives in descriptors only,
# with nothing on disk for a crash to leave behind.
#
# rc=1 with the cause named. The caller decides what an un-openable lifeline
# means; for the poll loop it is fatal, because every claude it then launched
# would be unreachable by anything but a signal by name.
_own_pr_open_lifeline() {
  local dir=""
  dir="$(mktemp -d 2>&1)" || { log_err "child-claude: mktemp -d failed while creating the child lifeline: ${dir}"; return 1; }
  local mkfifo_err="" __r__lifeline_make_fifo='' __r__lifeline_open_descriptors=''
  _lifeline_make_fifo
  [[ -z "$__r__lifeline_make_fifo" ]] || return "$__r__lifeline_make_fifo"
  _lifeline_open_descriptors
  [[ -z "$__r__lifeline_open_descriptors" ]] || return "$__r__lifeline_open_descriptors"
  # Hand the write end to the holder, then DROP it here: from this line on, no
  # child of this shell can inherit it, because this shell does not have it.
  if ! _own_pr_start_lifeline_holder; then
    exec 9>&-
    return 1
  fi
  exec 9>&-
  return 0
}

# Open the lifeline's read and write ends on descriptors 8 and 9, then unlink its path
# Split out of _own_pr_open_lifeline for the size cap (#1489) and called in place, so it runs in
# _own_pr_open_lifeline's scope.
_lifeline_open_descriptors() {
  exec 7<>"${dir}/lifeline" || { log_err "child-claude: could not open ${dir}/lifeline read-write"; { __r__lifeline_open_descriptors=1; return 0; }; }
  exec 8<"${dir}/lifeline" || { log_err "child-claude: could not open the read end of ${dir}/lifeline on descriptor 8"; { __r__lifeline_open_descriptors=1; return 0; }; }
  exec 9>"${dir}/lifeline" || { log_err "child-claude: could not open the write end of ${dir}/lifeline on descriptor 9"; { __r__lifeline_open_descriptors=1; return 0; }; }
  exec 7>&-
  if ! rm -f "${dir}/lifeline" || ! rmdir "${dir}"; then
    log_err "child-claude: could not unlink the child lifeline ${dir}/lifeline; both descriptors are open and the lifeline works, only the path is left behind"
  fi
  return 0
}


# Create the lifeline FIFO and check it is one
# Split out of _own_pr_open_lifeline for the size cap (#1489) and called in place, so it runs in
# _own_pr_open_lifeline's scope.
_lifeline_make_fifo() {
  if ! mkfifo_err="$(mkfifo "${dir}/lifeline" 2>&1)"; then
    log_err "child-claude: mkfifo failed at ${dir}/lifeline (${mkfifo_err:-no diagnostic}); claude sessions would run without a lifeline"
    __r__lifeline_make_fifo=1
    return 0
  fi
  if [[ ! -p "${dir}/lifeline" ]]; then
    # mkfifo said nothing and left something that is not a FIFO. A regular file
    # there reads EOF at once and would end every session on the spot, so the
    # kind that IS there is the diagnostic worth carrying.
    log_err "child-claude: ${dir}/lifeline is not a FIFO after mkfifo succeeded (it is $(_own_pr_describe_path_kind "${dir}/lifeline")); claude sessions would run without a lifeline"
    __r__lifeline_make_fifo=1
    return 0
  fi
  return 0
}


# The process that owns the write end. It holds descriptor 9, closes the read
# end it does not need, and exits when its PARENT changes -- which is the loop
# dying, by any means, SIGKILL included. Perl rather than a shell loop because
# ``getppid`` is not available to bash 3.2 without another fork per poll.
#
# rc=1 with the cause named: the caller treats a lifeline without a holder as
# fatal, because a write end nobody can close is a cut that never comes.
OWN_PR_LIFELINE_HOLDER_PID=""
