"""Who spent the board's GitHub call budget, booked per section (loseit-reference-2026-12 row n15).

:class:`~check_platform.api_budget.CallBudget` admits every call against the run's ceilings and refuses the rest; the
rows behind the refused reads turn UNKNOWN, each naming the ceiling and none naming who had spent it. This ledger books
each admitted and each refused read on the section that was running, and each row that quotes a refusal, so the row
``api_board_ceiling`` (``api_spend.py``) can say it. ``CallBudget.snapshot`` carries it into the ``--json`` document and
the archive (``github_calls.budget.by_section``); :func:`read_sections` reads it back, strictly.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import Final

from check_platform.rows import Row

#: The section that reports the ledger: it is collected after every other one, whatever its place on the board.
SECTION: Final = "api_budget"
#: Reads made while no section runs.
OUTSIDE: Final = "outside any section"
#: The refusals ``CallBudget.charge`` words, as a row quotes them: their first words, so a shortened quote matches.
SHARED_REFUSAL: Final = re.compile(r"declared \w+ API ceiling \d+ exhausted")
OWN_REFUSAL: Final = re.compile(r"own \w+ allowance of \d+ is exhausted")


@dataclass
class SectionSpend:
    """What one section spent and was refused, each a count per resource (``core``, ``graphql``)."""

    #: Calls or points admitted against the board's shared ceiling.
    shared: dict[str, int] = field(default_factory=dict)
    #: Calls or points admitted against an allowance of a scope's own.
    own: dict[str, int] = field(default_factory=dict)
    #: Reads the shared ceiling refused.
    refused: dict[str, int] = field(default_factory=dict)
    #: Reads a scope's own allowance refused, per ``scope/resource``: a section may open several.
    refused_own: dict[str, int] = field(default_factory=dict)
    #: Each row that quotes a refusal of the shared ceiling, and its grade.
    rows: dict[str, str] = field(default_factory=dict)
    #: The same for a refusal of a scope's own allowance.
    rows_own: dict[str, str] = field(default_factory=dict)


@dataclass
class SpendLedger:
    """One run's spend per section, in the order the sections ran."""

    section: str = OUTSIDE
    sections: dict[str, SectionSpend] = field(default_factory=dict)

    def of(self, name: str) -> SectionSpend:
        return self.sections.setdefault(name, SectionSpend())

    def spend(self, resource: str, count: int, *, own: bool) -> None:
        here = self.of(self.section)
        booked = here.own if own else here.shared
        booked[resource] = booked.get(resource, 0) + count

    def refuse(self, resource: str, scope: str | None = None) -> None:
        """Book one refused read: of the shared ceiling, or of the own allowance of ``scope``."""
        here = self.of(self.section)
        booked, key = (here.refused, resource) if scope is None else (here.refused_own, f"{scope}/{resource}")
        booked[key] = booked.get(key, 0) + 1

    @contextmanager
    def booked(self, name: str) -> Iterator[None]:
        """Book what runs inside on section ``name``, which is in the ledger even when it reads nothing."""
        self.of(name)
        self.section = name
        try:
            yield
        finally:
            self.section = OUTSIDE

    def note_rows(self, name: str, rows: Sequence[Row]) -> None:
        """Keep each of the section's rows whose value or proof quotes a refusal, by the limit that refused."""
        here = self.of(name)
        for held, refusal in ((here.rows, SHARED_REFUSAL), (here.rows_own, OWN_REFUSAL)):
            held.update({row.id: row.status.value for row in rows
                         if any(refusal.search(text) for text in (row.value, *row.evidence))})

    def to_json(self) -> dict[str, object]:
        return {name: asdict(spend) for name, spend in self.sections.items()}


def run_order(names: Sequence[str]) -> list[str]:
    """``names`` with the ledger's own section last: it reports what the others spent."""
    return [name for name in names if name != SECTION] + [name for name in names if name == SECTION]


def counts_of(raw: object, what: str) -> dict[str, int]:
    """A JSON object of counts, or a ``ValueError`` naming ``what``: a damaged count is never read as zero."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"{what} is {raw!r}, not an object of counts")
    out: dict[str, int] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{what} holds {key!r}: {value!r}, not a count")
        out[key] = value
    return out


def _grades_of(raw: object, what: str) -> dict[str, str]:
    """A JSON object of row grades, or a ``ValueError`` naming ``what``."""
    if not isinstance(raw, Mapping) or not all(isinstance(text, str) for pair in raw.items() for text in pair):
        raise ValueError(f"{what} is {raw!r}, not a grade per row")
    return dict(raw)


def read_sections(raw: object) -> dict[str, SectionSpend]:
    """:meth:`SpendLedger.to_json` read back; a ledger that is absent or of another shape is a named ``ValueError``."""
    if not isinstance(raw, Mapping) or not raw:
        raise ValueError(f"`by_section` is {raw!r}, not the calls of each section")
    out: dict[str, SectionSpend] = {}
    for name, entry in raw.items():
        if not isinstance(entry, Mapping):
            raise ValueError(f"`by_section.{name}` is {entry!r}, not an object")
        rows, rows_own = (_grades_of(entry.get(key), f"`by_section.{name}.{key}`") for key in ("rows", "rows_own"))
        shared, own, refused, refused_own = (counts_of(entry.get(key), f"`by_section.{name}.{key}`")
                                             for key in ("shared", "own", "refused", "refused_own"))
        out[str(name)] = SectionSpend(shared, own, refused, refused_own, rows, rows_own)
    return out
