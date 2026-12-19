#!/usr/bin/env bash
# pr-retarget-stacked-children.sh — retarget any open child PRs
# whose base branch is the about-to-be-merged parent's head branch.
#
# The stacked-PR footgun this closes: when a parent PR is merged
# AND the repo has "auto-delete head branch" enabled, GitHub deletes
# the merged branch — and AUTO-CLOSES every open PR that targets it.
# Stacked-PR workflows (child targets parent's branch instead of
# main) lose the child PR on every parent merge.
#
# Surfaced 2026-05-20 on QTP #2301: child PR targeted parent
# #2300's branch. Parent merged at 11:19:04Z → branch deleted at
# 11:19:07Z → #2301 auto-closed three seconds later. The codex
# daemon had posted a USER DECISION REQUIRED escalation 3 s
# earlier, citing a parallel writer-lease conflict that prevented
# it from retargeting. The operator's work survived (the head
# branch of the CHILD wasn't deleted, only the now-merged parent's
# branch) but the PR is closed and must be manually reopened.
#
# This script runs BEFORE ``gh pr merge`` on the parent: it lists
# every open PR whose base branch == parent's head branch, then
# retargets each via ``gh pr edit <child> --base <parent's base>``.
# Retargeting is a METADATA-only operation; it does not modify any
# commit. Safe to run idempotently — no-op when there are no
# children.
#
# Args:
#   $1: parent PR number
#   --repo <owner/repo>      Override autodetected repo.
#   --new-base <branch>      Override the retarget target. Defaults
#                            to the parent's own base branch.
#   --dry-run                Print planned retargets without
#                            executing.
#
# Exit codes:
#   0 — done (zero or more children retargeted successfully) OR
#       dry-run printed.
#   1 — usage / invocation error.
#   2 — could not resolve parent PR metadata.
#   3 — at least one ``gh pr edit --base`` call failed; remaining
#       children may or may not be retargeted; rerun to converge.

set -euo pipefail

usage() {
  cat >&2 <<'USAGE'
Usage: pr-retarget-stacked-children.sh <PARENT_PR> [--repo <owner/repo>]
                                                   [--new-base <branch>]
                                                   [--dry-run]

Retarget every open PR whose base == <PARENT_PR>'s head branch to
<PARENT_PR>'s base branch (or --new-base override). Run BEFORE
merging the parent so GitHub's "auto-delete head branch" can't
close the stacked children.

Exit codes: 0=ok 1=usage 2=parent-not-found 3=at-least-one-retarget-failed
USAGE
  exit 1
}

PARENT=""
REPO=""
NEW_BASE=""
DRY_RUN=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --new-base) NEW_BASE="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --help|-h) usage ;;
    -*) echo "pr-retarget-stacked-children: unknown flag $1" >&2; usage ;;
    *)
      if [[ -n "$PARENT" ]]; then
        echo "pr-retarget-stacked-children: multiple parent PRs ($PARENT, $1)" >&2
        usage
      fi
      PARENT="$1"
      shift
      ;;
  esac
done

[[ -n "$PARENT" ]] || usage
if ! [[ "$PARENT" =~ ^[0-9]+$ ]]; then
  echo "pr-retarget-stacked-children: PARENT_PR must be a positive integer (got: $PARENT)" >&2
  exit 1
fi

if [[ -z "$REPO" ]]; then
  REPO="$(gh repo view --json nameWithOwner --jq '.nameWithOwner' 2>/dev/null || true)"
  if [[ -z "$REPO" ]]; then
    echo "pr-retarget-stacked-children: --repo not given and cannot detect current repo via gh." >&2
    exit 1
  fi
fi

if ! parent_json="$(gh pr view "$PARENT" --repo "$REPO" --json headRefName,baseRefName,state 2>&1)"; then
  echo "pr-retarget-stacked-children: failed to fetch parent PR #$PARENT — $parent_json" >&2
  exit 2
fi

