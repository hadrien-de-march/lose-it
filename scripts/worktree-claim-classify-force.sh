# shellcheck shell=bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# worktree-claim-classify.sh, part 7 of 8: remote publication, reclaim/force-reset safety and the force-reset blocker reason.
# Sourced by worktree-claim-classify.sh in file order (split for the size cap, #1489); not executable on its
# own.

# Is the worktree's HEAD published to its OWN remote branch, read LIVE?
#
#   0  published: HEAD is the remote branch tip or an ancestor of it
#   1  not published: detached HEAD, no such remote branch, or HEAD not in it
#   2  could not be probed; ``WORKTREE_UNPUBLISHED_COMMITS_ERROR`` is set
#
# WHY LIVE (``ls-remote``) AND NOT ``refs/remotes/*``. A remote-tracking ref is
# a CACHE of what the remote held at the last fetch. If the branch was since
# force-pushed past HEAD, or deleted unmerged, a stale tracking ref still
# "contains" HEAD while the remote no longer does -- and that is the fail-OPEN
# direction: the worktree is removed and the only copy of the commits goes with
# it. So the tip is read from the remote itself, and any tracking ref -- this
# branch's or another's -- is never taken as proof. Every network or git
# failure is a PROBE failure (2), never "not published" and never "published".
_worktree_head_published_to_remote() {
  local wt_path="${1:-}" branch_diag head_sha_diag
  local branch rc=0 secs head_sha pub_remote="" pub_ref="" pub_tip=""
  _worktree_capture branch branch_diag git -C "$wt_path" symbolic-ref --quiet --short HEAD || rc=$?
  if [[ "$rc" -eq 1 ]]; then
    return 1 # detached HEAD: there is no branch for it to be published to
  elif [[ "$rc" -ne 0 ]]; then
    _set_unpublished_probe_error "worktree '$wt_path': cannot read the current branch for the remote-publication probe: $branch_diag"
    return 2
  fi
  if ! secs="$(_worktree_remote_probe_timeout)"; then
    _set_unpublished_probe_error "worktree '$wt_path': remote-publication probe not run: $secs"
    return 2
  fi
  _worktree_branch_remote_ref "$wt_path" "$branch" || return 2
  if ! _worktree_capture head_sha head_sha_diag git -C "$wt_path" rev-parse --verify 'HEAD^{commit}'; then
    _set_unpublished_probe_error "worktree '$wt_path': cannot resolve HEAD for the remote-publication probe: $head_sha_diag"
    return 2
  fi
  rc=0
  _worktree_remote_tip "$wt_path" "$pub_remote" "$pub_ref" "$secs" || rc=$?
  [[ "$rc" -eq 0 ]] || return "$rc"
  _worktree_head_in_remote_tip "$wt_path" "$pub_remote" "$pub_ref" "$secs" "$head_sha" "$pub_tip" || return $?
  _clean_prime_remote_tracking "$wt_path" "$pub_remote" "$pub_ref" "$secs"
}

_worktree_has_untracked_changes() {
  local wt_path="${1:-}"
  [[ -n "$wt_path" && -d "$wt_path" ]] || return 1
  [[ -d "$wt_path/.git" || -f "$wt_path/.git" ]] || return 1

  local cleanable_output
  if ! cleanable_output="$(_worktree_cleanable_paths "$wt_path")"; then
    return 2
  fi
  [[ -n "$cleanable_output" ]]
}

