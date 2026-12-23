"""The deterministic closer: plan which open issues have cleared, then verify each one again just before closing it.

``plan`` evaluates every open issue whose source declares ``clears``. Its JSON records, per issue, the digest of the
issue's text and the key of the evidence. ``verify`` reads the issue and its fact again and refuses when either one
changed, so nothing closes on a verdict that no longer holds. This module writes nothing.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from .fact_evaluators import EVALUATORS
from .facts import Facts, is_tracker
from .model import Issue, IssueReadError, Source, classify
from .verdict import Evaluation, Outcome, issue_digest

PLAN_SCHEMA: Final = 1


class PlanError(ValueError):
    """The saved plan cannot be used; the message names the file and what is wrong."""


@dataclass(frozen=True)
class PlanRow:
    number: int
    title: str
    source: str
    digest: str
    verdict: Evaluation


@dataclass(frozen=True)
class Planned:
    """One issue a saved plan closes: what must still hold when it is read again."""

    number: int
    source: str
    digest: str
    key: str


def candidates(issues: Sequence[Issue], sources: tuple[Source, ...]) -> list[tuple[Issue, Source]]:
    """The open issues whose source declares a closing fact, each with its source."""
    pairs = [(issue, classify(issue, sources)) for issue in issues if issue.is_open]
    return [(issue, source) for issue, source in pairs if source is not None and source.clears is not None]


def evaluate(issue: Issue, source: Source, facts: Facts, repo: str) -> PlanRow:
    """The verdict on one issue; a fact that cannot be read makes THIS row unreadable, never the others."""
    if source.clears is None:
        raise ValueError(f"source `{source.id}` declares no closing fact")
    try:
        verdict = EVALUATORS[source.clears.evaluator](issue, source.clears, facts, repo)
    except IssueReadError as exc:
        verdict = Evaluation(Outcome.UNREADABLE, str(exc))
    if verdict.outcome is Outcome.CLEARED and is_tracker(issue):  # whatever source claims it
        verdict = replace(verdict, outcome=Outcome.REPORT,
                          reason=f"{verdict.reason}; a theme tracker is closed by its follow-up only")
    if verdict.outcome is Outcome.CLEARED and not (verdict.key and verdict.evidence):
        raise ValueError(f"#{issue.number}: `{source.clears.evaluator.value}` cleared it without evidence")
    return PlanRow(issue.number, issue.title, source.id, issue_digest(issue), verdict)


def plan(pairs: Sequence[tuple[Issue, Source]], facts: Facts, repo: str) -> list[PlanRow]:
    return [evaluate(issue, source, facts, repo) for issue, source in pairs]


def verify(planned: Planned, issue: Issue, sources: tuple[Source, ...], facts: Facts, repo: str) -> PlanRow | str:
    """The fresh verdict when everything the plan recorded still holds; else why the issue must stay open."""
    if not issue.is_open:
        return "it is already closed"
    source = classify(issue, sources)
    if source is None or source.clears is None or source.id != planned.source:
        return f"the plan read source `{planned.source}`, it now reads `{source.id if source else 'unregistered'}`"
    if issue_digest(issue) != planned.digest:
        return "its text was edited after the evidence was taken"
    row = evaluate(issue, source, facts, repo)
    if row.verdict.outcome is not Outcome.CLEARED:
        return f"it no longer clears: {row.verdict.reason}"
    if row.verdict.key != planned.key:
        return f"its evidence changed since the plan: {row.verdict.reason}"
    return row


def _planned(row: object, where: str) -> Planned | None:
    """One row of a saved plan when it closes an issue; ``None`` for a row it only reports."""
    if not isinstance(row, Mapping) or row.get("outcome") not in [outcome.value for outcome in Outcome]:
        raise PlanError(f"{where} has no known outcome")
    if row["outcome"] != Outcome.CLEARED.value:
        return None
    number, texts = row.get("number"), [row.get(name) for name in ("source", "digest", "key")]
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise PlanError(f"{where}: number {number!r} is not an issue number")
    source, digest, key = (text if isinstance(text, str) else "" for text in texts)
    if not (source and digest and key):
        raise PlanError(f"{where} (#{number}) lacks its source, digest or key")
    return Planned(number, source, digest, key)


def read_plan(path: Path, repo: str) -> list[Planned]:
    """The issues the plan saved at ``path`` closes, in its order; a plan of another repository is refused."""
    try:
        saved: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PlanError(f"{path}: cannot be read as a plan: {exc}") from exc
    rows = saved.get("rows") if isinstance(saved, dict) else None
    if not isinstance(saved, dict) or saved.get("schema_version") != PLAN_SCHEMA or not isinstance(rows, list):
        raise PlanError(f"{path}: is not a plan of schema {PLAN_SCHEMA} (write one with `plan --json`)")
    if saved.get("repo") != repo:
        raise PlanError(f"{path}: is a plan of {saved.get('repo')!r}, not of {repo}")
    found = [planned for index, row in enumerate(rows) if (planned := _planned(row, f"{path}: rows[{index}]"))]
    if len({planned.number for planned in found}) != len(found):
        raise PlanError(f"{path}: names an issue twice")
    return found
