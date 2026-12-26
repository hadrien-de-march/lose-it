# shellcheck shell=bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# worktree-claim-preserve.sh, part 1 of 2: preserve, then release a stale slot (hstack#3341). Sourced by
# worktree-claim.sh.
#
# ``prune`` and ``clean --auto-safe`` kept every stale slot that carries work or a process, so abandoned slots
# filled a pool and nothing ever freed them: on 2026-10-23 every remaining slot of the QTP pool had a heartbeat
# 28-96 h old, a DEAD owner, no process inside, 0 commits ahead of its upstream and a few untracked files.
# OPERATOR DECISION 2026-10-23: such a slot's work is saved LOCALLY (a git bundle and a tarball in the incident
# sidecar on this host, NEVER pushed), the copy is verified, and only then is the slot released.
#
# A slot qualifies only when ALL of these hold; a probe that cannot answer KEEPS the slot and says so:
#   * its heartbeat is at least PRESERVE_AFTER_HOURS old and its recorded owner (session pid, claim pid) is dead;
#   * no process has its cwd or an open file inside, except stale read-only followers (``tail -f/-F``,
#     ``less``, ``more``, older than the threshold), which are sent SIGTERM and logged before the release;
#   * its blockers are only uncommitted/untracked changes and/or unpublished commits, every probe answering;
#   * the copy fits PRESERVE_MAX_MIB.
# The copy lives in ``<WORKTREE_ROOT>/.incidents/preserved/<slot>-<UTC stamp>/``: commits.bundle (HEAD's commits
# on no remote), worktree.tar.gz (modified, untracked and non-disposable ignored files), tracked.patch,
# staged.patch (the index) and PRESERVED.txt with the restore commands. ``prune`` calls _prune_preserve_release;
# ``clean --auto-safe`` calls _clean_preserve_then_release (and _clean_stale_followers_exempt for a slot only
# followers hold).

# PROVENANCE: operator decision 2026-10-23 (hstack#3341). 24 h is the clean active window; 512 MiB bounds the
# sidecar.
PRESERVE_AFTER_HOURS="${HSTACK_WORKTREE_PRESERVE_AFTER_HOURS:-24}"
PRESERVE_MAX_MIB="${HSTACK_WORKTREE_PRESERVE_MAX_MIB:-512}"
# After SIGTERM a follower gets 25 ticks of 0.2 s to exit; a survivor keeps the slot.
PRESERVE_FOLLOWER_WAIT_TICKS=25
PRESERVE_TAIL_FOLLOW_RE='(^|[[:space:]])(-[A-Za-z0-9]*[fF][A-Za-z0-9]*|--follow(=[a-z]+)?)([[:space:]]|$)'
PRESERVE_FOLLOWERS="" PRESERVE_DIR="" PRESERVE_DIRTY=0 PRESERVE_UNPUB=0 PRESERVE_FILE_COUNT=0
PRESERVE_BYTES=0 PRESERVE_COMMITS=0 PRESERVE_HEARTBEAT_AGE_SECONDS=0

_preserve_config_ok() {
  if [[ ! "$PRESERVE_AFTER_HOURS" =~ ^[0-9]+$ ]]; then
    echo "ERROR: worktree-claim preserve: HSTACK_WORKTREE_PRESERVE_AFTER_HOURS must be a whole number of hours, got '$PRESERVE_AFTER_HOURS'." >&2
    return 1
  fi
  if [[ ! "$PRESERVE_MAX_MIB" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: worktree-claim preserve: HSTACK_WORKTREE_PRESERVE_MAX_MIB must be a positive whole number of MiB, got '$PRESERVE_MAX_MIB'." >&2
    return 1
  fi
}

# 1 (quiet) when the owner liveness helper proved the owner ALIVE, 2 (loud) when it could not decide.
_preserve_owner_verdict() {
  case "$2" in
    *alive*) return 1 ;;
    *)
      echo "WARNING: worktree-claim preserve: slot '$1' KEPT: its owner could not be proven dead ($2)." >&2
      return 2
      ;;
  esac
}

