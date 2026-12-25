#!/usr/bin/env bash
# Reclamation for ``gc-merged-pr-worktrees.sh``: UNREGISTER the worktree with
# ``git worktree remove`` and leave every decision about deleting files to git.
#
# THIS COLLECTOR DELETES NOTHING ITSELF. There is no unlink walk, no ``rmdir``
# pass and no fallback that reaches for one when git declines. Two facts settled
# that, and neither is a timing window a re-check can close:
#
#   * An mtime is not a sound change signal. A rename can give a file an older
#     timestamp than the moment it was written, so a MODIFIED path can present
#     as untouched to any comparison this shell can make.
#   * An unlink walk follows symlinked INTERMEDIATE directories. A delete can
#     therefore leave the worktree entirely and remove a path this collector
#     never enumerated, which no per-path check inside the enumeration can see.
#
# Both were wrong premises rather than narrow races, so the destructive path is
# gone rather than guarded. What is left is a single per-path call to
# ``git worktree remove``:
#
#   * git performs its OWN clean-worktree check immediately before its OWN
#     delete, instead of acting on something this script observed earlier;
#   * ``--force`` is deliberately never passed, so git REFUSES a worktree that
#     is locked, that has modified tracked files or that holds untracked
#     content, and that refusal is honoured rather than escalated. That check is
#     an ordinary ``git status`` inside git, so it obeys
#     ``status.showUntrackedFiles``; the removal therefore forces that setting
#     to ``all``, without which a worktree configured with ``no`` has its
#     untracked work deleted in silence;
#   * it is scoped to the ONE path it is given. ``git worktree prune`` has no
#     such scope at any expiry -- it unregisters EVERY unlocked registration
#     whose directory is currently missing, including a worktree on a volume
#     that merely happens to be unmounted -- so prune is not used here at all.
#
# The cost is paid in disk rather than in data: when git declines, the refusal is
# counted and named. A collector that reclaimed nothing is therefore visibly
# different from one that had nothing to reclaim. A non-zero exit is NOT taken as
# git word that nothing was deleted -- git unregisters the worktree even when
# deleting its files failed -- so the checkout is re-read afterwards and only an
# outcome that was OBSERVED to be unchanged is reported as untouched.
#
# WHAT IS NOT PROMISED, stated plainly rather than implied away. git own
# clean-worktree check and git own delete are two steps inside git, not one
# atomic act. A file created after that check has passed, while the delete is
# still walking the tree, is deleted by git along with the worktree. Nothing
# here closes that window and nothing here claims to: no check-then-delete is
# atomic, so a further re-check would only move the window rather than remove
# it, and this collector schedules none of the processes writing into these
# checkouts. Quarantining the candidate with ``git worktree move`` first was
# evaluated and rejected: ``move`` does NOT apply a clean-worktree check, so a
# subsequently REFUSED removal would leave a dirty worktree relocated instead of
# untouched -- breaking the one promise that is real -- while a writer holding an
# inherited descriptor follows the rename into the quarantine path anyway.
#
# What IS guaranteed, and what the tests assert: no deletion originates in this
# code; the only removal is one per-path ``git worktree remove`` with no
# ``--force`` and no prune; a refusal is honoured, reported and never escalated;
# and a removal that cannot be CONFIRMED is reported as its own outcome rather
# than as either of the other two.
#
# Contract for the caller: ``gc_sweep_lib.sh`` is already sourced (``warn``,
# ``scratch_file``) and ``REAP_IGNORED`` is set. ``reclaim_worktree`` sets
# ``GC_RECLAIM_STATE`` to one of three values and ``GC_RECLAIM_DETAIL`` to the
# reason whenever the state is not ``removed``:
#
#   * ``removed``     -- git removed it AND the registration is confirmed gone.
#   * ``refused``     -- git DECLINED and the checkout was re-read afterwards:
#                        still registered, still present, tracked files all
#                        still there; or the removal was NOT ATTEMPTED, because
#                        the registration could not be read right before it.
#                        Nothing was deleted.
#   * ``unverified``  -- the outcome could not be confirmed either way. Covers a
#                        SUCCESS whose unregistration could not be verified AND
#                        a FAILURE that had already unregistered or already
#                        deleted part of the checkout. Neither a reclaim to
#                        count nor a worktree to describe as left in place.

GC_RECLAIM_STATE=""
GC_RECLAIM_DETAIL=""

