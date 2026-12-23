# shellcheck shell=bash
# worktree-claim helpers: a top-level ``release`` checks before the host mutex and holds it only for what can have
# changed since, and for the removal. Sourced, once, by worktree-claim-release.sh.
#
# Measured on 2026-12-22 at load 440-570: one release held the mutex for its whole run, the merged-PR lookup on GitHub
# (bounded at 10 s), the read of the remote branch (30 s), the comparison with main and the measure of the checkout's
# private size (20 s) included, while every claim of the host waited behind it.
#
# RELEASE_PHASE:
#   whole   a release inside a caller's transaction (``release-owned`` among them), or with
#           HSTACK_WORKTREE_DETACH_REMOVAL=0, whose deletion in place must not meet a time bound: everything under the
#           mutex, as before.
#   survey  the unlocked parent. It runs the SAME parsing, match, ownership and work guards as before, and a refusal
#           ends it there. It removes nothing: where the release would remove or quarantine, it runs ``release-locked``
#           under the mutex, for at most RELEASE_HOLD_BOUND_SECONDS once the mutex is held.
#   locked  that child. It matches the slot, proves ownership and reads the tracked, staged and nested-repository
#           state again, and refuses, naming the difference, when the slot's path, token, HEAD or branch is not the one
#           the survey read. Two answers of the survey are taken over, never asked again under the mutex:
#           * whether HEAD is published. It is an answer about ONE commit, and it is used only while HEAD is that
#             commit, so a commit made while the release waited refuses. No network and no comparison with main.
#           * the tree's private size, for the event log.
#           Untracked files are dropped by a release, as before. They are listed here and only here, so the note that
#           counts and names them covers a file made while the release waited.
#
# ``release-locked`` takes those answers only from the process that started its mutex helper, as the locked child of a
# claim does (worktree-claim-exhausted.sh); without them it refuses. That proves who started it, not that the answers
# are true: a caller that forges them has already proven it owns the slot, and could as well pass ``--destroy``.
#
# A slot whose ``worktree_path`` is lost (``release --force`` only) keeps its recovery under the mutex, its publication
# probe included: without the path the survey has no tree to judge.
RELEASE_PHASE=whole
RELEASE_ARGV=()
# What the survey read, and its answer: published, unpublished, or unjudged (it stopped at an earlier guard).
RELEASE_SURVEY_PATH="" RELEASE_SURVEY_TOKEN="" RELEASE_SURVEY_HEAD="" RELEASE_SURVEY_BRANCH=""
RELEASE_SURVEY_ANSWER=unjudged RELEASE_SURVEY_PRIVATE=""
release_hold_bound_env_var_name="${repo_env_prefix:-HSTACK}_WORKTREE_RELEASE_HOLD_BOUND_SECONDS"
# UNVALIDATED: 300 s, the bound of a claim's and of clean's locked step.
RELEASE_HOLD_BOUND_SECONDS="${!release_hold_bound_env_var_name:-${HSTACK_WORKTREE_RELEASE_HOLD_BOUND_SECONDS:-300}}"

if [[ -n "${HSTACK_WORKTREE_MUTATION_FD+x}" && -n "${HSTACK_WORKTREE_RELEASE_PARENT_PID:-}" \
      && "${HSTACK_WORKTREE_RELEASE_PARENT_PID}" == "${HSTACK_WORKTREE_MUTATION_CALLER_PID:-}" ]]; then
  RELEASE_PHASE=locked
  RELEASE_SURVEY_PATH="${HSTACK_WORKTREE_RELEASE_PATH:-}" RELEASE_SURVEY_TOKEN="${HSTACK_WORKTREE_RELEASE_TOKEN:-}"
  RELEASE_SURVEY_HEAD="${HSTACK_WORKTREE_RELEASE_HEAD:-}" RELEASE_SURVEY_BRANCH="${HSTACK_WORKTREE_RELEASE_BRANCH:-}"
  RELEASE_SURVEY_ANSWER="${HSTACK_WORKTREE_RELEASE_ANSWER:-unjudged}"
  RELEASE_SURVEY_PRIVATE="${HSTACK_WORKTREE_RELEASE_PRIVATE:-}"
fi
unset HSTACK_WORKTREE_RELEASE_PARENT_PID HSTACK_WORKTREE_RELEASE_PATH HSTACK_WORKTREE_RELEASE_TOKEN \
  HSTACK_WORKTREE_RELEASE_HEAD HSTACK_WORKTREE_RELEASE_BRANCH HSTACK_WORKTREE_RELEASE_ANSWER \
  HSTACK_WORKTREE_RELEASE_PRIVATE

# 0, having switched this process to the survey, for a top-level ``release``; 1 for everything else.
_release_starts_unlocked() {
  [[ "${1:-}" == release && "${HSTACK_WORKTREE_DETACH_REMOVAL:-1}" != 0 ]] || return 1
  [[ -z "${HSTACK_WORKTREE_MUTATION_FD+x}" && -z "${HSTACK_WORKTREE_MUTATION_PID+x}" ]] || return 1
  RELEASE_PHASE=survey RELEASE_ARGV=("${@:2}")
}

