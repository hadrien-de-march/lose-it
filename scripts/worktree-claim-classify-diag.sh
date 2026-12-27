# shellcheck shell=bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# worktree-claim-classify.sh, part 8 of 8: the per-slot diagnostic summary and the active-slot proof for clean --auto-safe.
# Sourced by worktree-claim-classify.sh in file order (split for the size cap, #1489); not executable on its
# own.

_worktree_diagnostic_summary() {
  local wt_path="${1:-}"
  if [[ -z "$wt_path" || ! -d "$wt_path" ]]; then
    echo "path=${wt_path:-?} branch=? upstream=? ahead=? behind=? dirty=? untracked=? pr=unknown"
    return 0
  fi
  if [[ ! -d "$wt_path/.git" && ! -f "$wt_path/.git" ]]; then
    echo "path=$wt_path branch=? upstream=? ahead=? behind=? dirty=not-git-worktree untracked=? pr=unknown"
    return 0
  fi

  local branch upstream ahead="?" behind="?" dirty tracked_summary untracked_summary pr_state="unknown"
  local branch_state upstream_state rev_list_state="not-run" status_state untracked_state pr_lookup_state="not-run"
  _diag_branch

  _diag_upstream_counts

  _diag_tracked
  _diag_untracked
  if [[ -n "$tracked_summary" || -n "$untracked_summary" ]]; then
    dirty="yes"
  else
    dirty="no"
  fi

  _diag_pr_state

  echo "path=$wt_path branch=$branch branch_lookup=$branch_state upstream=${upstream:-none} upstream_lookup=$upstream_state ahead=$ahead behind=$behind rev_list=$rev_list_state dirty=$dirty status_lookup=$status_state untracked_lookup=$untracked_state tracked=${tracked_summary:-none} untracked=${untracked_summary:-none} pr=$pr_state pr_lookup=$pr_lookup_state"
}