parent_head="$(printf '%s' "$parent_json" | jq -r '.headRefName')"
parent_base="$(printf '%s' "$parent_json" | jq -r '.baseRefName')"
parent_state="$(printf '%s' "$parent_json" | jq -r '.state')"
if [[ -z "$parent_head" || "$parent_head" == "null" ]]; then
  echo "pr-retarget-stacked-children: parent PR #$PARENT has no head branch name" >&2
  exit 2
fi

# Sanity-check: warn if parent is already MERGED/CLOSED. The script
# still works (GitHub keeps the head branch reachable until deletion
# is acknowledged), but the operator should know.
if [[ "$parent_state" != "OPEN" ]]; then
  echo "pr-retarget-stacked-children: parent PR #$PARENT state=$parent_state. Retargeting children anyway — this is the recovery path." >&2
fi

if [[ -z "$NEW_BASE" ]]; then
  NEW_BASE="$parent_base"
fi
if [[ -z "$NEW_BASE" || "$NEW_BASE" == "null" ]]; then
  echo "pr-retarget-stacked-children: cannot resolve retarget base (parent's base is empty AND --new-base not given)" >&2
  exit 2
fi

# Enumerate open PRs whose base == parent's head branch. This is the
# "stacked children" set. Use the JSON list output to capture both
# the PR number and current base for the diagnostic. Fail CLOSED on
# any gh/API failure — silently coercing the failure to an empty
# child set means the parent merge proceeds without retargeting and
# GitHub auto-closes stacked children. (KLLM PR #380 round-1 HIGH.)
# --limit 500 overrides gh's default 30-item cap. Without it, a parent
# with 31+ stacked children would silently drop the tail of the list
# and the dropped child PRs auto-close when the parent head branch is
# deleted on merge. 500 is comfortably above any realistic stacked-PR
# fan-out; raise here if a real-world consumer hits it. (#801 review.)
if ! children_json="$(gh pr list --repo "$REPO" --state open --base "$parent_head" --limit 500 --json number,title --jq '.')"; then
  echo "pr-retarget-stacked-children: FAIL — 'gh pr list' failed for base '${parent_head}' (repo ${REPO}); cannot safely determine child PR set. Fix the gh auth/API issue or pass --skip-retarget to bypass." >&2
  exit 2
fi
if [[ -z "$children_json" || "$children_json" == "[]" || "$children_json" == "null" ]]; then
  echo "pr-retarget-stacked-children: no stacked children targeting ${parent_head} — nothing to do."
  exit 0
fi

# Build a newline-separated list of "<pr> <title>" for the loop.
children_lines="$(printf '%s' "$children_json" | jq -r '.[] | "\(.number)\t\(.title)"')"
if [[ -z "$children_lines" ]]; then
  echo "pr-retarget-stacked-children: no stacked children targeting ${parent_head} — nothing to do."
  exit 0
fi

echo "pr-retarget-stacked-children: parent PR #$PARENT head=${parent_head} base=${parent_base}"
echo "pr-retarget-stacked-children: retargeting open stacked children → ${NEW_BASE}:"

retarget_failures=0
while IFS=$'\t' read -r child_pr child_title; do
  [[ -z "$child_pr" ]] && continue
  echo "  #$child_pr  ${child_title:0:70}"
  if [[ "$DRY_RUN" == "1" ]]; then
    echo "    [--dry-run] would run: gh pr edit $child_pr --repo $REPO --base $NEW_BASE"
    continue
  fi
  if ! edit_err="$(gh pr edit "$child_pr" --repo "$REPO" --base "$NEW_BASE" 2>&1)"; then
    echo "    FAILED: $edit_err" >&2
    retarget_failures=$((retarget_failures + 1))
    continue
  fi
  echo "    retargeted #$child_pr to base ${NEW_BASE}"
done <<<"$children_lines"

if [[ "$retarget_failures" -gt 0 ]]; then
  echo "pr-retarget-stacked-children: $retarget_failures retarget(s) failed; rerun to converge or retarget manually before merging parent." >&2
  exit 3
fi
echo "pr-retarget-stacked-children: done. Safe to merge parent PR #$PARENT now."
exit 0
