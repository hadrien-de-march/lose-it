#!/usr/bin/env bash
# Measure coverage edges for the test files that reached the base branch unmapped, fold the map
# store, and open ONE pull request carrying the result (QTP port rows f1c and d10). Invoked by
# .github/workflows/coverage-impact-harvest.yml (main_ci.coverage_impact.harvest_on_merge).
# The donor is lose-it scripts/harvest-on-merge-open-pr.sh.
#
# Steps:
#   1. Refuse any ref but the base: the PR is built on the checked-out commit, so a dispatch
#      from a feature branch would carry that branch into a PR titled "coverage edges".
#   2. Never stack a duplicate. One open harvest PR that this lane OWNS (exact branch shape,
#      same repository, base branch) and that GitHub reports CONFLICTING or DIRTY can never
#      merge, so it is SUPERSEDED (d10, donor #21212 and #21253): this run carries on and closes
#      it, but only after proving it measured CURRENT base on BOTH paths (a rerun of an older
#      job must not close a PR newer commits made necessary, nor replace it with one carrying
#      the same conflict), and only if it still qualifies right before the close. With a
#      replacement, the close comes only after that PR is open, and right before it the scan
#      must still list the replacement as an open PR from this run's branch into the base
#      (closed or retargeted in the window: refused): a failed push or PR creation, or a
#      replacement no longer open into the base, leaves the superseded PR open. Any other open harvest PR keeps this run from measuring.
#   3. Restore the deliverables from HEAD, so a dead earlier job cannot leave a fragment behind.
#   4. Measure (scripts/ci_coverage_impact_harvest.py), stage, fold
#      (scripts/ci_coverage_impact_fold.py), and publish only the deliverables: the base map,
#      its fragment directory, the unmappable ledger and the failure record (hstack#5430: a
#      file that failed last run sorts after the untried ones, so it cannot starve the cap).
#      Exit 1 from the harvester means a measured failure only: an unreadable coverage report
#      is reported as one, never left to crash.
#   No loop on its own merge: after the PR merges, the next run measures nothing new, folds
#   nothing and opens no PR.
#
# Env: REPO (owner/name), GH_TOKEN (a PAT: a GITHUB_TOKEN-opened PR fires no pull_request CI;
# git push reads it through a credential helper, never from an argument or the remote URL),
# GITHUB_REF; optional HARVEST_BASE_BRANCH (default main), HARVEST_PYTHON (default python3),
# HARVEST_MAX_FILES (default 12), HARVEST_BRANCH_PREFIX (default ci/coverage-harvest).
#
# Guard test: tests/test_coverage_impact_harvest_open_pr.py

set -euo pipefail

die() { echo "::error::coverage-impact-harvest: $*" >&2; exit 1; }

SCRIPTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_BRANCH="${HARVEST_BASE_BRANCH:-main}"
PYTHON="${HARVEST_PYTHON:-python3}"
MAX_FILES="${HARVEST_MAX_FILES:-12}"
BRANCH_PREFIX="${HARVEST_BRANCH_PREFIX:-ci/coverage-harvest}"
MERGEABLE_VALUES=" MERGEABLE CONFLICTING UNKNOWN "
MERGE_STATE_VALUES=" BEHIND BLOCKED CLEAN DIRTY DRAFT HAS_HOOKS UNKNOWN UNSTABLE "
open_harvest="" candidate_pr="" candidate_state="" superseded_pr="" measured_head="" branch="" harvest_rc=0
DELIVERABLES=()

require_base_ref() {
  local ref="${GITHUB_REF:-}" branch
  if [[ -z "$ref" ]]; then
    branch="$(git symbolic-ref --quiet --short HEAD)" \
      || die "GITHUB_REF is unset and HEAD names no branch, so this run cannot tell which ref it would carry; run it from a ${BASE_BRANCH} checkout."
    ref="refs/heads/${branch}"
  fi
  [[ "$ref" == "refs/heads/${BASE_BRANCH}" ]] \
    || die "refusing to run against ${ref}: the PR is built on the checked-out commit, so any ref but ${BASE_BRANCH} would carry unrelated commits. Dispatch it from ${BASE_BRANCH}."
}