# 0 = the recorded owner is provably dead (or none is recorded), 1 = alive, 2 = unprovable (reported).
_preserve_owner_gate() {
  local slot_dir="$1" sname="$2" wt_path="$3" reason rc=0
  reason="$(_slot_session_pid_keep_reason "$slot_dir")" || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    _preserve_owner_verdict "$sname" "$reason" || rc=$?
    return "$rc"
  fi
  rc=0
  reason="$(_slot_claim_pid_keep_reason "$wt_path")" || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    _preserve_owner_verdict "$sname" "$reason" || rc=$?
    return "$rc"
  fi
  return 0
}

# The cheap eligibility gate. 0 eligible; 1 not eligible (quiet); 2 kept because something could not be read
# (reported); 3 the knobs are invalid (reported). Sets PRESERVE_HEARTBEAT_AGE_SECONDS.
_preserve_slot_gate() {
  local slot_dir="$1" sname="$2" wt_path="$3" hb rc=0
  _preserve_config_ok || return 3
  _is_stale "$sname" || return 1
  if [[ -d "$wt_path" && ! -f "$wt_path/.git" ]]; then
    echo "WARNING: worktree-claim preserve: slot '$sname' KEPT: '$wt_path' is not a linked git worktree (no .git file), so it is never removed here." >&2
    return 2
  fi
  if ! hb="$(_path_mtime_epoch "$slot_dir/heartbeat")"; then
    echo "WARNING: worktree-claim preserve: slot '$sname' KEPT: heartbeat '$slot_dir/heartbeat' is unreadable, so the slot's age is unknown." >&2
    return 2
  fi
  PRESERVE_HEARTBEAT_AGE_SECONDS=$(( $(date +%s) - hb ))
  [[ "$PRESERVE_HEARTBEAT_AGE_SECONDS" -ge $(( 10#$PRESERVE_AFTER_HOURS * 3600 )) ]] || return 1
  _preserve_owner_gate "$slot_dir" "$sname" "$wt_path" || rc=$?
  return "$rc"
}

# ``ps -o etime`` ([[dd-]hh:]mm:ss) as seconds; 1 on a form it does not know.
_preserve_etime_seconds() {
  local raw days=0 a b c
  read -r raw <<< "$1"
  [[ "$raw" =~ ^([0-9]+-)?([0-9]+:)?[0-9]+:[0-9]+$ ]] || return 1
  if [[ "$raw" == *-* ]]; then
    days="${raw%%-*}"
    raw="${raw#*-}"
  fi
  IFS=: read -r a b c <<< "$raw"
  if [[ -z "$c" ]]; then
    c="$b"
    b="$a"
    a=0
  fi
  echo $(( 10#$days * 86400 + 10#$a * 3600 + 10#$b * 60 + 10#$c ))
}

# Is process PID a read-only follower that started more than PRESERVE_AFTER_HOURS ago? 0 yes (recorded in
# PRESERVE_FOLLOWERS), 1 no (reported), 3 it is already gone.
_preserve_follower_check() {
  local sname="$1" pid="$2" comm args et secs=0
  comm="$(ps -o comm= -p "$pid")" || comm=""
  read -r comm <<< "$comm"
  [[ -n "$comm" ]] || return 3
  comm="${comm##*/}"
  args="$(ps -ww -o args= -p "$pid")" || args=""
  et="$(ps -o etime= -p "$pid")" || et=""
  secs="$(_preserve_etime_seconds "$et")" || secs=0
  case "$comm" in
    less|more) ;;
    tail) [[ "$args" =~ $PRESERVE_TAIL_FOLLOW_RE ]] || secs=0 ;;
    *) secs=0 ;;
  esac
  if [[ "$secs" -le $(( 10#$PRESERVE_AFTER_HOURS * 3600 )) ]]; then
    echo "worktree-claim preserve: slot '$sname' KEPT: pid $pid ($args) holds it and is not a read-only follower older than ${PRESERVE_AFTER_HOURS}h." >&2
    return 1
  fi
  PRESERVE_FOLLOWERS+="$pid $comm"$'\n'
}

# The process ids using WT_PATH, one per line, from the same ``lsof +D -F p`` the live-cwd probe asks. 1
# (reported) when none can be read: a host without lsof cannot name its holders, so it keeps the slot.
_preserve_holder_pids() {
  local wt_path="$1" sname="$2" lsof_rc=0 out="" out_diag
  if command -v lsof >/dev/null 2>&1; then
    # An unlocked survey reads the shared snapshot's pids (hstack#5680); the locked step walks the slot.
    _survey_snapshot_pids out "$wt_path" || _worktree_capture out out_diag _wc_few_files lsof +D "$wt_path" -F p || lsof_rc=$?
    out="$(printf '%s\n' "$out" | sed -n 's/^p\([0-9][0-9]*\)$/\1/p' | sort -un)"
  fi
  # hstack#3388: holders that name the slot only in argv/PYTHONPATH/VIRTUAL_ENV (no cwd, no open file).
  local ref_pids="" ref_rc=0
  ref_pids="$(_slot_ref_holder_pids "$wt_path")" || ref_rc=$?
  [[ "$ref_rc" -le 1 ]] || return 1
  # ONE command after printf, so its status is the pipeline's (#3427 review); the empty line sorts first.
  if ! out="$(printf '%s\n%s\n' "$out" "$ref_pids" | sort -un)"; then
    echo "WARNING: worktree-claim preserve: slot '$sname' KEPT: its holder pids could not be merged." >&2
    return 1
  fi
  out="${out#$'\n'}"
  if [[ -z "$out" ]]; then
    echo "WARNING: worktree-claim preserve: slot '$sname' KEPT: a process uses '$wt_path' but no process id could be read (lsof missing or silent, lsof exit=$lsof_rc), so it cannot be told from a writer." >&2
    return 1
  fi
  printf '%s\n' "$out"
}

# Who holds the slot? 0 nobody; 3 only stale read-only followers (PRESERVE_FOLLOWERS lists "pid comm"); 1 some
# other process; 2 it cannot be told (reported).
_preserve_classify_holders() {
  local wt_path="$1" sname="$2" live_rc=0 pids pid rc
  PRESERVE_FOLLOWERS=""
  _has_live_cwd_in_worktree "$wt_path" || live_rc=$?
  case "$live_rc" in 1) return 0 ;; 0) ;; *) return 2 ;; esac
  pids="$(_preserve_holder_pids "$wt_path" "$sname")" || return 2
  while IFS= read -r pid; do
    rc=0
    _preserve_follower_check "$sname" "$pid" || rc=$?
    if [[ "$rc" -eq 1 ]]; then return 1; fi
  done <<< "$pids"
  if [[ -z "$PRESERVE_FOLLOWERS" ]]; then
    echo "WARNING: worktree-claim preserve: slot '$sname' KEPT: the processes using '$wt_path' vanished while being identified; the next run decides." >&2
    return 2
  fi
  return 3
}

_preserve_pid_gone() {
  local state=""
  state="$(ps -o stat= -p "$1")" || state=""
  state="${state//[[:space:]]/}"
  [[ -z "$state" || "$state" == Z* ]]
}

# SIGTERM every recorded follower, log each, wait for them to exit and confirm nothing holds the slot any more.
# 0 released from its holders, 1 a follower survived or something else now holds the slot (reported).
_preserve_reap_followers() {
  local sname="$1" wt_path="$2" pid comm tick alive rc=0
  while read -r pid comm; do
    [[ -n "$pid" ]] || continue
    echo "Stopping stale read-only follower of slot $sname: pid $pid ($comm) started over ${PRESERVE_AFTER_HOURS}h ago; sending SIGTERM"
    if ! kill -TERM "$pid"; then
      echo "ERROR: worktree-claim preserve: slot '$sname' KEPT: SIGTERM to its read-only follower pid $pid ($comm) failed." >&2
      return 1
    fi
  done <<< "$PRESERVE_FOLLOWERS"
  for (( tick = 0; tick < PRESERVE_FOLLOWER_WAIT_TICKS; tick++ )); do
    alive=0
    while read -r pid comm; do
      if [[ -n "$pid" ]] && ! _preserve_pid_gone "$pid"; then alive=1; fi
    done <<< "$PRESERVE_FOLLOWERS"
    [[ "$alive" -eq 1 ]] || break
    sleep 0.2
  done
  _preserve_classify_holders "$wt_path" "$sname" || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo "ERROR: worktree-claim preserve: slot '$sname' KEPT: a process still holds '$wt_path' after SIGTERM to its read-only followers." >&2
    return 1
  fi
}

# What stands between the slot and a plain release: sets PRESERVE_DIRTY / PRESERVE_UNPUB. 1 (reported) when a
# probe cannot answer.
_preserve_probe_work() {
  local wt_path="$1" sname="$2" probe rc
  PRESERVE_DIRTY=0 PRESERVE_UNPUB=0
  for probe in _worktree_has_tracked_or_staged_changes _worktree_has_untracked_changes _worktree_has_unpublished_commits; do
    rc=0
    "$probe" "$wt_path" || rc=$?
    if [[ "$rc" -gt 1 ]]; then
      echo "WARNING: worktree-claim preserve: slot '$sname' KEPT: $probe could not answer for '$wt_path' (exit=$rc${WORKTREE_UNPUBLISHED_COMMITS_ERROR:+: $WORKTREE_UNPUBLISHED_COMMITS_ERROR})." >&2
      return 1
    elif [[ "$rc" -eq 0 && "$probe" == *unpublished* ]]; then
      PRESERVE_UNPUB=1
    elif [[ "$rc" -eq 0 ]]; then
      PRESERVE_DIRTY=1
    fi
  done
}

# Preserve, then release a qualifying stale slot. 0 released (ledger line printed); 1 kept, nothing lost
# (not eligible, a blocker, a probe that cannot answer, git state no copy can carry, or the size cap); 2 failed (reported, the slot stays;
# a copy already made is kept when the removal itself failed).
_preserve_then_release() {
  local slot_dir="$1" sname="$2" wt_path="$3" context="$4" rc=0 holders=0
  _preserve_slot_gate "$slot_dir" "$sname" "$wt_path" || rc=$?
  case "$rc" in 0) ;; 3) return 2 ;; *) return 1 ;; esac
  _preserve_classify_holders "$wt_path" "$sname" || holders=$?
  case "$holders" in 0|3) ;; *) return 1 ;; esac
  _preserve_probe_work "$wt_path" "$sname" || return 1
  _preserve_refuse_unsaveable_state "$wt_path" "$sname" || return $?
  _preserve_save_then_release "$slot_dir" "$sname" "$wt_path" "$context" "$holders"
}

