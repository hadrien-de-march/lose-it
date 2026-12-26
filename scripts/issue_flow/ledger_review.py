"""Agent Review's check of a ledger pull request: each ``Auto-close:`` line is verified again before the verdict.

``open-pr`` writes one such line per issue its pull request closes. At review time :func:`record` reads each issue and
its fact again, with the sources the BASE commit declares, and adds one HIGH per closing line that no longer holds. A
GitHub read that fails stops the review: an unread issue is neither cleared nor refused. Nothing here writes to GitHub.

A ``board_row`` fact sits in the archive of the host that runs the board, which a review runner does not have: such a
line is checked against its issue, and its reading is reported as not read again, with the reader's reason.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

from . import closer, config, gh_read, ledger_pr, pull_reads
from .facts import Facts, is_tracker, live_facts
from .link_reads import Links
from .masking import clip
from .model import Evaluator, Issue, IssueReadError
from .render import local
from .verdict import Outcome, issue_digest

CONFIG_FILE: Final = ".hstack.yaml"
#: A line that opens with ``Auto-close`` and a colon or a number, after any quote, list or emphasis mark.
TRIGGER: Final = re.compile(r"^[ \t>*_+-]*(?:\d+[.)][ \t]*)?[ \t>*_]*auto-close[ \t]*[:#]", re.IGNORECASE)
#: The file name of an archived board reading, as ``check_platform/archive.py`` writes it: when, then the board's commit.
READING: Final = r"([0-9]{8}T[0-9]{6}\.[0-9]{6})Z-[0-9a-f]{12}\.json"
#: How each refusal's finding opens: the delta review leaves these out of what it carries to the next round.
REFUSED: Final = "Auto-close line refused: "
CLEARED, REFUSED_ROW, NOT_READ = "CLEARED", "REFUSED", "NOT READ AGAIN"
JsonObject = dict[str, object]


@dataclass(frozen=True)
class Line:
    number: int
    source: str
    key: str


@dataclass(frozen=True)
class Review:
    """The pull request under review and how GitHub is read."""

    repo: str
    pr: int
    graphql: gh_read.GraphQL
    now: datetime


def declared(body: str) -> tuple[list[Line], list[str]]:
    """The auto lines of ``body``, and why any line that opens like one is not one."""
    lines: dict[int, Line] = {}
    problems = []
    for raw in body.splitlines():
        if TRIGGER.match(raw) is None:
            continue
        exact = ledger_pr.AUTO_LINE.fullmatch(raw.rstrip())
        if exact is None:
            problems.append(f"{clip(raw, 200)!r} is not exactly `Auto-close: #<N> source=<id> evidence=<key>`")
        elif int(exact.group(1)) in lines:
            problems.append(f"#{exact.group(1)} has more than one `Auto-close:` line")
        else:
            lines[int(exact.group(1))] = Line(int(exact.group(1)), exact.group(2), exact.group(3))
    return list(lines.values()), problems


def unpaired(body: str, lines: Sequence[Line], pull: pull_reads.MergingPull, repo: str) -> list[str]:
    """Each issue the merge would close without an auto line, and each auto line whose issue it would not close."""
    named = {line.number for line in lines}
    closing = {number for where, number in pull.closing if where.casefold() == repo.casefold()}
    # A keyword GitHub does not count (one in a code block) still needs a line, but never proves that an issue closes.
    # An auto line holds the words `close: #N`, so it is not read as a keyword.
    text = "\n".join(row for row in body.splitlines() if TRIGGER.match(row) is None)
    every = {*pull.closing, *((where or repo, number) for where, number in ledger_pr.closing_references(text))}
    foreign = sorted({f"{where}#{number}" for where, number in every if where.casefold() != repo.casefold()})
    due = {number for where, number in every if where.casefold() == repo.casefold()}
    problems = [f"{name} is an issue of another repository, which no `Auto-close:` line covers" for name in foreign]
    problems += [f"#{number} would be closed by the merge without an `Auto-close:` line"
                 for number in sorted(due - named)]
    return problems + [f"#{number} has an `Auto-close:` line, but the merge would not close it"
                       for number in sorted(named - closing)]


def _without(facts: Facts, review: Review) -> Facts:
    """``facts`` without the ledger pull request itself: it is linked to its issues as an open pull request that will
    close them, which would hold every one of them."""
    def links(number: int) -> Links:
        found = facts.links(number)
        return replace(found, pulls=tuple(pull for pull in found.pulls if (pull.repo.casefold(), pull.number)
                                          != (review.repo.casefold(), review.pr)))

    return replace(facts, links=links)


def _read_at(key: str, row: str) -> datetime | None:
    """When the archived reading of board ``row`` that ``key`` names was taken; ``None`` when it names none."""
    found = re.fullmatch(rf"board {re.escape(row)} {READING}", key)
    try:
        return datetime.strptime(f"{found[1]}+0000", "%Y%m%dT%H%M%S.%f%z") if found else None
    except ValueError:  # the shape of a time, but no such day or hour
        return None


def _unread_board(line: Line, issue: Issue, row: str, why: str, opened_at: datetime) -> tuple[str, str]:
    """(status, reason) of a line whose board reading cannot be read here, for the reason ``why``: what the issue and
    the line still prove. The closer refuses a theme tracker only once its fact is read, so it is refused here too."""
    if is_tracker(issue):
        return REFUSED_ROW, "a theme tracker is closed by its follow-up only"
    read_at = _read_at(line.key, row)
    if read_at is None:
        return REFUSED_ROW, f"its evidence `{line.key}` names no reading of board row `{row}`"
    # GitHub's times are whole seconds: the same second proves no order.
    if issue.created_at >= opened_at:
        return REFUSED_ROW, "it is not older than this pull request, so the evidence is not shown to be about it"
    if issue.edited_at is not None and issue.edited_at >= opened_at:
        return REFUSED_ROW, "its last edit is not older than this pull request, so the evidence may miss it"
    if not issue.created_at < read_at.replace(microsecond=0) < opened_at:
        return REFUSED_ROW, f"its evidence `{line.key}` was not read between the issue's opening and this pull request's"
    return NOT_READ, f"{why}; the evidence it was opened on is `{line.key}`"


def _answer(line: Line, issue: Issue, settings: config.Settings, facts: Facts, review: Review,
            opened_at: datetime) -> tuple[str, str]:
    """(status, reason) of one auto line, from the issue and its fact read now."""
    planned = closer.Planned(line.number, line.source, issue_digest(issue), line.key)
    pairs = closer.candidates([issue], settings.sources)
    for row in closer.plan(pairs, facts, review.repo):
        if row.source != line.source or row.verdict.outcome is not Outcome.UNREADABLE:
            continue
        clears = pairs[0][1].clears
        if clears is None or clears.evaluator is not Evaluator.BOARD_ROW:
            raise IssueReadError(f"issue #{line.number}: {row.verdict.reason}")
        return _unread_board(line, issue, clears.board_row, row.verdict.reason, opened_at)
    found = closer.verify(planned, issue, settings.sources, facts, review.repo)
    return (REFUSED_ROW, found) if isinstance(found, str) else (CLEARED, found.verdict.reason)


def verify(body: str, review: Review) -> JsonObject | None:
    """What the verdict prints about the auto lines of ``body``; ``None`` when it has none, or when the base commit does
    not turn the check on."""
    lines, malformed = declared(body)
    if not lines and not malformed:
        return None
    pull = pull_reads.merging_pull(review.repo, review.pr, review.graphql)
    text = pull_reads.file_at(review.repo, pull.base, CONFIG_FILE, review.graphql)
    where = f"{CONFIG_FILE} at the base commit {pull.base[:10]}"
    settings = None if text is None else config.parse(where, config.loaded(where, text))
    if settings is None or not settings.verify_on_review:
        print(f"auto-close: {where} does not turn on {config.SECTION}.verify_on_review; the lines are not verified",
              file=sys.stderr)
        return None
    issues = [gh_read.one_issue(review.repo, line.number, review.graphql) for line in lines]
    pairs = closer.candidates(issues, settings.sources)
    facts = _without(live_facts(review.repo, pairs, review.graphql, review.now), review)
    rows = [{"issue": line.number, "status": status, "text": reason} for line, issue in zip(lines, issues)
            for status, reason in [_answer(line, issue, settings, facts, review, pull.opened_at)]]
    refused = [*malformed, *unpaired(body, lines, pull, review.repo),
               *(f"#{row['issue']}: {row['text']}" for row in rows if row["status"] == REFUSED_ROW)]
    return {"read_at": local(review.now, settings.timezone), "rows": rows, "refused": refused}


def finding(problem: str) -> JsonObject:
    """The HIGH of one refused line; it cites no file, because the line is in the description."""
    prompt = ("Goal: the merge closes only issues whose declared closing fact holds now.\n"
              "Change: edit this pull request's description: drop the issue's `Closes` and `Auto-close:` lines, or "
              "restore the line `issue_flow open-pr` wrote. With no issue left, close the pull request.\n"
              "Guard test: none to add, each review reads the live issue again.\n"
              "Do not: write a closing keyword without its `Auto-close:` line, or change the evidence by hand.")
    return {"severity": "HIGH", "file": None, "line": None,
            "description": f"{REFUSED}{problem}. The merge may close only the issues whose lines hold now.",
            "fix_proposal": {"prompt": prompt, "snippet": f"# refused: {problem}", "options": None,
                             "proposal_confidence": "medium"}}


def grade(verdict: JsonObject, body: str, review: Review) -> JsonObject | None:
    """Add the refusals of ``body`` to ``verdict`` in place; what :func:`verify` answered. Only a PASS or a FAIL can
    lead to a merge, so any other verdict is left alone, and nothing is read for it."""
    if verdict.get("verdict") not in ("PASS", "FAIL"):
        return None
    section = verify(body, review)
    refused = section["refused"] if section is not None else []
    if isinstance(refused, list) and refused:
        findings = verdict.get("findings")
        verdict["findings"] = [*(findings if isinstance(findings, list) else []), *map(finding, refused)]
        verdict["verdict"] = "FAIL"
        for problem in refused:
            print(f"auto-close: pull request #{review.pr}: refused: {problem}", file=sys.stderr)
    return section


def record(meta: str, verdict: str, pr: str, repo: str, out_verdict: str, out_section: str) -> None:
    """The reviewer's entry point: files in, files out. Whatever cannot be read exits with its reason, and writes
    nothing."""
    try:
        body = json.loads(Path(meta).read_text(encoding="utf-8")).get("body")
        graded = json.loads(Path(verdict).read_text(encoding="utf-8"))
        if not isinstance(body, str) or not isinstance(graded, dict):
            raise ValueError(f"{meta} has no text `body`, or {verdict} is not an object")
        section = grade(graded, body, Review(repo, int(pr), gh_read.GhGraphQL(), datetime.now(timezone.utc)))
        Path(out_verdict).write_text(json.dumps(graded), encoding="utf-8")
        Path(out_section).write_text(json.dumps(section), encoding="utf-8")
    except (IssueReadError, config.IssueFlowConfigError, OSError, ValueError) as exc:
        sys.exit(f"auto-close: UNREADABLE: {exc}")