# ``release-locked <the release's own arguments>``: internal, always under the mutex.
cmd_release_locked() {
  if [[ "$RELEASE_PHASE" != locked ]]; then
    echo "ERROR: worktree-claim: release-locked is the internal step of a release that already made its checks; run 'release' instead. Nothing was released." >&2
    return 1
  fi
  cmd_release "$@"
}

# Read what the survey and the locked step must agree on into the caller's now_token, now_head and now_branch. A read
# that fails is a value of its own ("unreadable"), so it differs from any real one.
_release_read_facts() {
  local rc=0
  now_head=absent now_branch=absent
  _read_lock_field now_token "$slot_dir/token" || now_token=unreadable
  [[ -n "$wt_path" && -d "$wt_path" ]] || return 0
  now_head="$(git -C "$wt_path" rev-parse --verify --quiet HEAD)" || now_head=unreadable
  now_branch="$(git -C "$wt_path" symbolic-ref --quiet HEAD)" || rc=$?
  case "$rc" in 0) ;; 1) now_branch=detached ;; *) now_branch=unreadable ;; esac
}

# In _release_matched_slot's scope, before the work guards. survey: record the facts, so a change made while the guards
# run is seen too. locked: refuse when one of them is not what the survey read.
_release_compare_facts() {
  local now_token="" now_head="" now_branch="" changed=""
  [[ "$RELEASE_PHASE" != whole ]] || return 0
  _release_read_facts
  # Two failed reads are equal and prove nothing. --destroy judges no commit, so it still wipes a broken worktree.
  if (( destroy == 0 )) && [[ -e "$wt_path/.git" && ( "$now_head" == unreadable || "$now_branch" == unreadable ) ]]; then
    echo "ERROR: release: the HEAD ($now_head) or the branch ($now_branch) of slot '$sname' ('$wt_path') cannot be read, so a commit made meanwhile could not be seen; nothing was removed." >&2
    __r__release_matched_slot=1
    return 0
  fi
  if [[ "$RELEASE_PHASE" == survey ]]; then
    RELEASE_SURVEY_PATH="$wt_path" RELEASE_SURVEY_TOKEN="$now_token"
    RELEASE_SURVEY_HEAD="$now_head" RELEASE_SURVEY_BRANCH="$now_branch"
    return 0
  fi
  [[ "$wt_path" == "$RELEASE_SURVEY_PATH" ]] || changed+=" its worktree path was '$RELEASE_SURVEY_PATH' and is '$wt_path';"
  [[ "$now_token" == "$RELEASE_SURVEY_TOKEN" ]] || changed+=" its claim token changed (another claim took the slot);"
  [[ "$now_head" == "$RELEASE_SURVEY_HEAD" ]] || changed+=" HEAD was $RELEASE_SURVEY_HEAD and is $now_head;"
  [[ "$now_branch" == "$RELEASE_SURVEY_BRANCH" ]] || changed+=" the branch was $RELEASE_SURVEY_BRANCH and is $now_branch;"
  [[ -n "$changed" ]] || return 0
  echo "ERROR: release: slot '$sname' ('$wt_path') changed while this release waited for the host mutex:${changed} nothing was removed. Run the release again to check it as it is now." >&2
  __r__release_matched_slot=1
}

# locked, in _release_check_unpublished_commits's place: the survey's answer about the HEAD just compared.
_release_apply_survey_answer() {
  case "$RELEASE_SURVEY_ANSWER" in
    published) ;;
    unpublished) _release_quarantine "unpublished commits" release_refused_unpublished_commits ;;
    *)
      echo "ERROR: release: the checks made before the host mutex stopped at local changes in '$wt_path' that are gone now, so whether its commits are published was never read. Nothing was removed; run the release again." >&2
      __r__release_matched_slot=1
      ;;
  esac
}

# Say what a release drops: how many untracked or ignored paths (one per line in <paths>), and the first five.
_release_note_dropped_files() {
  local path names="" count=0
  while IFS= read -r path; do
    count=$((count + 1))
    (( count > 5 )) || names+="${names:+, }$path"
  done <<<"$1"
  (( count <= 5 )) || names+=", ..."
  echo "NOTE: release is dropping untracked-only files in '$wt_path' (tracked/staged diff and unpublished-commit checks are clean): $count path(s): $names" >&2
}

