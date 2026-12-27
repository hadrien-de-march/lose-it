"""Row ``merge_flow_deferred_unmerged``: each open pull request whose review has MEDIUM findings only, all of them
postponed for its current head, and its wait.

Such a pull request can merge: its findings are kept in an issue, and its ``MEDIUMs deferred to issue #N`` comment names
the head. ``merge_flow_clean_reviews_open`` counts PASS reviews only, so one of these that no janitor merges was in no
row. The wait runs from the later of the review and the comment; what holds one, and the bound, are that row's own.

Whether the postponement is COMPLETE is never judged here by a rule of this file. For one that is past the bound with
nothing known holding it, three readers of the merge path answer:

* ``merge_sweep_deferral.anchor_refusal``: does the comment answer the newest findings of the head;
* ``deferral_tracker_match.find_duplicates``: does the issue hold them for this head, an issue of its own or one
  SECTION of a theme list, whose writers and seals ``backlog_themes`` checks;
* ``followup_deferral_gate.py``: if the pull request is itself a follow-up, may it postpone its findings at all.

One they refuse is named as held, with their reason. The merge gate checks more (each finding's text in the issue, a
closed issue's repair), so its preflight stays the action.

GitHub reads: none for the listing (``review_delivery`` has read it). Per pull request past the bound with nothing known
holding it, once in five minutes: a REST page per 100 comments and one read of the issue, a page per 100 comments of a
theme list unless ``backlog`` has read it, and about :data:`GATE_CALLS` more inside the follow-up gate.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Final

from deploy_evidence_deadline import run
from deploy_evidence_gh import GhCredentialError, gh_env

from check_platform import backlog_themes, review_delivery
from check_platform.context import TTL_LIVE_SECONDS, Context, parse_instant
from check_platform.merge_flow_clean import (
    NO_LEASES,
    Kind,
    Lease,
    Waiting,
    grade,
    measured,
    under_hold,
    unseen_reviews,
    writer_leases,
)
from check_platform.reviews_listing import as_object, fail
from check_platform.rows import VALUE_CHARS, MeasureError, Row

ROW: Final = "merge_flow_deferred_unmerged"
ACTION: Final = ("run `bash scripts/pr-merge-preflight.sh <pr>` for each pull request named as not held: it says what "
                 "stops the merge; when nothing does, read the merge janitor's last tick (section `daemons`)")
GATE: Final = "followup_deferral_gate.py"
#: About what the gate reads of a follow-up: its pull request, its comments, its list and that list's sections. Any
#: other pull request costs it the first of them.
GATE_CALLS: Final = 6
REFUSED: Final = 3
PAGE: Final = 100
MAX_PAGES: Final = 30
_COMMENTS_JQ: Final = '[.[] | [.created_at, .updated_at, (.body // ""), (.user.login // "")]]'
_ISSUE_JQ: Final = ('{title: .title, body: (.body // ""), state: .state, pull: (.pull_request != null), '
                    "labels: [.labels[].name]}")
Pull = Mapping[str, object]


def target(bound: int) -> str:
    return (f"no pull request whose MEDIUM findings are all postponed stays open over {bound} min with nothing holding "
            "it (merge_flow.green_to_merge_minutes)")


KIND: Final = Kind(ROW, "open with every finding postponed", target, ACTION)


def _findings(review: Mapping[str, object]) -> dict[str, object] | None:
    return as_object(review["counts"], "a cached review's counts") if review.get("counts") is not None else None


def candidates(prs: Sequence[Pull]) -> list[tuple[Pull, Mapping[str, object]]]:
    """Each pull request whose newest review of its head is a FAIL with MEDIUM findings only and that has a deferral
    comment for that head, with that comment. A review whose counts cannot be read is no candidate: the gate refuses
    it."""
    found: list[tuple[Pull, Mapping[str, object]]] = []
    for pr in prs:
        current, deferral = review_delivery.on_head(pr), pr.get("deferral")
        if not current or current[-1]["label"] != "FAIL" or not isinstance(deferral, dict):
            continue
        counts = _findings(current[-1])
        if counts and counts["medium"] and not counts["high"] and not counts["design_conflict"]:
            found.append((pr, deferral))
    return found


def _comments(ctx: Context, number: int, total: int) -> list[tuple[str, str, str, str]]:
    """Every comment as the janitor's anchor rule reads it; fewer than GitHub counted (*total*) is refused."""
    rows: list[tuple[str, str, str, str]] = []
    for page in range(1, MAX_PAGES + 1):
        read = ctx.gh.json_uncached(f"repos/{ctx.repo}/issues/{number}/comments?per_page={PAGE}&page={page}",
                                    jq=_COMMENTS_JQ)
        if not isinstance(read, list) or not all(isinstance(row, list) and len(row) == 4 for row in read):
            raise fail(f"page {page} of PR #{number}'s comments is not a list of four fields each")
        rows += [(str(at), max(str(at), str(edited)), str(body), str(login)) for at, edited, body, login in read]
        if len(read) < PAGE:
            break
    if len(rows) < total:
        raise fail(f"PR #{number}: {len(rows)} comments read of the {total} GitHub counted; the list is partial")
    return rows


def _with_findings(rows: Sequence[tuple[str, str, str, str]], head: str) -> int:
    """How many reviews of *head* have MEDIUM findings, or findings nobody can count."""
    reviews = [found for at, _edited, body, login in rows
               if (found := review_delivery.publication({"createdAt": at, "body": body, "author": {"login": login}}))]
    verdicts = [one for one in reviews if one["sha"] == head and one["label"] in review_delivery.VERDICTS]
    return sum(1 for one in verdicts if (counts := _findings(one)) is None or counts["medium"])


