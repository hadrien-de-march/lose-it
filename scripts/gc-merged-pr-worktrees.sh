#!/usr/bin/env bash
# Reap git worktrees whose PR is already MERGED or CLOSED.
#
# The gap this fills: the existing collectors reap docker stacks, worktree
# LOCKS, ``.incidents/`` archives, scheduler artifacts and stale test DBs --
# but nothing reaps the worktree CHECKOUTS themselves. Agent fleets create one
# worktree per PR and never remove them, so the pool grows without bound.
# Measured 2026-07-28 on the shared host: 284 worktrees in one repo, of which
# 145 belonged to already-merged PRs, and 109 in another with 53 merged. The
# host was at 100% capacity (3.2 GiB free of 926 GiB).
#
# Usage:
#   gc-merged-pr-worktrees.sh [--apply] [--repo-root PATH] [--slug OWNER/NAME]
#                             [--reap-merged-commits] [--reap-ignored]
#                             [--json] [--quiet] [--keep-marker-stale-days N]
#                             [--free-after-merge-hours N] [--after-merge-markers GLOBS] [--keep-marker-expire-days N]
#                             [--deadline-epoch E] [--rotation-state FILE]
#
# A BRANCH NAME IS NOT AN IDENTITY. ``gh pr list --head <branch>`` keeps
# answering MERGED for a branch forever, so a branch REUSED for new local work
# still returns its historical merged PR -- and the new, unpushed commit would
# be deleted on the authority of a PR that never contained it. Every removal is
# therefore tied to the COMMIT checked out in the worktree: the PR verdict
# authorises removal only when that commit WAS the PR head, or (MERGED only) is
# already contained in the base branch. Anything else is KEPT. A branch whose NAME has no PR is looked up by its
# checked-out COMMIT under that rule, head equality only (``gc_worktree_verdict-commit.sh``, issue #4476).
#
# ``--reap-merged-commits`` additionally reaps worktrees that have NO PR to
# query -- detached HEADs and branches that were never opened as a PR -- but
# ONLY when their HEAD commit is provably already contained in the remote
# default branch (``git merge-base --is-ancestor``). That test is conservative
# in the right direction: a SQUASH-merged branch tip is NOT an ancestor of the
# base, so it is kept rather than reaped. Measured 2026-07-28: 63 detached
# worktrees in one repo held 20.3 GB.
#
# ``--reap-ignored`` opts into removing worktrees whose only extra content is
# git-IGNORED. By default such a worktree is KEPT: plain ``git status`` does not
# see ignored paths, so a local ``.env``, a scratch database or an un-mirrored
# artifact would otherwise be discarded with no record that it ever existed.
# Ignored content is reported per path and counted, so the operator can read the
# dry run and opt in deliberately.
#
# THIS COLLECTOR DELETES NOTHING ITSELF. A worktree is reclaimed by moving it
# to a tombstone (``git worktree move``) and UNREGISTERING that -- ``git worktree
# remove``, one path at a time, never ``prune``, ``--force`` only for an authorised
# --free-after-merge-hours disposal and for a tombstone a stopped removal left with
# only deleted tracked files (gc_worktree_tombstone.sh) -- and every decision about deleting files
# belongs to git, which refuses a worktree that is locked, that has modified
# tracked files or that holds untracked content -- the last only because the
# removal forces ``status.showUntrackedFiles=all``, which a worktree config can
# otherwise switch OFF. A refusal is REPORTED, never escalated, and the checkout
# is RE-READ afterwards rather than assumed intact: git unregisters a worktree
# even when deleting its files failed. git own check and git own delete are also
# two steps rather than one atomic act, so a file created between them is still
# deleted BY GIT; that residual window is NOT closed here and is not claimed to
# be. ``gc_worktree_reclaim.sh`` holds the mechanism and the full argument.
#
# THREE counts are surfaced, always: reclaimed, refused (git declined AND the
# checkout was re-read afterwards and found unchanged) and unverified (the
# outcome could not be confirmed either way -- a success whose unregistration
# was not verifiable, or a failure that had already deleted part of it).
#
# An operator LOCK (``git worktree lock``) is honoured before any other verdict
# is computed, reason included in the report: it is the one mechanism git gives
# a human to say "not this one", so it outranks every automatic conclusion here.
# A lock applied LATE -- while the sweep was querying PRs or measuring sizes --
# is caught by git itself, which refuses a locked worktree even under
# ``--force``, so the veto is enforced at the removal rather than by a snapshot.
#
# ``--free-after-merge-hours N`` frees a worktree once its PR has been MERGED or CLOSED for N hours (the hourly
# reclaim passes 1, operator 2026-11-14): untracked leftovers and keep markers (``--after-merge-markers``, a glob
# list, default ``.*-keep``) no longer protect it past that point, a tracked change, a live process or a branch
# checked out elsewhere still do, and an unreadable PR state keeps it. See ``gc_worktree_aftermerge.sh``.
# A tree ACTIVE within ``worktrees.reap_grace_minutes`` (default 30) is kept, on both paths: gc_worktree_activity.sh.
#
# An EMPTY keep marker (no ``until=`` and no ``pr=``) EXPIRES after ``--keep-marker-expire-days`` (default 14,
# operator 2026-11-17): every other test still decides. To keep a tree longer, write ``until=<ISO instant with a
# zone>`` or ``pr=<n>`` into the marker. ``gc_worktree_markers.sh`` holds the rule and its report.
#
# DRY RUN BY DEFAULT. ``--apply`` is required to remove anything, because this
# deletes developer working copies and the cost of a false positive (someone
# unpushed work) is far higher than the cost of leaving a stale checkout.
#
# Fail-loud contract: a worktree whose state cannot be READ, a PR whose state
# cannot be QUERIED, an ancestry question that cannot be ANSWERED and a size
# that cannot be MEASURED are never treated as "clean", "no PR", "not merged"
# or "0 MB". They are kept where a decision was needed, named on stderr
# regardless of ``--quiet``, itemised in the ``--json`` ``problems`` array, and
# they make the exit status non-zero -- so a sweep that could not see
# everything can never be mistaken for a complete one.
#
# Repo-agnostic by construction: the slug is derived from ``origin``, the
# worktree list from git itself, and PR state from ``gh``. No repository,
# account, host or pool path is named anywhere in this file, so the SAME
# canonical asset deploys to any consumer unchanged.
#
# LOCKING: the host-wide worktree mutation mutex is taken once per AUTHORISED worktree, around a re-validation
# and the removal, never across the survey and its per-worktree ``gh`` network calls (``gc_worktree_locked.sh``).
# ``--deadline-epoch E`` stops the sweep BETWEEN worktrees once the clock passes E, never inside one
# (``gc_worktree_report.sh``): the worktrees not examined are counted, and the run is not INCOMPLETE for them.
# READS: one read runs at most ``worktrees.gc_read_limit_seconds`` (default 120), then is killed; a worktree with a
# cut read is kept and counted as not judged, and the run is INCOMPLETE (``gc_worktree_read_bound.sh``).
#
# With --rotation-state FILE, read the supplied versioned path cursor and visit paths in byte order after it.
# An apply sweep saves the last examined candidate atomically. The default continues to use the offset cursor.
#
# Split across files under the fleet file-size cap: this driver, ``gc_worktree_verdict.sh`` (which repository,
# PR and commit: the layer that AUTHORISES a removal), ``gc_worktree_reclaim.sh`` (the layer that PERFORMS one),
# ``gc_worktree_locked.sh`` (where the mutex is held) and ``gc_sweep_lib.sh`` (diagnostics and measurement,
# shared with the CI-checkout collector). All install side by side and are required.
#
# Exit codes: 0 complete sweep, 1 sweep incomplete or an action failed,
#             2 usage error, 3 environment error (not a repo / no gh).

