"""What the closer prints and posts: the plan as tables or JSON, and the closing comment with its evidence."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, tzinfo
from typing import Final

from .closer import PLAN_SCHEMA, Planned, PlanRow
from .model import Source
from .render import cell, local, utc
from .verdict import Outcome

#: Issue numbers named per group of held issues.
NAMED: Final = 8


def _counts(rows: Sequence[PlanRow]) -> str:
    found = {outcome: sum(row.verdict.outcome is outcome for row in rows) for outcome in Outcome}
    return (f"{found[Outcome.CLEARED]} to close, {found[Outcome.REPORT]} to report, {found[Outcome.HELD]} held, "
            f"{found[Outcome.UNREADABLE]} unreadable")


def _held(rows: Sequence[PlanRow]) -> list[str]:
    groups: dict[tuple[str, str], list[int]] = {}
    for row in rows:
        if row.verdict.outcome is Outcome.HELD:
            groups.setdefault((row.source, row.verdict.reason), []).append(row.number)
    if not groups:
        return []
    lines = ["", "| Held because | Source | Count | Issues |", "|---|---|---:|---|"]
    for (source, reason), numbers in groups.items():
        more = f" and {len(numbers) - NAMED} more" if len(numbers) > NAMED else ""
        named = ", ".join(f"#{number}" for number in numbers[:NAMED]) + more
        lines.append(f"| {cell(reason)} | `{source}` | {len(numbers)} | {named} |")
    return lines


def _evidence(row: PlanRow, zone: tzinfo) -> list[str]:
    """What the row's verdict rests on, one line each: the fact, when it held and where to read it again."""
    return [f"{proof.what}, {local(proof.at, zone)}: {proof.text}" + (f" ({proof.url})" if proof.url else "")
            for proof in row.verdict.evidence]


def plan_tables(rows: Sequence[PlanRow], skipped: int, cap: int, zone: tzinfo) -> str:
    """The plan a person reads, with the evidence of each issue it would close; ``skipped`` open issues belong to no
    source with a closing fact."""
    lines = [f"{_counts(rows)}. One `close --apply` closes at most {cap}. {skipped} other open issue(s) belong to no "
             "source with a closing fact and were not evaluated."]
    acting = [row for row in rows if row.verdict.outcome is not Outcome.HELD]
    if acting:
        lines += ["", "| Issue | Source | Outcome | Why |", "|---|---|---|---|"]
        lines += [f"| #{row.number} {cell(row.title[:80])} | `{row.source}` | {row.verdict.outcome.value} "
                  f"| {cell(row.verdict.reason)} |" for row in acting]
        proofs = [f"- #{row.number}, {line}" for row in acting for line in _evidence(row, zone)]
        lines += ["", "Evidence:", "", *proofs] if proofs else []
    return "\n".join(lines + _held(rows))


def plan_json(rows: Sequence[PlanRow], repo: str, now: datetime) -> dict[str, object]:
    return {
        "schema_version": PLAN_SCHEMA, "repo": repo, "read_at": utc(now),
        "rows": [{"number": row.number, "title": row.title, "source": row.source, "outcome": row.verdict.outcome.value,
                  "reason": row.verdict.reason, "digest": row.digest, "key": row.verdict.key,
                  "evidence": [{"what": proof.what, "text": proof.text, "url": proof.url, "at": utc(proof.at)}
                               for proof in row.verdict.evidence]} for row in rows],
    }


def close_head(planned: Sequence[Planned], cap: int, apply: bool) -> str:
    """What the run is about to do, printed before it reads or writes anything."""
    named = ", ".join(f"#{row.number}" for row in planned) or "none"
    how = f"Closing at most {cap}" if apply else "Dry run, nothing is written (add `--apply` to close)"
    return f"The plan closes {len(planned)} issue(s): {named}. {how}; each one is verified again first."


def closing_comment(row: PlanRow, source: Source, read_at: datetime, zone: tzinfo) -> str:
    """The evidence posted on the issue: the condition, the fact, and how to read both again."""
    lines = [f"Closing: the declared condition of source `{source.id}` cleared. No model judged this.", "",
             f"- Condition: {cell(source.condition)}", f"- Reading at {local(read_at, zone)}: {row.verdict.reason}"]
    lines += [f"- Evidence, {line}" for line in _evidence(row, zone)]
    lines += [f"- Issue text read: sha256 `{row.digest}`", "",
              "The verdict comes from `python3 scripts/issue_flow plan`; the sources and their closing facts are the "
              "`issue_flow` block of `.hstack.yaml`."]
    return "\n".join(lines) + "\n"