# porcelain_status prints status output and returns 1 when the answer cannot be
# TRUSTED. dirty_reason prints a keep REASON and returns 0 when the worktree
# holds content that must not be handed to a removal; it returns 1 when the
# worktree is safe to consider. Reading the state is itself a decision input, so
# a git failure is its own reason rather than an empty (== clean) answer.
#
# ``--untracked-files=all`` is forced rather than left to configuration, and it
# is the difference between a probe and a guess. ``status.showUntrackedFiles=no``
# in a worktree config makes plain ``git status --porcelain`` print NOTHING for
# ordinary untracked work, so the probe reports a clean worktree while unpushed
# files sit in it. Reproduced against git 2.50.1: a worktree carrying an
# untracked file, with that config set, answers empty here AND is deleted
# without complaint by ``git worktree remove``, because git own internal
# clean-worktree check runs an ordinary ``git status`` that reads the SAME
# configuration. The command line wins over config, so forcing the mode here
# restores the observation; ``run_worktree_remove`` forces it for git own check
# too, so the two agree.
#
# A diagnostic on stderr with exit 0 is likewise not trusted. git reports an
# unreadable directory, a broken index extension or an inaccessible attributes
# file as a WARNING and still exits 0 having examined less of the worktree than
# it was asked to, which is a partial answer being read as a complete one.
porcelain_status() {
  local path="$1" out rc=0 errfile err
  shift
  errfile="$(scratch_file)"
  # GIT_OPTIONAL_LOCKS=0: the sweep's own status must not rewrite the index, which the reap grace reads as activity.
  out="$(GIT_OPTIONAL_LOCKS=0 git -C "$path" status --porcelain --untracked-files=all "$@" 2>"$errfile")" || rc=$?
  err="$(tr '\n' ' ' <"$errfile")"
  rm -f "$errfile"
  if [ "$rc" -ne 0 ]; then
    warn status-unreadable "$path" "git status --untracked-files=all $* failed (rc=$rc): $err"
    return 1
  fi
  if [ -n "$err" ]; then
    warn status-unreadable "$path" \
      "git status --untracked-files=all $* exited 0 but reported a problem, so it examined less than it was asked to and its answer is not evidence of a clean worktree: $err"
    return 1
  fi
  printf '%s' "$out"
  return 0
}

# The IGNORED half of this is the one keep reason git does not enforce on its
# own: ``git worktree remove`` deletes git-ignored content without complaint, so
# a local .env or a scratch database is protected here or nowhere. The dirty
# half is belt and braces -- git refuses those too -- and it earns its place by
# turning a late-appearing file into an ordinary clean KEEP instead of a
# refusal an operator has to read.
dirty_reason() {
  local path="$1" out
  out="$(porcelain_status "$path")" || { printf 'status-unreadable'; return 0; }
  if [ -n "$out" ]; then
    printf 'dirty'
    return 0
  fi
  [ "$REAP_IGNORED" -eq 1 ] && return 1
  out="$(porcelain_status "$path" --ignored)" || { printf 'status-unreadable'; return 0; }
  [ -n "$out" ] || return 1
  printf 'ignored-files'
  return 0
}

# Asks git to remove ONE registered worktree. Prints git own diagnostic on
# stdout and returns git exit status. No ``--force``: see the header for why a
# refusal is the outcome this collector wants rather than an obstacle.
#
# ``-c status.showUntrackedFiles=all`` is what makes git own refusal cover
# untracked work at all. git checks cleanliness by running an ordinary
# ``git status`` in the worktree, which obeys ``status.showUntrackedFiles``; with
# that set to ``no`` in the worktree config, git sees no untracked files and
# deletes them silently -- measured against git 2.50.1, an untracked file was
# destroyed by a plain ``git worktree remove`` and SURVIVED, with git refusing,
# once this override was passed. ``git -c`` reaches the check because git
# exports it to the child process it spawns.
run_worktree_remove() {
  local root="$1" path="$2" rc=0 errfile force=""
  errfile="$(scratch_file)"
  # An after-merge removal (gc_worktree_aftermerge.sh) must not be stopped by untracked leftovers, so it passes ONE
  # --force; git still refuses a LOCKED worktree under it, and the tracked-clean check ran just before.
  [ "${AFTER_MERGE_FORCE:-0}" -ne 1 ] || force="--force"
  git -c status.showUntrackedFiles=all -C "$root" worktree remove ${force:+"$force"} "$path" 2>"$errfile" || rc=$?
  tr '\n' ' ' <"$errfile"
  rm -f "$errfile"
  return "$rc"
}

