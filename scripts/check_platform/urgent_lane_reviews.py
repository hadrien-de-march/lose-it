"""Rows ``urgent_lane_review/<pr>`` of the ``merge_flow`` section: each urgent-lane merge of 7 days and its review.

Danger plan row H3 (founders' decision 2026-12-17). A lane merge lands before its Agent Review verdict, so its review
runs after the merge (``scripts/urgent_lane_review.py``). The lane ledger (``merge.urgent_lane.ledger`` of
``.hstack.yaml``) lists the merges; the verdict is the ledger's ``review_verdict`` line, else the newest Agent Review
comment on the PR naming the merged head by the reviewer bot or a writer of the repository (its collaborator
permission, never its association). One row per lane merge, graded:

* no verdict: PASS under :data:`FAIL_AFTER` after the merge, FAIL from it, DANGER from :data:`DANGER_AFTER` (code that
  moves money merged unreviewed for that long);
* a verdict with a HIGH or MEDIUM: FAIL until its follow-up issue is open and its fixer started;
* a verdict with a DESIGN_CONFLICT: FAIL until the lane is closed for the incident and a ``DECIDED:`` answered it;
* otherwise PASS, naming the verdict.

A repository with no ``merge.urgent_lane`` block, or a lane switched off with no merge recorded, prints no row, so a
board that never used the lane prints what it always printed; an enabled lane with no merge in 7 days is one NA row.
"""

from __future__ import annotations

import itertools
from datetime import timedelta
from typing import Final

import urgent_lane_review as review

from check_platform.context import Context, guarded
from check_platform.rows import Row, Status

SECTION: Final = "merge_flow"
ROW: Final = "urgent_lane_review"
#: Founders' decision 2026-12-17 (danger plan, "After the merge, always"): no verdict 2 h after a lane merge is FAIL,
FAIL_AFTER: Final = timedelta(hours=2)
#: and 6 h after it DANGER.
DANGER_AFTER: Final = timedelta(hours=6)
TICK: Final = "python3 scripts/urgent_lane_review.py tick"
TARGET: Final = ("every urgent-lane merge reviewed within 2 h (FAIL after, DANGER after 6 h); each HIGH or MEDIUM a "
                 "follow-up and a fixer; each DESIGN_CONFLICT closes the lane until DECIDED")
PAGE_SIZE: Final = 100
#: One page of a PR's comments: each verdict projected to what :func:`urgent_lane_review.head_verdict` reads, any other
#: comment a ``null`` it skips, so the answer keeps the page's length and a full page is seen as full.
VERDICT_JQ: Final = ('[.[] | if ((.body // "") | test("^\\\\s*## Agent Review")) '
                     'then {body, html_url, created_at, author_association, user: {login: .user.login}} else null end]')


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: _rows(ctx))


def _rows(ctx: Context) -> list[Row]:
    knobs, merges = review.read_merges(ctx.repo_root, ctx.now, ctx.home)
    if knobs is None or (not merges and not knobs.enabled):
        return []
    if not merges:
        return [Row(ROW, SECTION, Status.NA, "no urgent-lane merge in the last 7 days", TARGET)]
    return [row for merge in merges for row in _merge_rows(ctx, merge)]


def _merge_rows(ctx: Context, merge: review.LaneMerge) -> list[Row]:
    """One merge's row; a failure to read it is that row's UNKNOWN, never the others'."""
    return guarded(f"{ROW}/{merge.pr}", SECTION, TARGET, lambda: grade(ctx, merge, _verdict(ctx, merge)))