def _anchor(ctx: Context, pr: Pull) -> str:
    """The janitor's own refusal of the comment. Several reviews with findings on one head make it ask which run counts,
    outside the board's reader: that case is refused here, never guessed."""
    from merge_sweep_deferral import anchor_refusal  # noqa: PLC0415 - scripts/, the merge janitor's

    number, head = int(str(pr.get("pr"))), str(pr.get("head"))
    rows = _comments(ctx, number, int(str(pr.get("comments"))))
    if (several := _with_findings(rows, head)) > 1:
        raise fail(f"{several} reviews of this head have findings, and only the merge gate settles which one counts")
    return anchor_refusal(number, head, read_comments=lambda _number: rows) or ""


def _issue(ctx: Context, pr: Pull, number: int) -> str:
    """Why issue *number* does not hold this head's findings; empty when it does."""
    from _deferral_theme_sections import is_theme_tracker  # noqa: PLC0415 - scripts/
    from deferral_tracker_match import TrackerIssue, find_duplicates  # noqa: PLC0415
    from deferral_tracker_probe import TRACKER_LABELS  # noqa: PLC0415

    row = as_object(ctx.gh.json_uncached(f"repos/{ctx.repo}/issues/{number}", jq=_ISSUE_JQ), f"issue #{number}")
    title, body, labels = str(row.get("title")), str(row.get("body")), row.get("labels")
    if not isinstance(labels, list):
        raise fail(f"issue #{number} carries no list of labels")
    if row.get("pull") is not False or not set(labels) & set(TRACKER_LABELS):
        return f"#{number} is no issue that keeps postponed findings"
    if row.get("state") != "open":
        return f"#{number} is closed, and only the merge gate can say whether its repair counts"
    state = backlog_themes._state_reader(ctx)(number) if is_theme_tracker(title, body) else None  # noqa: SLF001
    tracker = TrackerIssue(number, title, body, tuple(map(str, labels)), state)
    held = find_duplicates(issues=[tracker], parent_pr=int(str(pr.get("pr"))), head_sha=str(pr.get("head")),
                           repo=ctx.repo)
    return "" if held else f"#{number} holds no findings of this head"


def _gate(ctx: Context, pr: Pull) -> str:
    """The merge gate's refusal of a follow-up's deferral; any end but its two answers is a named failure. The gate
    itself finds out whether this is a follow-up: the payload names no closed issue, so it reads the pull request."""
    payload = {"title": pr.get("title") or "", "headRefName": pr.get("branch") or ""}
    with tempfile.TemporaryDirectory(prefix="deferred-pr-") as scratch:
        listed = Path(scratch) / "pr.json"
        listed.write_text(json.dumps(payload), encoding="utf-8")
        argv = [sys.executable, str(ctx.scripts_dir / GATE), "--repo", ctx.repo, "--pr", str(pr.get("pr")),
                "--pr-json", str(listed), "--medium-blocks-merge", "1"]
        ctx.gh.helper_calls += GATE_CALLS
        try:
            done = run(argv, env=gh_env(ctx.evidence.github_login))
        except (OSError, subprocess.TimeoutExpired, GhCredentialError) as exc:
            raise MeasureError(f"scripts/{GATE}", f"{type(exc).__name__}: {exc}") from exc
    if done.returncode == REFUSED:
        return " ".join(done.stdout.split()) or f"{GATE} refuses it without a reason"
    if done.returncode != 0:
        raise MeasureError(f"scripts/{GATE}", f"exit {done.returncode}: {done.stderr.strip()[-VALUE_CHARS:]}")
    return ""


def refusal(ctx: Context, pr: Pull, issue: int) -> str:
    """Why the postponement is not complete for the head; empty when it is. Kept for :data:`TTL_LIVE_SECONDS`."""
    key = f"deferral-complete:v1:{ctx.repo}:{pr.get('pr')}:{pr.get('head')}:{issue}"
    return str(ctx.gh.remember(key, TTL_LIVE_SECONDS,
                               lambda: _anchor(ctx, pr) or _issue(ctx, pr, issue) or _gate(ctx, pr)))


def _checked(ctx: Context, pr: Pull, one: Waiting, issue: int, bound: int) -> Waiting:
    if one.held or one.unread or one.minutes <= bound:
        return one
    try:
        why = refusal(ctx, pr, issue)
    except Exception as exc:  # noqa: BLE001 - named on the pull request as not measured, never read as complete
        said = exc.detail if isinstance(exc, MeasureError) else f"{type(exc).__name__}: {exc}"
        return replace(one, unread=(f"whether its postponement is complete ({said})",))
    return replace(one, held=(f"postponement not complete: {why}",)) if why else one


def waiting(ctx: Context, prs: Sequence[Pull], lease: Lease | None, bound: int) -> list[Waiting]:
    """The candidates, longest wait first; the repository's merge hold is read before any of them is checked."""
    listed = {int(str(pr.get("pr"))): (pr, deferral) for pr, deferral in candidates(prs)}
    since = {number: max(parse_instant(str(review_delivery.on_head(pr)[-1]["at"])), parse_instant(str(deferral["at"])))
             for number, (pr, deferral) in listed.items()}
    found = under_hold(ctx, [measured(ctx, pr, since[number], lease) for number, (pr, _) in listed.items()])
    checked = [_checked(ctx, listed[one.number][0], one, int(str(listed[one.number][1]["issue"])), bound)
               for one in found]
    return sorted(checked, key=lambda one: -one.minutes)


def build(ctx: Context, bound: int) -> Row:
    lease = writer_leases(ctx)
    prs = review_delivery.open_prs(ctx)
    found = waiting(ctx, prs, lease, bound)
    return grade(found, unseen_reviews(prs), bound, "" if lease or not found else NO_LEASES, KIND)
