#!/usr/bin/env bash
# Post a red advisory lane's result on a PR that has ALREADY merged, and file it as an issue (hstack#3856, hstack#7354).
#
# Operator decision 2026-11-03 on hstack#3856: a merge no longer cancels the targeted shards (.hstack.yaml
# merge_gate.run_after_merge_checks), and a red result is posted on the merged PR and filed as an issue to fix.
# ci.yml's `pytest-targeted (report)` and `quality (report)` jobs run this only when their lane failed. Before the
# merge, the PR's own red rows are the report, so this exits 0 having posted nothing. So it does for a run of a commit
# that is not the one that merged (an old run started again): its tests say nothing about the merged code.
#
# A lane that was red BEFORE the merge is filed by ``red_lane_at_merge.py``, which the merge program runs right after the
# merge: it calls this script with MERGED_RED_HEAD, the commit it merged, and the merge state is not read again.
#
# Env: REPO (owner/name), PR_NUMBER, RUN_ID, RUN_URL; LANE, the lane's check name (default pytest-targeted); gh
# authenticated through GH_TOKEN.
# Exit 0: posted, or nothing to post. Exit 1: an answer it could not read (it never guesses "not merged"), or a report
# posted without the failed jobs, because the run lists none.
set -euo pipefail
: "${REPO:?}" "${PR_NUMBER:?}" "${RUN_ID:?}" "${RUN_URL:?}"
LANE="${LANE:-pytest-targeted}"

ended="finished red after it merged"
if [[ -n "${MERGED_RED_HEAD:-}" ]]; then
  ended="was red already when it merged"
  pr="true ${MERGED_RED_HEAD}"
  # The lane's report job may have run at the merge and reported this run: every report ends with a comment on the PR.
  # Only its own comment counts, never the same words from somebody else, which would leave the red unfiled. The job
  # writes with the workflow's token, so the author is github-actions[bot], whose account id on github.com is 41898282.
  told="$(gh api --paginate "repos/${REPO}/issues/${PR_NUMBER}/comments?per_page=100" \
    --jq ".[] | select(.user.id == 41898282) | .body
      | select(startswith(\"${LANE} of this PR \") and contains(\"(${RUN_URL}); filed as #\"))")"
  if [[ -n "$told" ]]; then
    echo "${LANE}-report: run ${RUN_ID} is reported already: ${told}"
    exit 0
  fi
else
  pr="$(gh api "repos/${REPO}/pulls/${PR_NUMBER}" --jq '"\(.merged) \(.head.sha)"')"
fi
read -r merged merged_head <<< "$pr"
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
run_head="$(gh api "repos/${REPO}/actions/runs/${RUN_ID}" --jq '.head_sha')"
for sha in "$merged_head" "$run_head"; do
  if [[ ! "$sha" =~ ^[0-9a-f]{40}$ ]]; then
    echo "::error title=${LANE}-report::merged head '${merged_head}' of PR #${PR_NUMBER}, head '${run_head}' of run ${RUN_ID}: not two commit ids; refusing to guess which commit was tested." >&2
    exit 1
  fi
done
if [[ "$run_head" != "$merged_head" ]]; then
  echo "${LANE}-report: run ${RUN_ID} tested ${run_head}, and PR #${PR_NUMBER} merged ${merged_head}; nothing to post."
  exit 0
fi

# Each failed job with its failed steps: the step says whether the code is broken or only the PR's own text was judged.
failed="$(gh api --paginate "repos/${REPO}/actions/runs/${RUN_ID}/jobs?per_page=100" \
  --jq ".jobs[] | select((.name == \"${LANE}\" or (.name | startswith(\"${LANE} (\"))) and .conclusion == \"failure\")
    | [.steps[]? | select(.conclusion == \"failure\") | .name] as \$steps
    | .name + (if (\$steps | length) > 0 then \": \" + (\$steps | join(\", \")) else \"\" end)")"
status=0
if [[ -z "$failed" ]]; then
  echo "::error title=${LANE}-report::run ${RUN_ID} of PR #${PR_NUMBER} lists no failed ${LANE} job, though this report runs only after one; the issue names none: ${RUN_URL}" >&2
  status=1
  failed="(no failed job row could be read; see the run)"
fi
title="${LANE} is red after the merge of #${PR_NUMBER}"
body="$(printf '%s\n\n%s\n%s\n\n%s\n' \
  "\`${LANE}\` of #${PR_NUMBER} ${ended}: ${RUN_URL}" \
  "Failed jobs, each with its failed steps (most steps after them did not run):" \
  "$(printf '%s\n' "$failed" | sed 's/^/- /')" \
  "A merge neither waits for this lane nor cancels it, so this issue is the report. Fix the failure in a PR that closes it.")"

# One open issue per merged PR: a rerun adds a comment to it instead of filing a second one. The plain list, not a
# search: the search index does not know yet an issue that the merge program filed seconds ago.
# Two reports of one merge never run side by side, so none files between this list and the creation below: the report
# jobs of a pull request share a concurrency group, and the merge program (red_lane_at_merge.py, report_is_to_come)
# leaves the red to a report job that has yet to start, waits for the end of one that runs, and files nothing when
# that one does not end.
existing="$(gh issue list --repo "$REPO" --state open --limit 1000 --json number,title \
  | jq -r --arg t "$title" '[.[] | select(.title == $t)][0].number // empty')"
if [[ -n "$existing" ]]; then
  gh issue comment "$existing" --repo "$REPO" --body "$body" > /dev/null
  issue="$existing"
else
  url="$(gh issue create --repo "$REPO" --title "$title" --body "$body")"
  issue="${url##*/}"
fi
gh pr comment "$PR_NUMBER" --repo "$REPO" \
  --body "${LANE} of this PR ${ended} (${RUN_URL}); filed as #${issue}." > /dev/null
echo "${LANE}-report: PR #${PR_NUMBER} merged with a red ${LANE} run; reported in issue #${issue}."
exit "$status"