set -euo pipefail

APPLY=0
REAP_COMMITS=0
REAP_IGNORED=0
JSON=0
QUIET=0
REPO_ROOT=""
SLUG=""
freed_kb=0

GC_SWEEP_NAME="gc-merged-pr-worktrees"
_self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The readability test is needed: ``.`` on a MISSING file exits the shell outright, so the ``||`` never runs.
for _dep in gc_sweep_lib.sh gc_worktree_verdict.sh gc_worktree_reclaim.sh gc_worktree_report.sh gc_worktree_locked.sh gc_worktree_tombstone.sh gc_worktree_occupancy.sh gc_worktree_aftermerge.sh gc_worktree_markers.sh gc_worktree_rotation.sh gc_worktree_activity.sh worktree-mutation-lock.sh ci-heartbeat-bound.sh gc_worktree_read_bound.sh; do
  [ -r "${_self_dir}/${_dep}" ] || {
    printf '%s: cannot read the required module %s/%s; it is installed beside this script\n' \
      "$GC_SWEEP_NAME" "$_self_dir" "$_dep" >&2
    exit 3
  }
  # shellcheck source=/dev/null
  . "${_self_dir}/${_dep}" || {
    printf '%s: %s/%s failed while being sourced\n' \
      "$GC_SWEEP_NAME" "$_self_dir" "$_dep" >&2
    exit 3
  }