read_merge_state() {  # $1: PR number; sets candidate_state to "<mergeable> <mergeStateStatus>"
  candidate_state="$(gh pr view "$1" --repo "$REPO" --json mergeable,mergeStateStatus \
    --jq '"\(.mergeable) \(.mergeStateStatus)"')" \
    || die "could not read the merge state of open harvest PR #$1 (gh pr view failed); it was NOT closed."
  # Exactly two words of [A-Z_]: a substring test against the enum list would accept three.
  [[ "$candidate_state" =~ ^([A-Z_]+)\ ([A-Z_]+)$ ]] \
    && [[ "$MERGEABLE_VALUES" == *" ${BASH_REMATCH[1]} "* && "$MERGE_STATE_VALUES" == *" ${BASH_REMATCH[2]} "* ]] \
    || die "open harvest PR #$1 returned an unreadable merge state (${candidate_state}); it was NOT closed."
}

require_replacement_open() {  # $1: open-PR rows, $2: the replacement's PR number
  # "ref:" forces a string comparison: awk would otherwise read branch names 01 and 1 as equal numbers.
  awk -v n="$2" -v head="$branch" -v repo="$REPO" -v base="$BASE_BRANCH" \
    '$1 == n && ("ref:" $2) == ("ref:" head) && $3 == repo && ("ref:" $4) == ("ref:" base) { found = 1 } END { exit !found }' <<<"$1" \
    || die "replacement PR #$2 is not an open PR from ${REPO}:${branch} into ${BASE_BRANCH} (closed, retargeted or gone since it was created); superseded PR #${superseded_pr} was left OPEN."
}

