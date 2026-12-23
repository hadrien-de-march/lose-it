"""The fixed list of closing facts. Each evaluator reads one fact and answers cleared, report or held; no model reads
anything here, and a claim somebody wrote is never a fact.

* ``fixing_pr_merged``: the pull request GitHub links as closing the issue is merged into the default branch, its own
  description declares it, and nobody touched the issue or that description since the merge.
* ``board_row``: the source's board row read red while the issue was open and has passed since. A row that never read
  red says nothing about this issue: its PASS may rest on a run older than the issue. An issue that was closed and
  reopened is held: its reopening is not among the facts read here, and a recovery from before it proves nothing.
* ``tracker_sealed``: every section of a theme tracker is ticked and the tracker is sealed. Reported, never closed:
  the follow-up that sealed it closes it.

Anything short of that is held, naming why. A close that needs an argument goes through a disposition pull request.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Final

from .facts import Facts
from .link_reads import Links, Pull
from .model import Clears, Evaluator, Issue
from .rendered import prose_lines
from .verdict import Evaluation, Evidence, Outcome, held, quoted

_KEYWORD: Final = r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):? +"
#: A line of closing references and nothing else: "this does not close #12" declares nothing.
_CLOSING_LINE: Final = re.compile(
    rf"{_KEYWORD}#\d+(?: *(?:,|and|&) *(?:{_KEYWORD})?#\d+)* *\.?", re.IGNORECASE)
PASS: Final = "PASS"
RED: Final = frozenset({"FAIL", "DANGER"})
#: Passing readings in a row: the board takes minutes to run, so one alone may have been measured before the issue's
#: last change.
PASSES_NEEDED: Final = 2


def declares_fix(html: str, number: int) -> bool:
    """Whether a line of prose of the rendered description says that it closes ``number``."""
    return any(f"#{number}" in re.findall(r"#\d+", line) for line in prose_lines(html)
               if _CLOSING_LINE.fullmatch(line))


def _newest_merge(links: Links) -> Pull | None:
    """The newest merged closing pull request, wherever it merged: an older one is never judged in its place."""
    merged = [pull for pull in links.pulls if pull.state == "MERGED" and pull.merged_at is not None]
    return max(merged, key=lambda pull: (pull.merged_at, pull.number), default=None)


def _fix_problem(issue: Issue, links: Links, fix: Pull, repo: str) -> str | None:
    """Why a merged closing pull request does not settle the issue, or ``None``."""
    if fix.repo.casefold() != repo.casefold() or fix.base != links.default_branch:
        return f"#{fix.number}, the newest merged one, is in {fix.repo} `{fix.base}`, not in `{links.default_branch}`"
    merged_at = fix.merged_at
    if merged_at is None or not fix.merge_sha:
        return f"#{fix.number} has no merge commit"
    if merged_at <= issue.created_at:
        return f"#{fix.number} merged before the issue was opened"
    if fix.edited_at is not None and fix.edited_at > merged_at:
        return f"the description of #{fix.number} was edited after its merge, so nobody reviewed what it declares"
    if not declares_fix(fix.html, issue.number):
        return f"#{fix.number} is linked, but no line of its description declares the fix"
    if any(at is not None and at > merged_at for at in (issue.edited_at, links.changed_at)):
        return f"the issue was edited, renamed or reopened after #{fix.number} merged"
    if links.talked_at is not None and links.talked_at > merged_at:
        return f"a comment was posted after #{fix.number} merged"
    return None


def fixing_pr_merged(issue: Issue, _clears: Clears, facts: Facts, repo: str) -> Evaluation:
    links = facts.links(issue.number)
    still_open = sorted(pull.number for pull in links.pulls if pull.state == "OPEN")
    if still_open:
        return held(f"#{still_open[0]}, still open, is to close it")
    fix = _newest_merge(links)
    if fix is None or fix.merged_at is None:
        return held("no merged pull request closes it")
    problem = _fix_problem(issue, links, fix, repo)
    if problem is not None:
        return held(problem)
    proof = Evidence("fix", f"#{fix.number} {quoted(fix.title)}, merged into {links.default_branch} as "
                            f"{fix.merge_sha[:10]}", fix.url, fix.merged_at)
    return Evaluation(Outcome.CLEARED, f"#{fix.number}, which declares the fix, is merged as {fix.merge_sha[:10]}",
                      f"pull {fix.number} {fix.merge_sha}", (proof,))


def board_row(issue: Issue, clears: Clears, facts: Facts, _repo: str) -> Evaluation:
    row = clears.board_row
    if issue.close_events:
        return held(f"it was reopened, and board row `{row}` may have recovered before that")
    readings = [reading for reading in facts.board(row) if reading.at > issue.created_at]
    if not readings:
        return held(f"the board has not read `{row}` since the issue was opened")
    if readings[-1].status != PASS:
        return held(f"board row `{row}` reads {readings[-1].status or 'ABSENT'}")
    reds = [index for index, reading in enumerate(readings) if reading.status in RED]
    if not reds:
        return held(f"board row `{row}` never read red while the issue was open, so its PASS proves nothing here")
    changed = max(issue.created_at, issue.edited_at or issue.created_at)
    latest = readings[-PASSES_NEEDED:]
    if any(reading.status != PASS or reading.at <= changed for reading in latest) or len(latest) < PASSES_NEEDED:
        return held(f"board row `{row}` needs {PASSES_NEEDED} passing readings since the issue last changed")
    red = readings[reds[-1]]
    green = next(reading for reading in readings[reds[-1] + 1:] if reading.status == PASS)
    proof = tuple(Evidence(what, f"board row `{row}` read {reading.status} in the archived reading `{reading.name}` "
                                 f"(board at {reading.collector_sha[:10]})", "", reading.at)
                  for what, reading in (("last red", red), ("first pass after it", green)))
    return Evaluation(Outcome.CLEARED, f"board row `{row}` read red while the issue was open and has passed since",
                      f"board {row} {green.name}", proof)


def tracker_sealed(issue: Issue, _clears: Clears, facts: Facts, _repo: str) -> Evaluation:
    state = facts.tracker(issue)
    if state.sealed_by is None or state.open_sections or not state.sections:
        return held("its sections are not all ticked and sealed")
    return Evaluation(Outcome.REPORT, f"all {state.sections} section(s) are ticked and #{state.sealed_by} sealed it: "
                                      "that follow-up closes it, this tool never does",
                      f"tracker sealed by {state.sealed_by}")


EVALUATORS: Final[dict[Evaluator, Callable[[Issue, Clears, Facts, str], Evaluation]]] = {
    Evaluator.FIXING_PR_MERGED: fixing_pr_merged,
    Evaluator.BOARD_ROW: board_row,
    Evaluator.TRACKER_SEALED: tracker_sealed,
}
