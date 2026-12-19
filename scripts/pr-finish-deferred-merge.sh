#!/usr/bin/env bash
# pr-finish-deferred-merge.sh — finish the merge step of a deferral
# that some prior session opened but never completed.
#
# The codex / Claude own-PR daemons drive the full workflow
# (review → fix → defer → merge) inside a single LLM session.
# When that session hits a transient failure mid-way (gh API rate
# limit, network blip, salvage, daemon restart), the daemon
# typically completes the defer step (open follow-up PR + post the
# deferral comment) but FAILS to call ``gh pr merge`` on the
# parent. The parent stays OPEN with a current-head verdict that
# explicitly says "deferred to #N" — yet nobody completes the
# merge. Surfaced 2026-05-20 on QTP #2292: the daemon's codex
# child posted ``HIGHs deferred (ultramerge) to #2295``, then hit
# the gh API rate limit during head-change snapshot fetches, then
# walked away to work on #2295 without ever merging #2292. The
# operator had to merge #2292 manually 8 minutes later.
#
# This script is the recovery path. Given a PR, it verifies:
#
#   1. The PR is OPEN.
#   2. A canonical deferral comment exists for the CURRENT head SHA.
#      Issue-based deferral (A1b) is the canonical form;
#      the legacy PR form is still matched for in-flight defers:
#        ``MEDIUMs deferred to issue #N``                 (Rule 3, issue)
#        ``HIGHs deferred (ultramerge) to issue #N``      (ultramerge, issue)
#        ``findings deferred (ultramerge) to issue #N``   (mixed, issue)
#        ``MEDIUMs deferred to #N``                       (legacy PR form)
#        ``HIGHs deferred (ultramerge) to #N``            (legacy PR form)
#        ``findings deferred (ultramerge) to #N``         (legacy PR form)
#   3. The cross-linked deferral target ``#N`` exists. When the comment
#      is the ISSUE form, ``#N`` is a tracking issue verified via
#      ``gh issue view`` and accepted in OPEN or CLOSED state (CLOSED =
#      the real-fix PR auto-produced by a follow-up PR already landed) AND
#      carrying the ``deferred-medium`` label (the label is what fires
#      a follow-up PR; a non-deferred-medium cross-link leaves the deferral
#      untracked and is refused — hstack#1104). When it is the legacy PR
#      form, ``#N`` is verified via ``gh pr view`` and accepted in OPEN or
#      MERGED state.
#   4. The preflight gate (tests + verdict + no concurrent writer
#      lease) passes — the guarded merge wrapper won't trample any
#      other handler's in-flight work.
#
# When all four hold, the script invokes ``guarded-gh-pr-merge.sh`` to
# finish what the previous session started. It is idempotent: if the PR is
# already merged or no defer comment exists, it exits 0 with a
# diagnostic and does nothing.
#
# Safe to run every poll cycle on every open PR (no
# false-positive merges — the deferral comment has a very specific
# canonical first-line shape).
#
# Exit codes:
#   0 — finished the merge OR no action needed (idempotent).
#   1 — usage / invocation error.
#   2 — PR is OPEN with a defer comment, but preflight refused (CI
#       not green, verdict missing, concurrent lease, etc.). Surface
#       to operator — don't bypass.
#   3 — defer comment found but the deferral target ``#N`` is in an
#       inconsistent state: a follow-up PR that is CLOSED (legacy form)
#       or a tracking issue that is MISSING/404 (issue form) — escalate
#       to operator.
#   9 — PR is held by the operator's ``do-not-merge`` label. Keep the
#       PR watched and retry only after the label is removed.

set -euo pipefail

usage() {
  cat >&2 <<'USAGE'
Usage: pr-finish-deferred-merge.sh <PR_NUMBER> [--repo <owner/repo>]
                                               [--lease-repo-root <path>]
                                               [--dry-run]

Finish the merge step of a deferral that some prior session opened
but never completed. Runs ``pr-merge-preflight.sh`` first; only
merges when preflight is rc=0 AND a canonical deferral comment
references the current head SHA.

Exit codes: 0=done-or-no-action 1=usage 2=preflight-blocked
            3=inconsistent-deferral-state 9=held-do-not-merge
USAGE
  exit 1
}

PR=""
REPO=""
LEASE_REPO_ROOT=""

# The rest of this script lives in sibling parts (size cap, #1489), sourced below in their original order so
# every statement runs exactly as before, in this shell. Every part is checked before any loads: a missing one
# stops the run before anything partial executes. The directory is found without dirname (test harnesses run
# this script under a PATH holding only the tools they stub) and made absolute.
_pr_finish_deferred_merge_dir="${BASH_SOURCE[0]%/*}"
[[ "$_pr_finish_deferred_merge_dir" != "${BASH_SOURCE[0]}" ]] || _pr_finish_deferred_merge_dir=.
[[ "$_pr_finish_deferred_merge_dir" == /* ]] || _pr_finish_deferred_merge_dir="$PWD/$_pr_finish_deferred_merge_dir"
for _pr_finish_deferred_merge_part in verify merge; do
  if [[ ! -f "$_pr_finish_deferred_merge_dir/pr-finish-deferred-merge-$_pr_finish_deferred_merge_part.sh" ]]; then
    printf 'pr-finish-deferred-merge: required part %s is missing; refusing to run partially\n' "$_pr_finish_deferred_merge_dir/pr-finish-deferred-merge-$_pr_finish_deferred_merge_part.sh" >&2
    exit 1
  fi
done
unset _pr_finish_deferred_merge_part
# shellcheck source=pr-finish-deferred-merge-verify.sh
source "$_pr_finish_deferred_merge_dir/pr-finish-deferred-merge-verify.sh"
# shellcheck source=pr-finish-deferred-merge-merge.sh
source "$_pr_finish_deferred_merge_dir/pr-finish-deferred-merge-merge.sh"