# `git -C WT ARGS...` with its STDOUT put in the variable named $1. On failure that variable holds the command's
# stderr and exit status instead, and this returns 1. stderr never joins a value: a git wrapper warning on stderr
# made every fresh slot's branch read "WARNING ...\nworktree-home/<slot>", so each failed this check, and one
# claim walked about 370 slot names, leaving a branch for each (hstack#3726).
_postcondition_git() {
  local __postcondition_var="$1" __postcondition_wt="$2" __postcondition_err __postcondition_value rc=0
  shift 2
  if ! __postcondition_err="$(mktemp "${TMPDIR:-/tmp}/hstack-wt-postcondition-XXXXXX")"; then
    printf -v "$__postcondition_var" '%s' "cannot create a stderr file under ${TMPDIR:-/tmp}"
    return 1
  fi
  __postcondition_value="$(git -C "$__postcondition_wt" "$@" 2>"$__postcondition_err")" || rc=$?
  if (( rc != 0 )); then
    __postcondition_value="$(cat "$__postcondition_err") (git $1 exited $rc)"
  elif [[ -s "$__postcondition_err" ]]; then
    # Kept out of the value, never dropped: on a successful probe, what git (or a wrapper) said goes to OUR stderr
    # with its context, so a wrapper warning stays visible (hstack#3730).
    echo "worktree-claim: post-condition probe 'git $*' in '$__postcondition_wt' succeeded and said on stderr:" >&2
    cat "$__postcondition_err" >&2
  fi
  rm -f "$__postcondition_err"
  printf -v "$__postcondition_var" '%s' "$__postcondition_value"
  return $(( rc != 0 ))
}

# Move the slot to its home branch $1 at ONE reading of origin/main, kept in the caller's reset_base. Given the name,
# `checkout -B` reads the ref twice, once for the files and once for the branch: when a peer's fetch moved it in
# between, the branch started on the newer commit with the older files staged. A commit id sets no upstream, so a claim
# that wants one (no CLAIM_SPLIT_TRACK_FLAG) gets it set here. Runs in _claim_bring_to_origin_main's scope.
_claim_checkout_home_at_one_reading() {
  reset_base="$(git -C "$wt_path" rev-parse --verify 'origin/main^{commit}')" || return 1
  git -C "$wt_path" checkout -f -B "$1" "$reset_base" || return 1
  [[ -n "$CLAIM_SPLIT_TRACK_FLAG" ]] || git -C "$wt_path" branch --set-upstream-to=origin/main "$1"
}

# The post-conditions a successful claim promises its caller: the slot is
# on its own home branch, at commit $3 when given, with a clean tree. Prints the first violation and
# returns 0; returns 1 when both hold. Checked AFTER the reset so a reset
# that exits 0 without doing its job can never hand out a peer's branch or
# leftover files (hstack#1682).
_worktree_claim_postcondition_violation() {
  local wt_path="$1" home_branch="$2" expected="${3:-}" branch head status_out why="" tree=""
  if ! _postcondition_git branch "$wt_path" branch --show-current; then
    why="branch probe failed: $branch"
  elif [[ "$branch" != "$home_branch" ]]; then
    why="HEAD is on '${branch:-detached HEAD}', not the slot home branch '$home_branch'"
  fi
  if [[ -n "$why" && -z "$expected" ]]; then
    printf '%s\n' "$why"
    return 0
  fi
  if ! _postcondition_git status_out "$wt_path" status --porcelain --untracked-files=all; then
    tree="status probe failed: $status_out"
  elif [[ -n "$status_out" ]]; then
    tree="tree not clean: $(printf '%s\n' "$status_out" | tr '\n' ';')"
  fi
  if [[ -z "$expected" ]]; then
    [[ -n "$tree" ]] || return 1
    printf '%s\n' "$tree"
    return 0
  fi
  # With the commit the reset was given, one line says all three: a checkout whose ref moved shows in any of them.
  _postcondition_git head "$wt_path" rev-parse HEAD || head="unreadable: $head"
  [[ -n "$why$tree" || "$head" != "$expected" ]] || return 1
  printf '%s%s (HEAD is %s, the reset was given %s from origin/main)\n' \
    "${why:+$why; }" "${tree:-tree clean}" "$head" "$expected"
}

# Does a directory hold files but no ``.git``? Every git probe answers "nothing to lose" there, because git cannot
# look inside. 0 = yes, 1 = no (an empty or absent directory loses nothing), 2 = it cannot be listed (reported).
_worktree_lost_its_git_link() {
  local wt_path="${1:-}" first first_diag
  [[ -n "$wt_path" && -d "$wt_path" && ! -d "$wt_path/.git" && ! -f "$wt_path/.git" ]] || return 1
  if ! _worktree_capture first first_diag find "$wt_path/" -mindepth 1 -maxdepth 1 -print -quit; then
    echo "worktree-claim: refusing to auto-reclaim '$wt_path': it has no .git and cannot be listed: $first_diag" >&2
    return 2
  fi
  [[ -n "$first" ]]
}

