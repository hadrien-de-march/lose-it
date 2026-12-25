#!/usr/bin/env bash
# review.test_only_high (founders' decision, 2026-12-23) for the two merge scripts; the rule itself is Python.
#
#   bash scripts/review_test_high_gate.sh moved <read-ref> <repo-root> <pr> <owner/repo> <base> \
#       <pr-json> <comments> <reviews> <out-dir>
#     For guarded-gh-pr-merge.sh. Writes comments.json and reviews.json into <out-dir>, each HIGH the base lets defer
#     moved to its verdict's MEDIUM section (review_test_high_fold.py), and prints how many moved. Everything after it
#     is the ordinary MEDIUM deferral: the same tracker, cross-link and Source SHA checks discharge a moved HIGH.
#     <read-ref> is the base commit the gate refreshed: the pull request's own copy of the setting is never read.
#   bash scripts/review_test_high_gate.sh summary <pr> <owner/repo>
#     For pr-merge-preflight.sh on a base that names the setting: the classifier's own answer, so the preflight, the
#     merge janitor and the guarded merge say the same. The base is fetched first: an older local copy could deny what
#     GitHub holds now. Said, never enforced: the guarded merge decides on a HIGH.
#
# Exit status: 0 with the answer; anything else when something could not be read (the caller refuses on it).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"

# 0 when the base config names the setting, 1 when it does not, 2 when that cannot be told.
base_names_setting() {
  local read_ref="$1" repo_root="$2" listed config
  git -C "$repo_root" rev-parse --verify --quiet "${read_ref}^{commit}" >/dev/null || return 1
  listed="$(git -C "$repo_root" ls-tree --name-only "$read_ref" .hstack.yaml)" || return 2
  [[ "$listed" == ".hstack.yaml" ]] || return 1
  config="$(git -C "$repo_root" show "${read_ref}:.hstack.yaml")" || return 2
  [[ "$config" == *test_only_high* ]] || return 1
}

refuse() {
  printf 'REFUSED: PR #%s base branch (origin/%s) review.test_only_high could not be applied (cause above); the gate refuses rather than guess which HIGH may be deferred.\n' "$1" "$2" >&2
  exit 1
}

moved() {
  local read_ref="$1" repo_root="$2" pr="$3" repo="$4" base="$5" pr_json="$6" comments="$7" reviews="$8" out="$9"
  local named=0 answer count reason
  base_names_setting "$read_ref" "$repo_root" || named=$?
  if [[ "$named" -eq 1 ]]; then
    echo 0
    return
  fi
  [[ "$named" -eq 0 ]] || refuse "$pr" "$base"
  answer="$(python3 "$here/review_test_high_fold.py" gate --repo "$repo" --pr "$pr" --base-ref "$base" \
    --read-ref "$read_ref" --repo-root "$repo_root" --pr-json "$pr_json" --comments "$comments" \
    --reviews "$reviews" --out-comments "$out/comments.json" --out-reviews "$out/reviews.json")" || refuse "$pr" "$base"
  count="$(sed -n 1p <<<"$answer")"
  reason="$(sed -n 2p <<<"$answer")"
  if [[ ! "$count" =~ ^[0-9]+$ ]]; then
    printf 'review_test_high_fold.py printed %q, not a count of moved HIGHs.\n' "$count" >&2
    refuse "$pr" "$base"
  fi
  if [[ "$count" -gt 0 ]]; then
    printf 'NOTICE: PR #%s: %s HIGH finding(s) lie only in files the base declares as tests (review.test_only_high); they need the same validated deferral as a MEDIUM and are counted as MEDIUM below.\n' "$pr" "$count" >&2
  elif [[ -n "$reason" ]]; then
    printf 'NOTICE: PR #%s: its HIGHs are not deferred as test-only (review.test_only_high): %s.\n' "$pr" "$reason" >&2
  fi
  echo "$count"
}

summary() {
  local classified
  classified="$(python3 "$here/own_pr_review_state.py" "$1" --repo "$2" --refresh-base --json)" || exit 1
  jq -r '
    if .state == "test_only_high_defer" then
      "HIGH=\(.test_only_highs) DEFERRABLE: only in files the base declares as tests; the merge needs their validated deferral"
    elif (.high // 0) > 0 then "HIGH=\(.high) BLOCKS: \(.rationale)"
    else "no HIGH on this head (state \(.state))" end' <<<"$classified"
}

case "${1:-} $#" in
  "moved 10") shift; moved "$@" ;;
  "summary 3") shift; summary "$@" ;;
  *) echo "usage: review_test_high_gate.sh moved <9 arguments> | summary <pr> <owner/repo>" >&2; exit 2 ;;
esac