# 0 = git no longer lists <path> as a worktree, 1 = it still does, 2 = the
# lookup could not be PERFORMED (the reason is printed). UNREADABLE is its own
# answer: a removal nothing could confirm is never counted as one, because a
# registration left behind keeps both the path and its branch unusable -- ``git
# worktree add`` refuses each of them -- while the sweep would report the
# reclaim as complete.
#
# Every one of the three steps below can fail without saying so unless it is
# read, so each is read separately rather than folded into the answer:
#
#   * git may fail to produce a listing at all;
#   * the captured listing may be absent or EMPTY. git always lists at least the
#     primary checkout, so an empty capture means the search would run over no
#     data whatsoever, and not-found-in-nothing is the loudest possible
#     could-not-verify rather than a confirmation;
#   * grep answers no-match with exit 1 and reports an OPERATIONAL failure --
#     unreadable input, a broken pipe, no usable grep -- with exit 2 or more.
#     Collapsing those two into one branch made an unrunnable search assert the
#     registration was gone. The exit status is therefore dispatched
#     explicitly, and grep own stderr is captured rather than discarded: a
#     ``2>/dev/null`` here would delete the only evidence of the failure.
# Capture `git worktree list --porcelain` for $1 into $2 (stderr in $3). On a
# failed or empty read: print why, remove both files, and return 2.
_capture_worktree_listing() {
  local root="$1" listfile="$2" errfile="$3" rc=0
  git -C "$root" worktree list --porcelain >"$listfile" 2>"$errfile" || rc=$?
  if [ "$rc" -ne 0 ]; then
    printf 'the worktree list could not be re-read (rc=%s): %s' \
      "$rc" "$(tr '\n' ' ' <"$errfile")"
    rm -f "$listfile" "$errfile"
    return 2
  fi
  if [ ! -s "$listfile" ]; then
    printf 'git reported success but the worktree listing captured in %s is absent or empty, so the registration could not be looked up at all' \
      "$listfile"
    rm -f "$listfile" "$errfile"
    return 2
  fi
}

unregistered_state() {
  local root="$1" path="$2" listfile errfile rc=0 grc=0
  listfile="$(scratch_file)"
  errfile="$(scratch_file)"
  _capture_worktree_listing "$root" "$listfile" "$errfile" || return 2
  : >"$errfile"
  grep -q -x -F "worktree $path" "$listfile" 2>"$errfile" || grc=$?
  case "$grc" in
    0) rc=1 ;;
    1) rc=0 ;;
    *)
      printf 'the worktree listing %s could not be searched (grep rc=%s), so whether the path is still registered is unknown: %s' \
        "$listfile" "$grc" "$(tr '\n' ' ' <"$errfile")"
      rm -f "$listfile" "$errfile"
      return 2
      ;;
  esac
  rm -f "$listfile" "$errfile"
  return "$rc"
}

# 0 when the porcelain output records a tracked path as DELETED. A worktree only
# reaches a removal after being observed CLEAN, so a deletion showing up in it
# afterwards is evidence that a deletion already happened rather than ordinary
# concurrent editing.
status_shows_deletion() {
  local line xy found=1
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    xy="${line:0:2}"
    case "$xy" in
      D?|?D) found=0 ;;
    esac
  done <<EOF
$1
EOF
  return "$found"
}

# "<registration> <directory> <cause>": 0/1/2 as ``unregistered_state``, 0/1 for
# "the directory is there", and the REASON the lookup could not be performed when
# the first field is 2. Taken BEFORE the removal is attempted, because a failure
# can only be called harmless by COMPARING the checkout with how it was, and
# after the fact there is nothing left to compare against.
#
# The cause travels WITH the observation rather than being discarded. An outcome
# reported as unknown with no reason is not actionable: the operator cannot tell
# an unreadable git directory from a broken grep, and both are things they would
# fix differently.
observe_worktree() {
  local root="$1" path="$2" reg=0 cause
  cause="$(unregistered_state "$root" "$path")" || reg=$?
  printf '%s %s %s' "$reg" "$([ -d "$path" ] && printf 0 || printf 1)" "$cause"
}

