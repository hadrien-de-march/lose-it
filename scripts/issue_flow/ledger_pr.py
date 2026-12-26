"""What one ledger pull request carries: its issues, its one new file, its branch, title and body. Pure: no call here.

* An issue any OPEN pull request would close is left out, so no issue ever has two.
* An issue whose ledger pull request somebody closed unmerged is left out while its evidence is the same one: the
  answer was no, and an hourly job must not ask again every hour.
* Each pull request adds ONE new file under :data:`FRAGMENT_DIR`, so two of them never conflict.
* The body holds no title and no text somebody else wrote: "Fix #7 ..." quoted there would close #7 at the merge.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from typing import Final

from .closer import PlanRow
from .model import Source
from .pull_reads import CarryingPull
from .render import cell, local
from .render_plan import closing_comment
from .steps import StepError
from .verdict import Outcome, quoted

FRAGMENT_DIR: Final = "docs/issue_ledger.d"
BRANCH_PREFIX: Final = "issue-ledger/auto-"
#: Issue numbers spelled out in a file name or a title, which both have a length limit.
NAMED: Final = 8
#: A closing keyword and the issue it names: `#7`, `GH-7`, `owner/name#7` or the issue's address.
_CLOSING: Final = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+"
    r"(?:https?://(?:www\.)?github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/|([\w.-]+/[\w.-]+)?#|GH-)(\d+)",
    re.IGNORECASE)
#: What :func:`auto_line` writes, read back by Agent Review (``ledger_review``): the issue, its source, its evidence.
AUTO_LINE: Final = re.compile(r"Auto-close: #([1-9]\d*) source=([a-z0-9-]+) evidence=(\S.*)")


def auto_line(row: PlanRow) -> str:
    """The line that ties the pull request to the evidence it was opened on."""
    return f"Auto-close: #{row.number} source={row.source} evidence={row.verdict.key}"


def closing_references(body: str) -> frozenset[tuple[str, int]]:
    """(repository, number) of each issue a closing keyword names anywhere in ``body``, in a code block too; the
    repository is empty where none is written."""
    return frozenset((address or name, int(number)) for address, name, number in _CLOSING.findall(body))


def closing_numbers(body: str) -> frozenset[int]:
    """The issues of its own repository that a closing keyword names in ``body``: doubt leaves out."""
    return frozenset(number for where, number in closing_references(body) if not where)


def carried(pulls: Sequence[CarryingPull]) -> dict[int, int]:
    """Issue number -> the oldest open pull request that would close it."""
    owner: dict[int, int] = {}
    for pull in sorted(pulls, key=lambda found: found.number):
        for number in pull.closing | closing_numbers(pull.body):
            owner.setdefault(number, pull.number)
    return owner


@dataclass(frozen=True)
class Ledger:
    rows: tuple[PlanRow, ...]
    #: The cleared issues left out, each with the reason.
    skipped: tuple[tuple[int, str], ...]
    read_at: datetime

    @property
    def stamp(self) -> str:
        return self.read_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    @property
    def branch(self) -> str:
        return BRANCH_PREFIX + self.stamp

    @property
    def fragment(self) -> str:
        more = f"-and-{len(self.rows) - NAMED}-more" if len(self.rows) > NAMED else ""
        return f"{FRAGMENT_DIR}/{self.stamp}-issues-{'-'.join(str(row.number) for row in self.rows[:NAMED])}{more}.md"

    @property
    def title(self) -> str:
        return f"docs(issue-ledger): {len(self.rows)} issue(s) whose declared close condition cleared ({self.named})"

    @property
    def named(self) -> str:
        more = f" and {len(self.rows) - NAMED} more" if len(self.rows) > NAMED else ""
        return ", ".join(f"#{row.number}" for row in self.rows[:NAMED]) + more


def ledger_rows(rows: Sequence[PlanRow], sources: Mapping[str, Source]) -> list[PlanRow]:
    """The cleared issues whose source closes through a reviewed ledger pull request."""
    return [row for row in rows if row.verdict.outcome is Outcome.CLEARED and sources[row.source].by_ledger]


def select(cleared: Sequence[PlanRow], open_now: Sequence[CarryingPull], refused: Sequence[CarryingPull],
           read_at: datetime) -> Ledger:
    """The ledger to open; it holds no row when every cleared issue is left out."""
    owner = carried(open_now)
    said_no = {line.strip(): pull.number for pull in refused for line in pull.body.splitlines()}
    kept: list[PlanRow] = []
    skipped: list[tuple[int, str]] = []
    for row in cleared:
        if row.number in owner:
            skipped.append((row.number, f"open pull request #{owner[row.number]} already carries it"))
        elif auto_line(row) in said_no:
            skipped.append((row.number, f"pull request #{said_no[auto_line(row)]} asked on the same evidence and was "
                                        "closed unmerged"))
        else:
            kept.append(row)
    return Ledger(tuple(kept), tuple(skipped), read_at)


def fragment_text(ledger: Ledger, sources: Mapping[str, Source], zone: tzinfo) -> str:
    """The new file: per issue, the evidence a direct close would post on it."""
    lines = [f"# Issue ledger of {local(ledger.read_at, zone)}: {len(ledger.rows)} issue(s)", "",
             "Written by `python3 scripts/issue_flow open-pr`. One file per pull request, never edited afterwards.", ""]
    for row in ledger.rows:
        lines += [f"## #{row.number} {quoted(row.title)}", "",
                  closing_comment(row, sources[row.source], ledger.read_at, zone)]
    return "\n".join(lines).rstrip("\n") + "\n"


def body_text(ledger: Ledger, sources: Mapping[str, Source], zone: tzinfo) -> str:
    """The pull request's description; it closes exactly the ledger's issues, or this raises."""
    lines = ["**Before:** each issue below is open, its source closes through a reviewed pull request, and the fact "
             "that source declares has cleared.", "",
             f"**After the merge:** they are closed. Read at {local(ledger.read_at, zone)}, just before the commit; no "
             "model judged this. The evidence, with its links, is in the file this adds.", "",
             "| Issue | Source | Condition | Reading |", "|---|---|---|---|"]
    lines += [f"| #{row.number} | `{row.source}` | `{cell(sources[row.source].condition).replace('`', chr(39))}` "
              f"| {cell(row.verdict.reason)} |" for row in ledger.rows]
    lines += ["", *(f"Closes #{row.number}" for row in ledger.rows), "", *(auto_line(row) for row in ledger.rows)]
    if ledger.skipped:
        lines += ["", "**Left out:**", "", *(f"- #{number}: {why}" for number, why in ledger.skipped)]
    lines += ["", f"**Files:** adds only `{ledger.fragment}`. No code and no other document changes.", "",
              "**Why it is safe:** `python3 scripts/issue_flow plan` reads the same facts again. Closing this pull "
              "request unmerged keeps the issues open, and the job does not ask again on the same evidence."]
    body = "\n".join(lines) + "\n"
    named = closing_references(body)
    if named != {("", row.number) for row in ledger.rows}:
        found = ", ".join(f"{where}#{number}" for where, number in sorted(named))
        raise StepError(f"the description would close {found}, not {ledger.named}: a declared "
                         "condition names another issue after a closing keyword")
    return body