done
# The mutex is taken per authorised worktree, never for the run: see gc_worktree_locked.sh.
case "${1:-}" in --locked-remove) gc_locked_remove_main "$@" ;; --locked-restore) gc_locked_restore_main "$@" ;; esac
gc_locking_start "$@"

while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --reap-merged-commits) REAP_COMMITS=1 ;;
    --reap-ignored) REAP_IGNORED=1 ;;
    --json) JSON=1 ;;
    --quiet) QUIET=1 ;;
    --keep-marker-stale-days) KEEP_MARKER_STALE_DAYS="${2:?--keep-marker-stale-days needs a value}"; shift ;;
    --keep-marker-expire-days) KEEP_MARKER_EXPIRE_DAYS="${2:?--keep-marker-expire-days needs a value}"; shift ;;
    --free-after-merge-hours) FREE_AFTER_MERGE_HOURS="${2:?--free-after-merge-hours needs a value}"; shift ;;
    --after-merge-markers) AFTER_MERGE_MARKERS="${2:?--after-merge-markers needs a glob list}"; shift ;;
    --repo-root) REPO_ROOT="${2:?--repo-root needs a value}"; shift ;;
    --slug) SLUG="${2:?--slug needs a value}"; shift ;;
    --rotation-state) gc_set_rotation_state "${2:?--rotation-state needs a file path}"; shift ;;
    --deadline-epoch) gc_set_deadline "${2:?--deadline-epoch needs a value}"; shift ;;
    -h|--help) sed -n '2,90p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
  shift
done
marker_knobs_check
[[ "$FREE_AFTER_MERGE_HOURS" =~ ^(0|[1-9][0-9]*)$ ]] || die "--free-after-merge-hours must be a whole number of hours (0 = off)" 2

# Git own diagnostic is KEPT: an unreadable ``.git``, a broken safe.directory ownership check and an absent
# repository all fail here, and one "not inside a git repository" for the three hides the actionable ones.
if [ -z "$REPO_ROOT" ]; then
  _root_rc=0
  _root_err="$(scratch_file)"
  REPO_ROOT="$(git rev-parse --show-toplevel 2>"$_root_err")" || _root_rc=$?
  if [ "$_root_rc" -ne 0 ]; then
    die "no --repo-root given and git rev-parse --show-toplevel failed here (rc=$_root_rc): $(tr '\n' ' ' <"$_root_err")" 3
  fi
  rm -f "$_root_err"
fi
[ -d "$REPO_ROOT" ] || die "repo root does not exist: $REPO_ROOT" 3
type -P gh >/dev/null || die "gh CLI is required to resolve PR state" 3

if [ -z "$SLUG" ]; then
  SLUG="$(derive_slug)" || die "could not derive owner/name from origin; pass --slug" 3
fi

# The MAIN checkout is never a candidate: removing it would destroy the
# repository every other worktree is linked to. Resolved in
# ``gc_worktree_verdict.sh`` -- see there for why ``--show-toplevel`` answers a
# different question and leaves the real main checkout in the candidate list.
# Read from MAIN_CHECKOUT, NOT a command substitution: a primary checkout whose
# path ends in a NEWLINE loses that byte to ``$( )``, stops matching the intact
# candidate, and is then reported reclaimable (#1597).
resolve_main_checkout \
  || die "could not resolve the main checkout of $REPO_ROOT; see the WARN above" 3