# The second half of _preserve_then_release: save whatever work there is, then release (same return codes).
_preserve_save_then_release() {
  local slot_dir="$1" sname="$2" wt_path="$3" context="$4" holders="$5" rc=0
  PRESERVE_DIR="" PRESERVE_FILE_COUNT=0 PRESERVE_BYTES=0 PRESERVE_COMMITS=0
  if [[ "$PRESERVE_DIRTY" -eq 1 || "$PRESERVE_UNPUB" -eq 1 ]]; then
    _preserve_save_work "$wt_path" "$sname" "$slot_dir" || rc=$?
    case "$rc" in 0) ;; 1) return 1 ;; *) return 2 ;; esac
  fi
  _preserve_release_step "$slot_dir" "$sname" "$wt_path" "$context" "$holders"
}

# The mutation half of _preserve_then_release, after the copy is verified: stop the followers, remove the
# worktree (dirty or not), drop the lock, and print the ledger line.
_preserve_release_step() {
  local slot_dir="$1" sname="$2" wt_path="$3" context="$4" holders="$5"
  if [[ "$holders" -eq 3 ]] && ! _preserve_reap_followers "$sname" "$wt_path"; then
    if [[ -n "$PRESERVE_DIR" ]] && ! _preserve_discard "$PRESERVE_DIR"; then return 2; fi
    return 1
  fi
  if ! _remove_git_worktree_registration "$wt_path" "$context" || ! _drop_slot_lock_loud "$slot_dir" "$context"; then
    echo "ERROR: worktree-claim preserve: slot '$sname' could not be released after its work was saved${PRESERVE_DIR:+; the verified copy is KEPT at $PRESERVE_DIR}." >&2
    return 2
  fi
  if [[ -n "$PRESERVE_DIR" ]]; then
    echo "Preserved then released stale slot $sname: $PRESERVE_FILE_COUNT files, $PRESERVE_BYTES bytes, commits=$PRESERVE_COMMITS -> $PRESERVE_DIR"
  else
    echo "Released stale slot $sname: nothing to preserve (no uncommitted, untracked or unpublished work)"
  fi
}