# Look up the branch's PR through the cache-aware gh when it is a named non-home branch
# Split out of _worktree_diagnostic_summary for the size cap (#1489) and called in place, so it runs in
# _worktree_diagnostic_summary's scope.
_diag_pr_state() {
  local remote_output_diag
  # clean's locked step: no network call under the mutex (worktree-claim-clean-locked.sh, rule 2).
  [[ "${WORKTREE_DIAG_PR_LOOKUP:-}" != skip ]] || { pr_lookup_state="skipped-under-mutex"; return 0; }
  if command -v gh >/dev/null 2>&1 && [[ -n "$branch" && "$branch" != "detached" && "$branch" != worktree-home/* ]]; then
    local pr_json remote_output repo_slug gh_bin="gh"
    # Prefer the cache-aware wrapper. Worktree-claim-classify polls the
    # same handful of branches every cleanup pass; the cache eats most
    # of the cost of repeated ``pr list --head <branch>`` calls.
    if [[ "${HSTACK_GH_CACHE_DISABLE:-}" != "1" ]] && command -v gh-cached >/dev/null 2>&1; then
      gh_bin="gh-cached"
    fi
    if _worktree_capture remote_output remote_output_diag git -C "$wt_path" config --get remote.origin.url \
       && repo_slug="$(_github_repo_from_remote_url "$remote_output")"; then
      :
    else
      pr_lookup_state="error:remote=$(printf '%s' "${remote_output_diag:-$remote_output}" | _compact_diag)"
      repo_slug=""
    fi
    _diag_pr_lookup
  fi
  return 0
}


# The state of the branch's latest PR (merged, open, closed, none) and how the lookup went
# Split out of _worktree_diagnostic_summary for the size cap (#1489) and called in place, so it runs in
# _worktree_diagnostic_summary's scope.
_diag_pr_lookup() {
  local pr_json_diag
  if [[ -n "$repo_slug" ]] && _worktree_capture pr_json pr_json_diag "$gh_bin" pr list --repo "$repo_slug" --head "$branch" --state all --limit 1 --json number,state,mergedAt; then
    pr_lookup_state="ok"
    if [[ "$pr_json" == *'"mergedAt":'* && "$pr_json" != *'"mergedAt":null'* ]]; then
      pr_state="merged"
    elif [[ "$pr_json" == *'"state":"OPEN"'* ]]; then
      pr_state="open"
    elif [[ "$pr_json" == *'"state":"CLOSED"'* ]]; then
      pr_state="closed"
    elif [[ "$pr_json" == "[]" ]]; then
      pr_state="none"
    fi
  elif [[ -n "$repo_slug" ]]; then
    pr_lookup_state="error:$(printf '%s' "$pr_json_diag" | _compact_diag)"
    pr_state="unknown"
  fi
  return 0
}


# The first five cleanable untracked paths, or ? when they cannot be listed
# Split out of _worktree_diagnostic_summary for the size cap (#1489) and called in place, so it runs in
# _worktree_diagnostic_summary's scope.
_diag_untracked() {
  local untracked_output
  if untracked_output="$(_worktree_cleanable_paths "$wt_path")"; then
    untracked_summary=""
    if [[ -n "$untracked_output" ]]; then
      untracked_summary="$(printf '%s\n' "$untracked_output" | sed -n '1,5p' | tr '\n' ';')"
    fi
    untracked_state="ok"
  else
    untracked_summary="?"
    untracked_state="error:$(printf '%s' "$untracked_output" | _compact_diag)"
  fi
  return 0
}


# The first five tracked changes, or ? when git status fails
# Split out of _worktree_diagnostic_summary for the size cap (#1489) and called in place, so it runs in
# _worktree_diagnostic_summary's scope.
_diag_tracked() {
  local tracked_output tracked_output_diag
  if _worktree_capture tracked_output tracked_output_diag git -C "$wt_path" status --porcelain --untracked-files=no; then
    tracked_summary=""
    if [[ -n "$tracked_output" ]]; then
      tracked_summary="$(printf '%s\n' "$tracked_output" | sed -n '1,5p' | tr '\n' ';')"
    fi
    status_state="ok"
  else
    tracked_summary="?"
    status_state="error:$(printf '%s' "$tracked_output_diag" | _compact_diag)"
  fi
  return 0
}


# The upstream (else origin/main) and the ahead/behind counts against it
# Split out of _worktree_diagnostic_summary for the size cap (#1489) and called in place, so it runs in
# _worktree_diagnostic_summary's scope.
_diag_upstream_counts() {
  local upstream_output upstream_output_diag origin_main_output origin_main_output_diag counts counts_diag
  if _worktree_capture upstream_output upstream_output_diag git -C "$wt_path" rev-parse --abbrev-ref --symbolic-full-name '@{u}'; then
    upstream="$upstream_output"
    upstream_state="ok"
  else
    if _worktree_capture origin_main_output origin_main_output_diag git -C "$wt_path" rev-parse --verify origin/main; then
      upstream="origin/main"
      upstream_state="fallback-origin-main"
    else
      upstream=""
      upstream_state="none:upstream=$(printf '%s' "$upstream_output_diag" | _compact_diag),origin_main=$(printf '%s' "$origin_main_output_diag" | _compact_diag)"
    fi
  fi
  [[ -n "$upstream" ]] || return 0
  if _worktree_capture counts counts_diag git -C "$wt_path" rev-list --left-right --count "${upstream}...HEAD" \
     && { [[ "$counts" =~ ^[0-9]+[[:space:]]+[0-9]+$ ]] || { counts_diag="invalid integer counts: $counts"; false; }; }; then
    behind="${counts%%[[:space:]]*}"
    ahead="${counts##*[[:space:]]}"
    rev_list_state="ok"
  else
    rev_list_state="error:$(printf '%s' "$counts_diag" | _compact_diag)"
    behind="?"
    ahead="?"
  fi
  return 0
}


# The current branch (or detached) and how the lookup went
# Split out of _worktree_diagnostic_summary for the size cap (#1489) and called in place, so it runs in
# _worktree_diagnostic_summary's scope.
_diag_branch() {
  local branch_output branch_output_diag
  if _worktree_capture branch_output branch_output_diag git -C "$wt_path" branch --show-current; then
    branch="${branch_output:-detached}"
    branch_state="ok"
  else
    branch="?"
    branch_state="error:$(printf '%s' "$branch_output_diag" | _compact_diag)"
  fi
  return 0
}


# ---------------------------------------------------------------------------
# Active-slot proof for ``clean --auto-safe`` (ported from QTP PR #13325).
#
# A stale HEARTBEAT is not proof a slot is idle: the heartbeat is refreshed
# only when worktree-claim.sh itself runs inside the slot, and
# ``.hstack-claim-pid`` is the short-lived Bash-tool shell that ran the claim.
# On 2026-10-07 the hourly disk self-heal released a consumer session's
# clean, DETACHED deploy slot mid-day and the next deploy died with "no such
# file or directory".
#
# ``_worktree_slot_activity_keep_reason <lock_dir> <wt_path>`` prints ONE
# ``keep_reason=...`` token and returns 0 when the slot must be KEPT; it
# returns 1 (printing nothing) only when idleness is PROVEN. A probe that
# cannot answer is a KEEP. Checks: a ``git worktree lock``; (a) a live process inside the worktree;
# (c) the claiming session (lock ``session_pid`` + ``session_pid_start``,
# written at claim) or ``.hstack-claim-pid`` still alive; (b) the lock dir,
# the worktree's git HEAD/reflog, or any file of the tree written within the
# active window. The git index is deliberately NOT a recency signal: the
# ``git status`` this very clean run performs rewrites it.
# ---------------------------------------------------------------------------
# UNVALIDATED: 24h window — a day covers one session's intermittent use.
WORKTREE_ACTIVE_WINDOW_HOURS="${HSTACK_WORKTREE_ACTIVE_WINDOW_HOURS:-24}"

_trim_spaces() {
  printf '%s' "${1:-}" | tr -s ' \n' ' ' | sed 's/^ //;s/ $//'
}

_pid_alive_with_start() {
  # $1 pid, $2 expected `ps -o lstart=` (empty: liveness only).
  # 0 = alive (and start matches when given), 1 = gone or PID reused,
  # 2 = probe error / unparseable pid.
  local pid="${1:-}" want_start ps_rc=0 got_start
  want_start="$(_trim_spaces "${2:-}")"
  [[ "$pid" =~ ^[0-9]+$ && "$pid" -gt 1 ]] || return 2
  # Same canonical form the claim recorded (worktree-claim-locks.sh).
  got_start="$(LC_ALL=C TZ=UTC ps -o lstart= -p "$pid" 2>/dev/null)" || ps_rc=$?
  if [[ "$ps_rc" -ne 0 ]]; then
    # ps exits 1 for a missing pid; confirm with kill -0 so a broken ps
    # never reads as "dead". Only ESRCH proves death: a kill -0 DENIED
    # (EPERM, another user's live process) is unprovable, not gone.
    local kill_err
    if kill_err="$(kill -0 "$pid" 2>&1)"; then
      _probe_warn "pid $pid: ps -o lstart= exited $ps_rc although kill -0 finds the process; start time unprovable"
      return 2
    fi
    case "$kill_err" in
      *"No such process"*) return 1 ;;
      *)
        # The caller only reports "unprovable (rc=2)": name the cause here so a permission failure can be
        # diagnosed without rerunning the probe (hstack#2867).
        _probe_warn "pid $pid: ps -o lstart= exited $ps_rc and kill -0 could not decide: ${kill_err:-no diagnostic}"
        return 2
        ;;
    esac
  fi
  got_start="$(_trim_spaces "$got_start")"
  # Only a well-formed `ps -o lstart=` record (HH:MM:SS then the year, in
  # any locale) can prove PID reuse.
  if [[ -n "$want_start" && ! "$want_start" =~ [0-9]{2}:[0-9]{2}:[0-9]{2}.*[0-9]{4} ]]; then
    return 2
  fi
  if [[ -n "$want_start" && "$got_start" != "$want_start" ]]; then
    return 1
  fi
  return 0
}

_probe_warn() {
  # A probe that cannot answer KEEPS the slot; its cause still goes to stderr.
  echo "WARNING: worktree-claim clean: $*" | _compact_diag >&2
}

_slot_session_pid_keep_reason() {
  local lock_dir="${1:-}" pid start="" rc=0 pid_diag start_diag
  [[ -n "$lock_dir" && -e "$lock_dir/session_pid" ]] || return 1
  if ! _worktree_capture pid pid_diag cat "$lock_dir/session_pid"; then
    _probe_warn "cannot read '$lock_dir/session_pid': $pid_diag"
    echo "keep_reason=session-pid-unreadable"
    return 0
  fi
  pid="$(printf '%s' "$pid" | tr -d '[:space:]')"
  if [[ -e "$lock_dir/session_pid_start" ]] \
     && ! _worktree_capture start start_diag cat "$lock_dir/session_pid_start"; then
    _probe_warn "cannot read '$lock_dir/session_pid_start': $start_diag"
    echo "keep_reason=session-pid-start-unreadable"
    return 0
  fi
  _pid_alive_with_start "$pid" "$start" || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    echo "keep_reason=claiming-session-alive(pid=$pid)"
    return 0
  elif [[ "$rc" -ne 1 ]]; then
    _probe_warn "liveness of session pid '$pid' from '$lock_dir/session_pid' is unprovable (rc=$rc)"
    echo "keep_reason=session-liveness-unprovable(pid=$pid)"
    return 0
  fi
  return 1
}

_slot_claim_pid_keep_reason() {
  local wt_path="${1:-}" pid pid_diag
  [[ -e "$wt_path/.hstack-claim-pid" ]] || return 1
  # An unreadable claim-pid file is UNPROVABLE, never "no claim": KEEP (QTP
  # OPERATOR RULING 2026-10-11, fail-safe direction of QTP #13328).
  if ! _worktree_capture pid pid_diag cat "$wt_path/.hstack-claim-pid"; then
    _probe_warn "cannot read '$wt_path/.hstack-claim-pid': $pid_diag"
    echo "keep_reason=claim-pid-unreadable"
    return 0
  fi
  pid="$(printf '%s' "$pid" | tr -d '[:space:]')"
  # "0" is the writer's "no caller pid" sentinel (worktree-claim-prepare.sh):
  # no claim. Any other content that is not a usable pid, or a liveness probe
  # that cannot answer, is UNPROVABLE and KEEPS the slot.
  [[ "$pid" == "0" ]] && return 1
  local rc=0
  _pid_alive_with_start "$pid" "" || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    echo "keep_reason=claim-pid-alive(pid=$pid)"
    return 0
  elif [[ "$rc" -ne 1 ]]; then
    _probe_warn "liveness of claim pid '$pid' from '$wt_path/.hstack-claim-pid' is unprovable (rc=$rc)"
    echo "keep_reason=claim-pid-liveness-unprovable(pid=$pid)"
    return 0
  fi
  return 1
}

_slot_git_recency_keep_reason() {
  local wt_path="$1" hours="$2" gitdir f recent find_rc gitdir_diag recent_diag
  if ! _worktree_capture gitdir gitdir_diag git -C "$wt_path" rev-parse --absolute-git-dir || [[ -z "$gitdir" ]]; then
    _probe_warn "git rev-parse --absolute-git-dir failed in '$wt_path': $gitdir_diag"
    echo "keep_reason=git-dir-unprovable"
    return 0
  fi
  # NOT the index: `git status` (this clean run's diagnostics) rewrites it.
  for f in HEAD logs/HEAD ORIG_HEAD FETCH_HEAD; do
    [[ -e "$gitdir/$f" ]] || continue
    find_rc=0
    _worktree_capture recent recent_diag find "$gitdir/$f" -maxdepth 0 -mmin "-$((hours * 60))" -print || find_rc=$?
    if [[ "$find_rc" -ne 0 ]]; then
      _probe_warn "git recency probe of '$gitdir/$f' failed (find_rc=$find_rc): $recent_diag"
      echo "keep_reason=git-recency-unprovable($f)"
      return 0
    fi
    if [[ -n "$recent" ]]; then
      echo "keep_reason=git-${f//\//-}-touched-within-${hours}h"
      return 0
    fi
  done
  return 1
}

_slot_dir_recency_keep_reason() {
  # $1 dir, $2 hours, $3 label (claim|tree). Any find error is a KEEP;
  # head closing the pipe after a hit (SIGPIPE) is not an error.
  local dir="$1" hours="$2" label="$3" err_file recent find_rc=0
  err_file="$(mktemp "${TMPDIR:-/tmp}/wt-activity-find.XXXXXX")" || {
    _probe_warn "mktemp failed for the ${label} recency probe of '$dir'"
    echo "keep_reason=${label}-recency-unprovable(mktemp)"
    return 0
  }
  recent="$(set -o pipefail; find "$dir" -mmin "-$((hours * 60))" -print 2>"$err_file" | head -1)" || find_rc=$?
  if [[ -n "$recent" ]]; then
    rm -f "$err_file"
    echo "keep_reason=${label}-touched-within-${hours}h"
    return 0
  fi
  if [[ "$find_rc" -ne 0 || -s "$err_file" ]]; then
    # Keep the cause visible: name the path and what find said on stderr.
    _probe_warn "${label} recency probe of '$dir' failed (find_rc=$find_rc): $(cat "$err_file")"
    rm -f "$err_file"
    echo "keep_reason=${label}-recency-unprovable(find_rc=$find_rc)"
    return 0
  fi
  rm -f "$err_file"
  return 1
}

_slot_live_process_keep_reason() {
  local wt_path="$1" live_rc=0 live_out
  live_out="$(_has_live_cwd_in_worktree "$wt_path" 2>&1)" || live_rc=$?
  if [[ "$live_rc" -eq 0 ]]; then
    echo "keep_reason=live-process-in-worktree"
    return 0
  elif [[ "$live_rc" -ne 1 ]]; then
    _probe_warn "live-process probe of '$wt_path' could not answer (rc=$live_rc): ${live_out:-no diagnostic output}"
    echo "keep_reason=live-process-probe-unprovable(rc=$live_rc)"
    return 0
  fi
  return 1
}

_worktree_slot_activity_keep_reason() {
  local lock_dir="${1:-}" wt_path="${2:-}" hours="$WORKTREE_ACTIVE_WINDOW_HOURS"
  if [[ ! "$hours" =~ ^[0-9]+$ || "$hours" -lt 1 ]]; then
    echo "keep_reason=active-window-invalid(HSTACK_WORKTREE_ACTIVE_WINDOW_HOURS=$hours)"
    return 0
  fi
  if [[ -z "$wt_path" || ! -d "$wt_path" ]]; then
    echo "keep_reason=worktree-path-unreadable"
    return 0
  fi
  _slot_git_lock_keep_reason "$wt_path" && return 0
  _slot_live_process_keep_reason "$wt_path" && return 0
  _slot_session_pid_keep_reason "$lock_dir" && return 0
  _slot_claim_pid_keep_reason "$wt_path" && return 0
  if [[ -n "$lock_dir" && -d "$lock_dir" ]]; then
    _slot_dir_recency_keep_reason "$lock_dir" "$hours" claim && return 0
  fi
  _slot_git_recency_keep_reason "$wt_path" "$hours" && return 0
  _slot_dir_recency_keep_reason "$wt_path" "$hours" tree && return 0
  return 1
}