PRIMARY="$MAIN_CHECKOUT"
gc_read_bound_start "$PRIMARY"  # first: the read of the grace below runs under its limit too
recent_activity_start "$PRIMARY"

DEFAULT_REF="$(resolve_default_ref)"

removed=0
refused=0
unverified=0
skipped_merged_commit=0
skipped_dirty=0
skipped_ignored=0
skipped_unreadable=0
skipped_open=0
skipped_locked=0
skipped_marker=0
skipped_marker_stale=0
skipped_live=0
skipped_claimed=0
skipped_recent=0
skipped_elsewhere=0
PR_FINISHED_AT=0
skipped_detached=0
skipped_nopr=0
decided_by_commit=0
skipped_unverified=0
undetermined=0
unmeasured=0
query_failed=0
VERDICT=""
PR_STATE=""
PR_HEAD=""
PR_NUMBER=""
LOCK_INFO=""
AUTHORIZED_HEAD=""

# The removal itself -- a fresh re-read of the HEAD commit and of the worktree state under the mutex, a move
# to a tombstone, then ``reclaim_worktree`` of it unlocked -- is gc_worktree_locked.sh and gc_worktree_tombstone.sh.
# The re-read is NOT the guarantee for tracked or untracked content -- git checks that itself, right before its
# own delete. It is what protects git-IGNORED content, which ``git worktree remove`` deletes without complaint,
# and what ties the removal to the commit the PR verdict was about. It does not close git own window, and
# nothing here can. There is deliberately no lock re-read: git refuses to remove a locked worktree even forced.

# The size feeds the REPORT only, so a failed or partial figure decides nothing (it is never coerced to 0). A CUT
# read, of the size or of anything before it, does: that worktree was not judged, so it is not removed.
dispose() {
  local path="$1" branch="$2" state="$3" size_kb=""
  size_kb="$(measure_kb "$path")" || size_kb=""
  [ -n "$size_kb" ] || unmeasured=$((unmeasured + 1))
  if [ -s "$GC_READS_CUT_FILE" ]; then
    note_kept not-judged "$path" "$branch"
    return 0
  fi
  if [ "$APPLY" -eq 0 ]; then
    removed=$((removed + 1))
    add_freed "$size_kb"
    log "WOULD REMOVE $state  $path ($branch, $(size_label "$size_kb"))"
    return 0
  fi
  GC_READ_JUDGING=0 gc_locked_remove "$path" "$branch" "$state" "$size_kb"
}

consider_worktree() {  # called by ``consider`` (gc_worktree_read_bound.sh), which limits its reads
  local path="$1" branch="$2" lock="$3" state reason detached=0
  AUTHORIZED_HEAD=""

  # A tombstone is finished, or named, by gc_resume_tombstones before the survey; any other registration is judged.
  if [ "$path" = "$PRIMARY" ] || gc_is_authorized_tombstone "$path"; then return 0; fi
  # A registered worktree whose directory is not there is NOT a routine skip: the
  # volume may be unmounted, so this sweep cannot see that checkout at all.
  # Reported as a problem, which makes the sweep INCOMPLETE -- under --quiet --json
  # a log line is no surface at all and the run would exit 0 having looked away.
  if [ ! -d "$path" ] && ! claim_is_making "$path" "$lock"; then
    warn worktree-missing "$path" \
      "git has this worktree registered but the directory is not there (an unmounted volume, or a directory moved outside git), so its contents could not be examined and this sweep did not see everything"
    return 0
  fi
  # An operator lock wins before anything is even measured, so a locked worktree
  # costs neither a PR query nor a size measurement. A lock applied AFTER this
  # snapshot is caught by git at the removal itself, which refuses a locked
  # worktree; that refusal is counted and named.
  if [ -n "$lock" ]; then
    LOCK_INFO="$lock"
    note_kept locked "$path" "$branch"
    return 0
  fi
  # Under --free-after-merge-hours a MERGED/CLOSED PR is judged by gc_worktree_aftermerge.sh, whose grace period
  # decides whether a marker still protects; every other state falls through to the verdicts below.
  PR_PRERESOLVED=0
  if [ "$FREE_AFTER_MERGE_HOURS" -gt 0 ] && [ "$branch" != "DETACHED" ] && consider_after_merge "$path" "$branch"; then
    return 0
  fi
  # A keep marker or a live claim vetoes before any PR query; the process probe (lsof +D) waits for a
  # removal verdict (occupancy_dispose, gc_worktree_occupancy.sh); all re-checked under the mutex at removal.
  if reason="$(occupancy_reason "$path" survey)"; then
    note_kept "$reason" "$path" "$branch"
    return 0
  fi
  # Detached HEAD has no branch, so no PR to look up. Defer the decision until
  # after the dirty check so uncommitted work still wins.
  [ "$branch" = "DETACHED" ] && detached=1

  # Uncommitted work is sacred. A pool slot can be reclaimed later; an
  # unpushed fix cannot be recovered once the checkout is gone.
  consider_dirty_then_pr_state "$path" "$branch" "$detached"
}