# Is a tracked file marked assume-unchanged (a lowercase ``ls-files -v`` tag) or skip-worktree (S)? git then reports
# no edit of it. A skip-worktree file that is not on disk is one a sparse checkout left out: it hides nothing. A name
# git prints in quotes cannot be looked up, so it counts as present. 0 = yes, 1 = no, 2 = git failed (reported).
_worktree_has_flag_hidden_files() {
  local wt_path="${1:-}" flagged entry
  [[ -n "$wt_path" && ( -d "$wt_path/.git" || -f "$wt_path/.git" ) ]] || return 1
  if ! flagged="$(set -o pipefail; git -C "$wt_path" -c core.quotePath=false ls-files -v | awk '/^([a-z]|S) /')"; then
    echo "worktree-claim: refusing to auto-reclaim '$wt_path': its index entries cannot be listed." >&2
    return 2
  fi
  while IFS= read -r entry; do
    case "$entry" in
      "") ;;
      "S \""*) return 0 ;;
      "S "*) [[ ! -e "$wt_path/${entry#S }" && ! -L "$wt_path/${entry#S }" ]] || return 0 ;;
      *) return 0 ;;
    esac
  done <<< "$flagged"
  return 1
}

# May the slot be deleted? Only when every probe answers a clean "no"; one that cannot tell keeps the slot.
# ``sweep-orphans`` asks the same probes, with words for each (_sweep_orphan_skip_reason): keep the two lists equal.
_worktree_lock_is_safe_to_reclaim() {
  local probe
  for probe in _has_live_cwd_in_worktree _worktree_lost_its_git_link _worktree_has_uncommitted_changes \
      _worktree_has_flag_hidden_files _worktree_has_unpublished_commits _probe_nested_git_entry; do
    _worktree_probe_answers_no "$probe" "${1:-}" || return 1
  done
  return 0
}

_worktree_probe_current_upstream() {
  local upstream_output_diag
  # Query ref metadata directly so "no upstream configured" remains a
  # data result instead of a locale-sensitive stderr string parse.
  local wt_path="${1:-}"
  local current_branch="${2:-}"
  WORKTREE_CURRENT_UPSTREAM=""
  WORKTREE_CURRENT_UPSTREAM_ERROR=""
  [[ -n "$wt_path" && -d "$wt_path" ]] || return 2
  [[ -d "$wt_path/.git" || -f "$wt_path/.git" ]] || return 2
  [[ -n "$current_branch" ]] || {
    WORKTREE_CURRENT_UPSTREAM_ERROR="current branch unknown"
    return 2
  }

  local upstream_output
  if _worktree_capture upstream_output upstream_output_diag git -C "$wt_path" for-each-ref --format='%(upstream:short)' "refs/heads/$current_branch"; then
    WORKTREE_CURRENT_UPSTREAM="$(printf '%s\n' "$upstream_output" | sed -n '1p')"
    [[ -n "$WORKTREE_CURRENT_UPSTREAM" ]] && return 0
    return 1
  fi
  WORKTREE_CURRENT_UPSTREAM_ERROR="$(printf '%s\n' "$upstream_output_diag" | tr '\n' ';' | sed -E 's/[[:space:]]+/ /g; s/;[[:space:]]*$//')"
  return 2
}

