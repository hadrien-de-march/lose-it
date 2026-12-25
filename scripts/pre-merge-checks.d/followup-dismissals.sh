#!/usr/bin/env bash
# followup-dismissals.sh -- canonical pre-merge check run by guarded-gh-pr-merge.sh, after every other one.
#
# Where review.grades_originals is on (read from the BASE branch), the follow-up
# gate runs once more right before the merge, so an acceptance comment edited, a
# writer removed or a tracker changed since the review refuses the merge here,
# before the closing keyword closes the tracker. With the knob off (the default)
# it lets the merge proceed and calls no GitHub API. The rule is
# scripts/followup_dismissals_check.py.
#
# Contract (every hook in merge_gate.pre_merge_checks_dir):
#   followup-dismissals.sh <owner/repo> <pr-number> <validated-head-sha> <base-ref>
# Exit 0 lets the merge proceed; ANY non-zero refuses it. No waiver knob.
set -euo pipefail

if [[ $# -ne 4 ]]; then
  echo "followup-dismissals: usage: followup-dismissals.sh <owner/repo> <pr-number> <head-sha> <base-ref> (got $# args)" >&2
  exit 2
fi

repo_root="$(git rev-parse --show-toplevel)"
checker="${repo_root}/scripts/followup_dismissals_check.py"
if [[ ! -f "$checker" ]]; then
  echo "followup-dismissals: ${checker} is missing -- refusing rather than merging PR #${2} head ${3} without the live follow-up check. Re-run hstack sync to restore it." >&2
  exit 2
fi

exec python3 "$checker" --repo "$1" --pr "$2" --base "$4"