def _verdict(ctx: Context, merge: review.LaneMerge) -> review.Verdict | None:
    """The newest verdict on the PR since an hour before the merge (the reservation precedes it), else the recorded
    one: a review dispatched again supersedes the first, as in ``urgent_lane_review.Tick.handle``."""
    recorded = merge.verdict()
    since = (merge.merged_at - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return review.head_verdict(_comments(ctx, merge, since), merge.head, _permission(ctx, merge.repo)) or recorded


def _comments(ctx: Context, merge: review.LaneMerge, since: str) -> list[object]:
    """Every page of the PR's comments updated since ``since``, oldest first: the newest verdict is on the last one."""
    comments: list[object] = []
    path = f"repos/{merge.repo}/issues/{merge.pr}/comments?per_page={PAGE_SIZE}&since={since}"
    for number in itertools.count(1):
        page = ctx.gh.json(f"{path}&page={number}", jq=VERDICT_JQ)
        if not isinstance(page, list):
            raise ValueError(f"page {number} of the comments of PR #{merge.pr} is not a list")
        comments += page
        if len(page) < PAGE_SIZE:
            break
    return comments


def _permission(ctx: Context, repo: str) -> review.Permission:
    """The tick's permission reader over the board's cached gh reads: only a writer's verdict clears the alarm, and a
    lookup that fails makes the row UNKNOWN, never trusted."""

    def ask(path: str) -> object:
        answer = ctx.gh.json(path, jq="{permission}")
        return answer.get("permission") if isinstance(answer, dict) else answer

    return review.facts.permission_reader(repo, ask)


def grade(ctx: Context, merge: review.LaneMerge, verdict: review.Verdict | None) -> Row:
    """One lane merge's row: its review's age when no verdict is in, else what was done about its findings."""
    row_id, evidence = f"{ROW}/{merge.pr}", (f"https://github.com/{merge.repo}/pull/{merge.pr}", merge.incident)
    head = f"PR #{merge.pr} (row {merge.row}) lane-merged at {ctx.when(merge.merged_at)}"
    if verdict is None:
        return _pending(ctx, merge, row_id, head, evidence)
    problems = _problems(merge, verdict)
    value = (f"{head}; verdict {verdict.label}: {verdict.high} HIGH, {verdict.medium} MEDIUM, "
             f"{verdict.design_conflict} DESIGN_CONFLICT ({verdict.url})")
    issue = _issue(merge, verdict)
    value += f"; follow-up {issue}" if issue else ""
    if not problems:
        return Row(row_id, SECTION, Status.PASS, value, TARGET, evidence)
    action = (f"answer the USER DECISION REQUIRED: on PR #{merge.pr} with a top-level DECIDED: comment, then run "
              f"`{TICK}`" if merge.closed() else f"run `{TICK}` and fix what it reports")
    return Row(row_id, SECTION, Status.FAIL, f"{value}; {'; '.join(problems)}", TARGET, evidence, action)


def _issue(merge: review.LaneMerge, verdict: review.Verdict) -> str:
    """The follow-up opened for THIS verdict; one opened for an earlier verdict does not discharge it."""
    followup = merge.events.get("followup", {})
    return str(followup.get("issue") or "") if followup.get("verdict_url") == verdict.url else ""


def _problems(merge: review.LaneMerge, verdict: review.Verdict) -> list[str]:
    problems: list[str] = []
    issue = _issue(merge, verdict)
    if verdict.high + verdict.medium and not issue:
        problems.append("no follow-up opened for its HIGH/MEDIUM findings")
    elif verdict.high + verdict.medium and merge.events.get("fixer", {}).get("issue") != issue:
        problems.append("no fixer started on its follow-up (merge.urgent_lane.fixer_hook)")
    unrecorded = verdict.design_conflict and (merge.conflict or {}).get("verdict_url") != verdict.url
    if unrecorded or (merge.conflict is not None and "lane_closed" not in merge.events):
        problems.append("its DESIGN_CONFLICT has not posted its USER DECISION REQUIRED: yet")
    elif merge.closed():
        comment = merge.events.get("lane_closed", {}).get("comment")
        problems.append(f"the lane is CLOSED for incident {merge.incident} until a DECIDED: answers {comment}")
    return problems


def _pending(ctx: Context, merge: review.LaneMerge, row_id: str, head: str, evidence: tuple[str, ...]) -> Row:
    age = ctx.now - merge.merged_at
    minutes = int(age.total_seconds() // 60)
    run = merge.events.get("review_dispatched", {}).get("run_url") or "no review run recorded"
    value = f"{head}; no review verdict {minutes} min after the merge (review run: {run})"
    if age < FAIL_AFTER:
        return Row(row_id, SECTION, Status.PASS, f"{value}; FAIL at 2 h", TARGET, evidence)
    status = Status.DANGER if age >= DANGER_AFTER else Status.FAIL
    action = (f"get PR #{merge.pr} reviewed now: read its review run, and dispatch it again with "
              f"`python3 scripts/urgent_lane_review.py dispatch --pr {merge.pr}` if it failed; then run `{TICK}`")
    return Row(row_id, SECTION, status, value, TARGET, evidence, action)
