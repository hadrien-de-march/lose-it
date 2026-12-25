#!/usr/bin/env bash
# Post a red advisory lane's result on a PR that has ALREADY merged, and file it as an issue (hstack#3856, hstack#7354).
#
# Operator decision 2026-11-03 on hstack#3856: a merge no longer cancels the targeted shards (.hstack.yaml
# merge_gate.run_after_merge_checks), and "a red result is posted on the merged PR and filed as an issue to fix".
# ci.yml's `pytest-targeted (report)` and `quality (report)` jobs run this only when their lane failed. Before the
# merge, the PR's own red rows are the report, so this exits 0 having posted nothing.
#
# Env: REPO (owner/name), PR_NUMBER, RUN_ID, RUN_URL; LANE, the lane's check name (default pytest-targeted); gh
# authenticated through GH_TOKEN.
# Exit 0: posted, or nothing to post. Exit 1: an answer it could not read (it never guesses "not merged").
set -euo pipefail
: "${REPO:?}" "${PR_NUMBER:?}" "${RUN_ID:?}" "${RUN_URL:?}"
LANE="${LANE:-pytest-targeted}"

merged="$(gh api "repos/${REPO}/pulls/${PR_NUMBER}" --jq '.merged')"
case "$merged" in
  false)
    echo "${LANE}-report: PR #${PR_NUMBER} is not merged; its own red rows are the report."
    exit 0
    ;;
  true) ;;
  *)
    echo "::error title=${LANE}-report::PR #${PR_NUMBER} answered merged='${merged}', not true|false; refusing to guess." >&2
    exit 1
    ;;
esac

failed="$(gh api --paginate "repos/${REPO}/actions/runs/${RUN_ID}/jobs?per_page=100" \
  --jq ".jobs[] | select((.name == \"${LANE}\" or (.name | startswith(\"${LANE} (\"))) and .conclusion == \"failure\") | .name")"
if [[ -z "$failed" ]]; then
  failed="(no failed job row could be read; see the run)"
fi
title="${LANE} is red after the merge of #${PR_NUMBER}"
body="$(printf '%s\n\n%s\n%s\n\n%s\n' \
  "\`${LANE}\` of #${PR_NUMBER} finished red after it merged: ${RUN_URL}" \
  "Failed jobs:" \
  "$(printf '%s\n' "$failed" | sed 's/^/- /')" \
  "A merge does not cancel this lane, so this issue is the report. Fix the failure in a PR that closes it.")"

# One open issue per merged PR: a rerun adds a comment to it instead of filing a second one.
existing="$(gh issue list --repo "$REPO" --state open --search "\"${title}\" in:title" --json number,title \
  | jq -r --arg t "$title" '[.[] | select(.title == $t)][0].number // empty')"
if [[ -n "$existing" ]]; then
  gh issue comment "$existing" --repo "$REPO" --body "$body" > /dev/null
  issue="$existing"
else
  url="$(gh issue create --repo "$REPO" --title "$title" --body "$body")"
  issue="${url##*/}"
fi
gh pr comment "$PR_NUMBER" --repo "$REPO" \
  --body "${LANE} finished red after this PR merged (${RUN_URL}); filed as #${issue}." > /dev/null
echo "${LANE}-report: PR #${PR_NUMBER} merged with a red ${LANE} run; reported in issue #${issue}."