# The half of an observation that is COMPARABLE: the two state flags, without the
# free-text cause. Comparing whole observations would read two different phrasings
# of the same unknown as a change in the checkout.
observation_flags() {
  local obs="$1"
  printf '%s %s' "${obs%% *}" "$(printf '%s' "${obs#* }" | cut -d' ' -f1)"
}

# Names WHICH observation could not be made and why, so an "unknown outcome" says
# what to go and look at.
observation_cause() {
  local pre="$1" post="$2" cause=""
  if [ "${pre%% *}" -eq 2 ]; then
    cause="before the attempt: $(printf '%s' "$pre" | cut -d' ' -f3-)"
  fi
  if [ "${post%% *}" -eq 2 ]; then
    cause="${cause:+$cause; }after the attempt: $(printf '%s' "$post" | cut -d' ' -f3-)"
  fi
  printf '%s' "$cause"
}
# Classifies a NON-ZERO ``git worktree remove`` by OBSERVING what happened,
# because the exit status alone does not say. git does not stop at its first
# error: when deleting the working tree fails it records the failure and STILL
# unregisters the worktree. Measured against git 2.50.1 with one undeletable
# subdirectory: rc=255, every other file AND the administrative registration
# gone -- reported by the previous shape as "the directory was left exactly as
# it was". Only a checkout whose registration and directory are as they were
# BEFORE the attempt, and whose tracked files are all still present, is
# described as untouched; every other answer, including one that could not be
# established, is ``unverified``.
removal_failure_state() {
  local root="$1" path="$2" rc="$3" git_msg="$4" pre="$5"
  local post pre_flags post_flags status_out why=""
  local prefix="git worktree remove failed (rc=$rc: $git_msg)"
  GC_RECLAIM_STATE="unverified"
  post="$(observe_worktree "$root" "$path")"
  pre_flags="$(observation_flags "$pre")"
  post_flags="$(observation_flags "$post")"
  if [ "${pre%% *}" -eq 2 ] || [ "${post%% *}" -eq 2 ]; then
    why="$prefix and whether it had already deleted anything could not be established -- $(observation_cause "$pre" "$post")"
  elif [ "$post_flags" != "$pre_flags" ]; then
    why="$prefix but the checkout CHANGED (registered/present was '$pre_flags', is now '$post_flags'), so git got past its own check and this checkout may be partly or wholly deleted"
  else
    unchanged_removal_failure_why "$path" "$rc" "$git_msg" "$prefix" "$post_flags"
  fi
  GC_RECLAIM_DETAIL="$why"
  return 0
}

# removal_failure_state's verdict once the checkout's flags are unchanged: sets the caller's
# `why` (dynamic scope) and GC_RECLAIM_STATE=refused when nothing was deleted.
unchanged_removal_failure_why() {
  local path="$1" rc="$2" git_msg="$3" prefix="$4" post_flags="$5" status_out
  if [ "${post_flags#* }" -eq 1 ]; then
    GC_RECLAIM_STATE="refused"
    why="git worktree remove declined it (rc=$rc) and there was no directory there either before or after, so nothing was deleted: $git_msg"
  elif ! status_out="$(porcelain_status "$path")"; then
    why="$prefix and the directory could not be re-read afterwards, so whether anything was deleted is unknown"
  elif status_shows_deletion "$status_out"; then
    why="$prefix and the directory now reports DELETED tracked files, so git had already begun deleting it"
  else
    GC_RECLAIM_STATE="refused"
    why="git worktree remove declined it (rc=$rc); afterwards the registration, the directory and its tracked files were all re-read and none had changed, so nothing was deleted: $git_msg"
  fi
}

# 0 when <pre>, the observation made right before <act> (a move or a delete), could not read the registration:
# <act> is then not attempted and the state is ``refused``. Going on would act on a worktree nobody could read,
# with nothing left to compare its outcome against (hstack#7502).
gc_removal_not_attempted() {
  local pre="$1" act="$2"
  [ "${pre%% *}" -eq 2 ] || return 1
  GC_RECLAIM_STATE=refused
  GC_RECLAIM_DETAIL="$act was not attempted, so nothing was moved or deleted: whether git still registers the worktree could not be read right before it: $(printf '%s' "$pre" | cut -d' ' -f3-)"
}

# Sets GC_RECLAIM_STATE and GC_RECLAIM_DETAIL per the three-state contract in
# the header. Always returns 0: neither a refusal nor an unverifiable removal is
# an error of this collector, and neither aborts the sweep.
#
# The split between ``refused`` and ``unverified`` is load-bearing rather than
# cosmetic, and NEITHER side of it is taken from the exit status alone. A
# success whose unregistration cannot be confirmed is not a reclaim to count,
# and a failure is not a promise that nothing was deleted -- both are established
# by re-reading the checkout afterwards.
reclaim_worktree() {
  local root="$1" path="$2" out rc=0 state=0 pre
  GC_RECLAIM_STATE="refused"
  GC_RECLAIM_DETAIL=""
  pre="$(observe_worktree "$root" "$path")"
  gc_removal_not_attempted "$pre" "git worktree remove" && return 0
  out="$(run_worktree_remove "$root" "$path")" || rc=$?
  if [ "$rc" -ne 0 ]; then
    removal_failure_state "$root" "$path" "$rc" "$out" "$pre"
    return 0
  fi
  GC_RECLAIM_STATE="unverified"
  out="$(unregistered_state "$root" "$path")" || state=$?
  if [ "$state" -eq 2 ]; then
    GC_RECLAIM_DETAIL="git worktree remove reported success but the removal could not be confirmed either way: $out"
    return 0
  fi
  if [ "$state" -eq 1 ]; then
    GC_RECLAIM_DETAIL="git worktree remove reported success but the path is STILL registered, so neither it nor its branch can be reused"
    return 0
  fi
  GC_RECLAIM_STATE="removed"
  return 0
}