# prune: called in place by _prune_one_slot when a stale slot is not plain-safe to reclaim (scope: slot_dir,
# sname, wt_path, pruned, had_failure).
_prune_preserve_release() {
  local rc=0
  _preserve_then_release "$slot_dir" "$sname" "$wt_path" "prune slot '$sname'" || rc=$?
  case "$rc" in
    0) pruned=$((pruned + 1)) ;;
    1) ;;
    *) had_failure=1 ;;
  esac
  return 0
}

# prune, unlocked survey: is a slot the plain-safe probe refused worth the mutex? Only prune preserves, and the
# locked step repeats every probe. A bad knob goes to the locked step too, so it fails the command.
_maintenance_preserve_candidate() {
  local gate=0
  [[ "$1" == "prune" ]] || return 1
  _preserve_slot_gate "$slot_dir" "$sname" "$wt_path" || gate=$?
  [[ "$gate" -eq 0 || "$gate" -eq 3 ]]
}

# clean's _preserve_slot_gate (scope: slot_dir, sname, wt_path, preserve_failed), same return codes. Invalid
# knobs (3, reported by the gate) fail the command once the sweep is done, as a failed copy does (#3348 review).
_clean_preserve_gate() {
  local gate=0
  _preserve_slot_gate "$slot_dir" "$sname" "$wt_path" || gate=$?
  [[ "$gate" -ne 3 ]] || preserve_failed=1
  return "$gate"
}