# Uncommitted work is sacred, and git-IGNORED content is kept too unless the operator passes --reap-ignored
# (#6265: a merged, verified slot must not reap ignored private data on its own).
consider_dirty_then_pr_state() {
  local path="$1" branch="$2" detached="$3" reason
  if reason="$(dirty_reason "$path")"; then
    note_kept "$reason" "$path" "$branch"
    return 0
  fi
  consider_by_pr_state "$path" "$branch" "$detached"
}

# consider's last step: the worktree survived every local check, so its PR decides.
consider_by_pr_state() {
  local path="$1" branch="$2" detached="$3" state
  resolve_pr_state "$detached" "$branch" "$path"
  state="$PR_STATE"
  case "$state" in
    MERGED|CLOSED) authorize_or_keep "$path" "$branch" || return 0 ;;
    OPEN) note_kept open "$path" "$branch"; return 0 ;;
    QUERY_FAILED) note_kept query-failed "$path" "$branch"; return 0 ;;
    *) no_pr_verdict "$path" "$branch" "$detached" || return 0; state="$VERDICT" ;;
  esac
  occupancy_dispose "$path" "$branch" "$state"
}

# The worktree list is materialised BEFORE the sweep and its exit status checked: a process substitution would
# hide a ``git worktree list`` failure as an empty candidate set, i.e. a successful zero-work sweep.
WORKTREE_LIST="$(scratch_file)"
GC_MARKER_PROOF_FILE="$(scratch_file)"
GC_MARKER_REPORT_FILE="$(scratch_file)"
trap 'rm -f "$WORKTREE_LIST" "$GC_PROBLEMS_FILE" "$GC_MARKER_PROOF_FILE" "$GC_MARKER_REPORT_FILE" "$GC_READS_CUT_FILE"' EXIT
# The refusal below names the cause -- git failed, the stream was truncated, or a record could not be WRITTEN (a full
# disk, on the command an operator runs BECAUSE the disk is full); this names the partial list's file and stops.
# Repository-wide git runs from the main checkout: a --repo-root that is a tombstone is removed by the resume (#5446).
[ "$PRIMARY" = BARE ] || REPO_ROOT="$PRIMARY"
gc_resume_tombstones
list_worktrees >"$WORKTREE_LIST" \
  || die "the worktree candidate list for $REPO_ROOT could not be produced completely (partial list left at $WORKTREE_LIST until exit); see the refusal above; refusing to sweep on a partial candidate list" 3
gc_sweep_candidates "$WORKTREE_LIST"

# No prune pass: removing and unregistering are one per-path act, and ``git worktree prune`` cannot be scoped to this run (gc_worktree_reclaim.sh).

# INCOMPLETE is DERIVED from the problems recorder rather than added up from a
# hand-listed set of counters. Every hand-listed set here has so far been found
# to be missing one recorder -- ``default-ref-unreadable`` was the last -- and it
# then emitted a JSON problem next to exit 0, the exact shape this contract
# exists to rule out. Anything WARNED is a problem, and any problem makes the
# sweep incomplete.
incomplete="$(problems_count)"