# --force / --quarantine-on-refusal: move the worktree to the incidents sidecar instead of refusing over <what>. The
# survey moves nothing: the locked step reads the tree again and quarantines it.
_release_quarantine() {
  local what="$1" reason="$2"
  if [[ "$RELEASE_PHASE" == survey ]]; then
    [[ "$reason" != release_refused_unpublished_commits ]] || RELEASE_SURVEY_ANSWER=unpublished
    _release_run_locked
    return 0
  fi
  echo "NOTE: release would refuse on ${what} in '$wt_path'; quarantining to incidents sidecar (operator recovery via 'incidents' subcommand)." >&2
  if _migrate_slot_to_incident "$slot_dir" "$wt_path" "$reason" "$wt_path"; then
    __r__release_matched_slot=0
    return 0
  fi
  echo "ERROR: quarantine-on-refusal migration failed for '$wt_path'; original lock preserved." >&2
  __r__release_matched_slot=1
}

# ``release --force`` of a slot whose worktree_path cannot be read. 0 when the phase settles it: the survey leaves the
# whole recovery to the locked step, and the locked step refuses when the survey could still read the path. 1: recover.
_release_settles_lost_metadata() {
  case "$RELEASE_PHASE" in
    survey)
      _read_lock_field RELEASE_SURVEY_TOKEN "$slot_dir/token" || RELEASE_SURVEY_TOKEN=unreadable  # for a stop's message
      _release_run_locked
      ;;
    locked)
      [[ -n "$RELEASE_SURVEY_PATH" ]] || return 1
      echo "ERROR: release: the worktree_path of slot '$sname' was '$RELEASE_SURVEY_PATH' before this release waited for the host mutex and cannot be read now; nothing was removed. Run the release again to check it as it is now." >&2
      __r__release_matched_slot=1
      ;;
    *) return 1 ;;
  esac
}

# survey, once every guard passed: measure the tree the release removes, then remove it under the mutex.
_release_hand_over() {
  [[ "$RELEASE_PHASE" == survey ]] || return 0
  RELEASE_SURVEY_ANSWER=published
  RELEASE_SURVEY_PRIVATE="$(_wc_event_measure "$wt_path")"
  _release_run_locked
}

# survey: run ``release-locked`` under the mutex and take its status as the release's.
_release_run_locked() {
  local rc=0
  if [[ ! "$RELEASE_HOLD_BOUND_SECONDS" =~ ^[1-9][0-9]{0,5}$ ]]; then
    echo "ERROR: release: ${release_hold_bound_env_var_name} (or HSTACK_WORKTREE_RELEASE_HOLD_BOUND_SECONDS) must be a whole number of seconds from 1 to 999999; got '${RELEASE_HOLD_BOUND_SECONDS}'. Nothing was released." >&2
    __r__release_matched_slot=1
    return 0
  fi
  HSTACK_WORKTREE_RELEASE_PARENT_PID="$$" HSTACK_WORKTREE_RELEASE_PATH="$RELEASE_SURVEY_PATH" \
    HSTACK_WORKTREE_RELEASE_TOKEN="$RELEASE_SURVEY_TOKEN" HSTACK_WORKTREE_RELEASE_HEAD="$RELEASE_SURVEY_HEAD" \
    HSTACK_WORKTREE_RELEASE_BRANCH="$RELEASE_SURVEY_BRANCH" HSTACK_WORKTREE_RELEASE_ANSWER="$RELEASE_SURVEY_ANSWER" \
    HSTACK_WORKTREE_RELEASE_PRIVATE="$RELEASE_SURVEY_PRIVATE" \
    python3 "$_wc_dir/worktree_mutation_lock.py" --exec-bounded "$RELEASE_HOLD_BOUND_SECONDS" \
    "$BASH" "$_wc_entry" release-locked ${RELEASE_ARGV[@]+"${RELEASE_ARGV[@]}"} || rc=$?
  [[ "$rc" -ne 124 ]] || _release_report_stopped
  __r__release_matched_slot="$rc"
}

# The locked step was stopped at its bound: say so, and whether the slot is still this claim's. The slot lock goes last,
# so a step stopped after that has released the slot, and another claim may hold it by now.
_release_report_stopped() {
  local token="" state="The slot keeps its lock '$slot_dir', so nobody else can claim it; run the release again to finish it."
  if [[ ! -e "$slot_dir" ]]; then
    state="The slot's lock '$slot_dir' is gone, so the slot was released."
  elif [[ -z "$RELEASE_SURVEY_TOKEN" || "$RELEASE_SURVEY_TOKEN" == unreadable ]] \
    || ! _read_lock_field token "$slot_dir/token" || [[ -z "$token" ]]; then  # an empty token proves no owner
    state="The slot's lock '$slot_dir' is still there, but whose claim it holds could not be read: check it with 'status' before you release it again."
  elif [[ "$token" != "$RELEASE_SURVEY_TOKEN" ]]; then
    state="The slot's lock '$slot_dir' holds another claim by now: this one was released."
  fi
  echo "ERROR: release: the locked step for slot '$sname' held the host mutex past ${release_hold_bound_env_var_name}=${RELEASE_HOLD_BOUND_SECONDS} s and was stopped. $state" >&2
}