# clean: called in place by _clean_classify_slot for an idle slot that is not plain-safe (scope: slot_dir,
# sname, wt_path, auto_safe, dry_run, action, released, preserve_failed). 0 = handled as a release (or a dry-run prediction);
# 1 = not handled, the slot stays needs-human-review.
_clean_preserve_then_release() {
  local gate=0 rc=0
  [[ "$auto_safe" -eq 1 ]] || return 1
  _clean_preserve_gate || gate=$?
  [[ "$gate" -ne 3 ]] || action="keep-preserve-misconfigured"
  [[ "$gate" -eq 0 ]] || return 1
  if [[ "$dry_run" -eq 1 ]]; then
    action="would-preserve-and-release"
    return 0
  fi
  if [[ "$CLEAN_PER_SLOT_MUTEX" -eq 1 ]]; then
    _clean_release_under_slot_mutex
    return 0
  fi
  _preserve_then_release "$slot_dir" "$sname" "$wt_path" "clean --auto-safe slot '$sname'" || rc=$?
  if [[ "$rc" -eq 2 ]]; then
    # Reported above; the command (or its locked step) fails once the sweep is done (#3348 review).
    action="keep-preserve-failed"
    preserve_failed=1
  fi
  [[ "$rc" -eq 0 ]] || return 1
  released=$((released + 1))
  action="release"
}

# clean: the activity probe kept a slot for "a live process inside". Succeeds (the keep is withdrawn) when only
# stale read-only followers hold it and it is otherwise eligible; under a mutating --auto-safe they are stopped
# and the whole activity probe is asked again. Scope: _clean_classify_slot's (keep_reason, auto_safe, dry_run).
_clean_stale_followers_exempt() {
  local holders=0
  [[ "$keep_reason" == "keep_reason=live-process-in-worktree" && "$auto_safe" -eq 1 ]] || return 1
  _clean_preserve_gate || return 1
  _preserve_classify_holders "$wt_path" "$sname" || holders=$?
  [[ "$holders" -eq 3 ]] || return 1
  if [[ "$dry_run" -eq 0 && "$CLEAN_PER_SLOT_MUTEX" -eq 0 ]]; then
    _preserve_reap_followers "$sname" "$wt_path" || return 1
    if keep_reason="$(_worktree_slot_activity_keep_reason "$slot_dir" "$wt_path")"; then return 1; fi
  fi
  keep_reason=""
  return 0
}

# The copy itself lives in a sibling part (size cap, #1489), sourced here. It is checked before it loads: a
# missing part stops the caller instead of leaving it half-defined. The directory is found without dirname.
_wcp_dir="${BASH_SOURCE[0]%/*}"
[[ "$_wcp_dir" != "${BASH_SOURCE[0]}" ]] || _wcp_dir=.
[[ "$_wcp_dir" == /* ]] || _wcp_dir="$PWD/$_wcp_dir"
if [[ ! -f "$_wcp_dir/worktree-claim-preserve-archive.sh" ]]; then
  printf 'worktree-claim-preserve: required part %s is missing; refusing to load partially\n' \
    "$_wcp_dir/worktree-claim-preserve-archive.sh" >&2
  exit 1
fi
# shellcheck source=worktree-claim-preserve-archive.sh
source "$_wcp_dir/worktree-claim-preserve-archive.sh"
unset _wcp_dir