if [ "$JSON" -eq 1 ]; then
  # ``slug`` is the one free-text field here -- it can come from --slug -- so it
  # goes through json_escape like every ``problems`` field does. A quote or a
  # backslash in it would otherwise emit JSON no consumer can parse.
  printf '{"slug":"%s","applied":%s,"removed":%d,"refused":%d,"unverified":%d,"freed_mb":%d,' \
    "$(json_escape "$SLUG")" "$([ "$APPLY" -eq 1 ] && printf true || printf false)" \
    "$removed" "$refused" "$unverified" "$((freed_kb / 1024))"
  printf '"reaped_on_base":%d,"kept_dirty":%d,"kept_ignored":%d,"kept_unreadable":%d,' \
    "$skipped_merged_commit" "$skipped_dirty" "$skipped_ignored" "$skipped_unreadable"
  printf '"kept_open":%d,"kept_locked":%d,"kept_no_pr":%d,"kept_detached":%d,"query_failed":%d,' \
    "$skipped_open" "$skipped_locked" "$skipped_nopr" "$skipped_detached" "$query_failed"
  printf '"kept_commit_unverified":%d,"undetermined":%d,"unmeasured":%d,' \
    "$skipped_unverified" "$undetermined" "$unmeasured"
  printf '"kept_marker":%d,"kept_live_process":%d,"kept_claimed":%d,' \
    "$skipped_marker" "$skipped_live" "$skipped_claimed"
  printf '"kept_recent":%d,"kept_branch_elsewhere":%d,"decided_by_commit":%d,' \
    "$skipped_recent" "$skipped_elsewhere" "$decided_by_commit"
  marker_report_json; claim_release_json; recent_activity_json; gc_read_bound_json
  gc_cap_json
  gc_rotation_json
  printf '"incomplete":%d,"problems":[%s]}\n' \
    "$incomplete" "$(problems_json)"
else
  log ""
  # ALL THREE outcomes on ONE line, always, including the zeros: "reclaimed 0,
  # refused 7" and "reclaimed 0, refused 0" are very different runs.
  log "$([ "$APPLY" -eq 1 ] && printf 'reclaimed' || printf 'would reclaim') $removed worktree(s), $((freed_kb / 1024)) MB; refused (left in place): $refused; unverified (outcome unconfirmed): $unverified; PR found by commit: $decided_by_commit"
  log "kept: dirty=$skipped_dirty ignored=$skipped_ignored unreadable=$skipped_unreadable open=$skipped_open locked=$skipped_locked no-PR=$skipped_nopr detached=$skipped_detached commit-unverified=$skipped_unverified keep-marker=$skipped_marker keep-marker-stale=$skipped_marker_stale live-process=$skipped_live claimed=$skipped_claimed merged-recently=$skipped_recent branch-elsewhere=$skipped_elsewhere"
  marker_report_log; claim_release_log; recent_activity_log; gc_read_bound_log
  gc_cap_log
  gc_rotation_log
  log "problems: query-failed=$query_failed undetermined=$undetermined unmeasured=$unmeasured refused=$refused unverified=$unverified"
  if [ "$refused" -gt 0 ]; then
    log "$refused worktree(s) were LEFT IN PLACE: git declined to remove them and each was re-read afterwards and found unchanged, or the removal was not attempted because its registration could not be read; this collector never deletes a worktree itself. Each path and its reason are in the WARN lines above."
  fi
  if [ "$unverified" -gt 0 ]; then
    log "$unverified worktree(s) have an UNCONFIRMED outcome: the removal could not be verified either way, so each of them may already be partly or wholly deleted and none is counted as reclaimed. Check the paths in the WARN lines above."
  fi
  [ "$APPLY" -eq 1 ] || log "DRY RUN — re-run with --apply to remove."
fi

if [ "$incomplete" -gt 0 ]; then
  printf 'INCOMPLETE: %d worktree(s) could not be decided, measured or reclaimed; this sweep did NOT see or reclaim everything (exit 1)\n' \
    "$incomplete" >&2
  exit 1
fi
exit 0