read_supersede_candidate() {  # $1: the replacement PR number, if one was opened; sets open_harvest, candidate_pr, candidate_state
  local expected="${1:-}" raw number head head_repo base
  raw="$(gh api --paginate "repos/${REPO}/pulls?state=open&per_page=100" \
    --jq '.[] | "\(.number) \(.head.ref) \(.head.repo.full_name // "-") \(.base.ref)"')" \
    || die "gh could not list the open PRs of ${REPO} for the duplicate check"
  # With a replacement, it must still be open into the base: only that row is no duplicate.
  [[ -z "$expected" ]] || require_replacement_open "$raw" "$expected"
  open_harvest="$(awk -v p="$BRANCH_PREFIX" -v n="$expected" 'index($2, p) == 1 && $1 != n' <<<"$raw")" \
    || die "awk failed selecting the harvest PRs from the open-PR list"
  candidate_pr="" candidate_state=""
  [[ -n "$open_harvest" && "$(grep -c . <<<"$open_harvest")" -eq 1 ]] || return 0
  read -r number head head_repo base <<<"$open_harvest"
  [[ "$number" =~ ^[0-9]+$ ]] || die "could not read a PR number from the open harvest PR line (${open_harvest})"
  [[ "$head" =~ ^${BRANCH_PREFIX}-[0-9]{8}-[0-9]{6}$ && "$head_repo" == "$REPO" && "$base" == "$BASE_BRANCH" ]] \
    || return 0
  read_merge_state "$number"
  [[ "$candidate_state" == CONFLICTING\ * || "$candidate_state" == *\ DIRTY ]] && candidate_pr="$number"
  return 0
}

decide_supersede() {
  read_supersede_candidate
  superseded_pr="$candidate_pr"
  if [[ -n "$open_harvest" && -z "$superseded_pr" ]]; then
    echo "coverage-impact-harvest: a harvest PR is already open (${open_harvest}); not stacking a duplicate. The set is recomputed from the tree next run."
    exit 0
  fi
  [[ -z "$superseded_pr" ]] \
    || echo "coverage-impact-harvest: open harvest PR #${superseded_pr} is ${candidate_state} and can never merge; superseding it in this run."
}

require_measured_is_current_base() {  # $1: what a stale base would make this run unable to prove
  [[ -n "$superseded_pr" ]] || return 0
  local remote
  remote="$(gh api "repos/${REPO}/commits/${BASE_BRANCH}" --jq .sha)" \
    || die "could not read the ${BASE_BRANCH} SHA of ${REPO}; superseded PR #${superseded_pr} was left OPEN."
  [[ "$remote" == "$measured_head" ]] \
    || die "this run measured ${measured_head} but ${REPO} ${BASE_BRANCH} is now ${remote}: $1. Superseded PR #${superseded_pr} was left OPEN."
}

close_superseded() {  # $1: why (names the replacement or its absence), $2: the replacement's PR number, if any
  [[ -n "$superseded_pr" ]] || return 0
  local wanted="$superseded_pr"
  read_supersede_candidate "${2:-}"
  [[ "$candidate_pr" == "$wanted" ]] \
    || die "superseded harvest PR #${wanted} no longer qualifies right before the close (open: ${open_harvest:-none}; state: ${candidate_state:-unread}); it may have been repaired meanwhile. It was NOT closed."
  gh pr close "$wanted" --repo "$REPO" --comment "Superseded by the coverage-impact harvest: this PR is ${candidate_state} (mergeable, mergeStateStatus) and can never merge. The harvest recomputes the unmapped set from the tree on every run, so nothing is lost. $1" \
    || die "could not close superseded harvest PR #${wanted}; close it by hand so the harvest is not blocked."
  echo "coverage-impact-harvest: closed superseded harvest PR #${wanted}."
}

restore_deliverables() {  # every deliverable back to its HEAD bytes, nothing untracked left under it
  local path at_head
  for path in "${DELIVERABLES[@]}"; do
    at_head="$(git ls-tree --name-only HEAD -- "$path")" || die "git ls-tree failed reading ${path} at HEAD"
    if [[ -n "$at_head" ]]; then
      git restore --source=HEAD --staged --worktree -- "$path" || die "could not restore ${path} from HEAD"
    else
      git rm -r -q --cached --ignore-unmatch -- "$path" >/dev/null || die "could not unstage ${path}"
    fi
    git clean -f -d -q -- "$path" || die "could not remove the untracked files under ${path}"
  done
}

stage_deliverables() {  # a path neither on disk nor in the index is no pathspec git add accepts
  local path listed
  for path in "${DELIVERABLES[@]}"; do
    listed="$(git ls-files -- "$path")" || die "git ls-files failed reading ${path}"
    if [[ -e "$path" || -n "$listed" ]]; then
      git add -A -- "$path" || die "git add failed staging ${path}"
    fi
  done
}

measure_and_fold() {  # sets harvest_rc
  harvest_rc=0
  "$PYTHON" "$SCRIPTS_DIR/ci_coverage_impact_harvest.py" --repo-root . --writer "$branch" \
    --max-files "$MAX_FILES" --python "$PYTHON" || harvest_rc=$?
  [[ "$harvest_rc" -le 1 ]] || die "the harvest exited ${harvest_rc} (a policy error, an unreadable map or a crash; its message is above). Nothing published."
  stage_deliverables
  "$PYTHON" "$SCRIPTS_DIR/ci_coverage_impact_fold.py" --repo-root . \
    || die "the fold refused the map store (its message is above). Nothing published."
}

push_branch() {
  # The PAT never enters a process argument or a remote URL, where another local account could read it
  # while the push runs: the helper snippet is passed literally and reads GH_TOKEN from its own
  # environment only when git asks for a credential. `credential.helper=` first drops every configured
  # helper, so none of them stores the token. No prompt: a refused credential fails the push.
  # SC2016: ${GH_TOKEN} must reach git unexpanded; the helper's own shell expands it.
  # shellcheck disable=SC2016
  local helper='!f() { test "$1" = get || return 0; echo username=x-access-token; echo "password=${GH_TOKEN}"; }; f'
  GIT_TERMINAL_PROMPT=0 git -c credential.helper= -c "credential.helper=${helper}" \
    push "https://github.com/${REPO}.git" "HEAD:refs/heads/${branch}"
}

publish() {
  local replacement
  git -c user.name="hstack-coverage-harvest" -c user.email="coverage-harvest@users.noreply.github.com" \
    commit -q -m "chore(ci): coverage edges for test files that merged unmapped" -m "Measured by scripts/ci_coverage_impact_harvest.py and folded by scripts/ci_coverage_impact_fold.py, from ${measured_head}." \
    || die "git commit failed"
  require_measured_is_current_base "its replacement would be built on a stale ${BASE_BRANCH} and could carry the same conflict"
  replacement="$(git rev-parse --short HEAD)" || die "git rev-parse failed reading the replacement commit; nothing published."
  local kept="${superseded_pr:+ Superseded PR #${superseded_pr} was left OPEN.}" url
  push_branch || die "git push of ${branch} failed.${kept}"
  url="$(gh pr create --repo "$REPO" --base "$BASE_BRANCH" --head "$branch" \
    --title "chore(ci): coverage edges for test files that merged unmapped" \
    --body "Automated by the coverage-impact harvest (scripts/coverage-impact-harvest-open-pr.sh) on ${measured_head}: the coverage edges of the test files that reached ${BASE_BRANCH} with no row in the effective coverage map, measured one file per pytest run under coverage, plus the fold of the map store into its base (proven to read the same effective map). A file in the unmappable ledger executed no harvestable source; it is NOT accepted, and the unmapped-test ratchet still fails for it.")" \
    || die "gh pr create failed for ${branch}.${kept}"
  echo "coverage-impact-harvest: opened ${url}"
  # The superseded PR closes only now that its replacement exists, re-proven against current base.
  require_measured_is_current_base "its replacement ${url} is open, but the close needs proof against current ${BASE_BRANCH}"
  [[ "${url##*/}" =~ ^[0-9]+$ ]] \
    || die "gh pr create printed no PR number in its URL (${url}), so the replacement cannot be re-checked.${kept}"
  close_superseded "Replacement: ${url} (branch ${branch}, commit ${replacement}), opened by this same run." "${url##*/}"
}

finish_without_pr() {
  echo "coverage-impact-harvest: nothing measured, recorded or folded; no PR."
  require_measured_is_current_base "it cannot prove nothing is left to harvest on current ${BASE_BRANCH}"
  if [[ "$harvest_rc" -eq 0 ]]; then
    close_superseded "This run found nothing left to harvest on ${BASE_BRANCH} (${measured_head}), so no replacement is needed."
  elif [[ -n "$superseded_pr" ]]; then
    echo "::error::coverage-impact-harvest: a measurement failed, so this run cannot prove nothing is left; superseded PR #${superseded_pr} was left OPEN." >&2
  fi
  exit "$harvest_rc"
}

main() {
  [[ -n "${REPO:-}" && -n "${GH_TOKEN:-}" ]] || die "REPO and GH_TOKEN must be set"
  require_base_ref
  decide_supersede
  measured_head="$(git rev-parse HEAD)" || die "git rev-parse HEAD failed reading the commit this run measures"
  local listing line
  listing="$("$PYTHON" "$SCRIPTS_DIR/ci_coverage_impact_harvest.py" --repo-root . --paths)" \
    || die "the harvest could not name its deliverables (its message is above)"
  DELIVERABLES=()
  while IFS= read -r line; do DELIVERABLES+=("$line"); done <<<"$listing"
  [[ "${#DELIVERABLES[@]}" -eq 4 ]] || die "the harvest named ${#DELIVERABLES[@]} deliverable paths, expected 4"
  branch="${BRANCH_PREFIX}-$(date -u +%Y%m%d-%H%M%S)"
  restore_deliverables
  measure_and_fold
  if git diff --cached --quiet -- "${DELIVERABLES[@]}"; then
    finish_without_pr
  fi
  git switch -q --detach || die "git switch --detach failed"
  publish
  exit "$harvest_rc"
}

main "$@"