# Predicate for the "fresh claim lands on a pre-existing worktree" path
# (hstack#185). Dirty tracked files, unpublished commits or a live
# process inside the worktree are NOT acceptable — force-resetting any
# of them would silently destroy somebody's uncommitted work or yank the
# worktree out from under a running process. hstack#185 originally let
# dirty tracked files through to be clobbered by the force reset; that
# destroyed tracked edits of an unlocked-but-occupied slot and handed the
# slot out (hstack#1682), so a dirty tree now refuses too. When this
# returns non-zero for an unlocked slot, the claim loop MUST quarantine
# the slot (preserving the work) and move on, not retry forever.
_worktree_is_safe_to_force_reset() {
  local wt_path="${1:-}"
  local expected_home_branch="${2:-}"
  [[ -n "$wt_path" && -d "$wt_path" ]] || return 1
  # Linked-worktree marker is a FILE, not a directory. A .git directory
  # here would mean this is a regular clone (already rejected upstream)
  # or a broken state; either way, we should not force-reset it.
  [[ -f "$wt_path/.git" ]] || return 1

  local current_branch
  current_branch="$(git -C "$wt_path" branch --show-current 2>/dev/null || echo "")"
  if [[ -n "$expected_home_branch" && "$current_branch" != "$expected_home_branch" ]]; then
    _worktree_probe_current_upstream "$wt_path" "$current_branch"
    local upstream_status=$?
    if [[ "$upstream_status" -eq 2 ]]; then
      return 1
    fi
    if [[ -n "$WORKTREE_CURRENT_UPSTREAM" && "$WORKTREE_CURRENT_UPSTREAM" != "origin/main" ]]; then
      return 1
    fi
  fi

  # Each probe must answer a clean "no" (status 1). A probe error (e.g. lsof permission denied) refuses too:
  # be conservative and quarantine the slot instead of force-resetting blindly. Untracked leftovers are a
  # separate probe from tracked/staged changes, so the blocker reason can name them on their own.
  local probe
  for probe in _worktree_has_tracked_or_staged_changes _has_live_cwd_in_worktree \
      _worktree_has_untracked_changes _worktree_has_unpublished_commits; do
    _worktree_probe_answers_no "$probe" "$wt_path" || return 1
  done
  return 0
}

# Succeeds only when PROBE WT_PATH answers a clean "no" (status 1); yes (0) and can't-tell (anything else)
# fail. The rule every probe of the force-reset safety check follows, stated once (#1489).
_worktree_probe_answers_no() {
  local probe_status=0
  "$1" "$2" || probe_status=$?
  [[ "$probe_status" -eq 1 ]]
}

_worktree_force_reset_blocker_reason() {
  local wt_path="${1:-}"
  local expected_home_branch="${2:-}"
  [[ -n "$wt_path" && -d "$wt_path" ]] || {
    printf '%s\n' "missing worktree path"
    return 0
  }
  [[ -f "$wt_path/.git" ]] || {
    printf '%s\n' "not a linked worktree"
    return 0
  }

  local current_branch
  current_branch="$(git -C "$wt_path" branch --show-current 2>/dev/null || echo "")"
  local __r__force_reset_branch_blocker=''
  _force_reset_branch_blocker
  [[ -z "$__r__force_reset_branch_blocker" ]] || return "$__r__force_reset_branch_blocker"

  _force_reset_probe_blocks _worktree_has_tracked_or_staged_changes "$wt_path" \
    "uncommitted tracked or staged changes (a force reset would destroy them)" "dirty-worktree probe error" \
    && return 0
  _force_reset_probe_blocks _has_live_cwd_in_worktree "$wt_path" \
    "live CWD inside worktree" "live-CWD probe error" && return 0

  local __r__force_reset_cleanable_blocker=''
  _force_reset_cleanable_blocker
  [[ -z "$__r__force_reset_cleanable_blocker" ]] || return "$__r__force_reset_cleanable_blocker"

  local __r__force_reset_unpublished_blocker=''
  _force_reset_unpublished_blocker
  [[ -z "$__r__force_reset_unpublished_blocker" ]] || return "$__r__force_reset_unpublished_blocker"

  printf '%s\n' "unknown force-reset safety failure"
}

# Name the blocker when commits are unpublished, or the probe cannot tell
# Split out of _worktree_force_reset_blocker_reason for the size cap (#1489) and called in place, so it runs
# in _worktree_force_reset_blocker_reason's scope.
_force_reset_unpublished_blocker() {
  local unpublished_status
  if _worktree_has_unpublished_commits "$wt_path"; then
    printf '%s\n' "unpublished commits ahead of origin/main (merged-PR proof: ${WORKTREE_MERGED_PR_PROOF_NOTE:-not attempted})"
    { __r__force_reset_unpublished_blocker=0; return 0; }
  else
    unpublished_status=$?
  fi
  if [[ "$unpublished_status" -ne 1 ]]; then
    printf '%s\n' "unpublished-commit probe error: ${WORKTREE_UNPUBLISHED_COMMITS_ERROR:-unknown rev-list failure}"
    { __r__force_reset_unpublished_blocker=0; return 0; }
  fi
  return 0
}


# Name the blocker when cleanable paths are present (first five), or they cannot be listed
# Split out of _worktree_force_reset_blocker_reason for the size cap (#1489) and called in place, so it runs
# in _worktree_force_reset_blocker_reason's scope.
_force_reset_cleanable_blocker() {
  local cleanable_output
  if ! cleanable_output="$(_worktree_cleanable_paths "$wt_path")"; then
    printf '%s\n' "cleanable-path probe error"
    { __r__force_reset_cleanable_blocker=0; return 0; }
  fi
  if [[ -n "$cleanable_output" ]]; then
    local cleanable_summary
    cleanable_summary="$(printf '%s\n' "$cleanable_output" | sed -n '1,5p' | tr '\n' ';')"
    cleanable_summary="${cleanable_summary%;}"
    printf '%s\n' "cleanable paths present: ${cleanable_summary}"
    { __r__force_reset_cleanable_blocker=0; return 0; }
  fi
  return 0
}


# Name the blocker when the worktree sits on a published non-home branch, or its upstream cannot be read
# Split out of _worktree_force_reset_blocker_reason for the size cap (#1489) and called in place, so it runs
# in _worktree_force_reset_blocker_reason's scope.
_force_reset_branch_blocker() {
  if [[ -n "$expected_home_branch" && "$current_branch" != "$expected_home_branch" ]]; then
    _worktree_probe_current_upstream "$wt_path" "$current_branch"
    local upstream_status=$?
    if [[ "$upstream_status" -eq 2 ]]; then
      printf '%s\n' "upstream probe error: ${WORKTREE_CURRENT_UPSTREAM_ERROR:-unknown upstream lookup failure}"
      { __r__force_reset_branch_blocker=0; return 0; }
    fi
    if [[ -n "$WORKTREE_CURRENT_UPSTREAM" && "$WORKTREE_CURRENT_UPSTREAM" != "origin/main" ]]; then
      printf '%s\n' "published non-home branch '$current_branch' tracks '$WORKTREE_CURRENT_UPSTREAM'"
      { __r__force_reset_branch_blocker=0; return 0; }
    fi
  fi
  return 0
}


# PROBE WT_PATH YES_REASON ERROR_REASON: print YES_REASON when the probe answers yes (0) or ERROR_REASON when
# it cannot tell (anything but 1), and succeed so the blocker reason stops there; 1 on a clean "no" (#1489).
_force_reset_probe_blocks() {
  local probe_status=0
  "$1" "$2" || probe_status=$?
  case "$probe_status" in
    0) printf '%s\n' "$3" ;;
    1) return 1 ;;
    *) printf '%s\n' "$4" ;;
  esac
}

_github_repo_from_remote_url() {
  local remote_url="$1"
  case "$remote_url" in
    git@github.com:*.git)
      printf '%s\n' "${remote_url#git@github.com:}" | sed -E 's/\.git$//'
      ;;
    https://github.com/*.git|http://github.com/*.git)
      printf '%s\n' "$remote_url" | sed -E 's#^https?://github.com/##; s/\.git$//'
      ;;
    https://github.com/*|http://github.com/*)
      printf '%s\n' "$remote_url" | sed -E 's#^https?://github.com/##'
      ;;
    *)
      return 1
      ;;
  esac
}
