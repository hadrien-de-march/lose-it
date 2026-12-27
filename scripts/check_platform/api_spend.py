"""Section ``api_budget``: which section spent the board's GitHub call budget, and which rows a ceiling starved.

One row, ``api_board_ceiling`` (qtp-reference-2026-12 row n15), read from the ledger the board keeps of its own calls
(``api_ledger.py``); it makes no GitHub call. Without it, a run whose ceiling ran out shows many UNKNOWN rows, each
naming the ceiling and none naming the section that had spent it.

* FAIL: the board's shared ceiling refused a read. The value names the starved sections and rows, the spend against
  each ceiling, and the biggest spenders of the resource that ran out: the first is the section to look at first.
* WARN: only a scope's own allowance (``CallBudget.allowance``) refused a read; the other sections lost nothing.
* PASS: neither refused a read, with the same spend, so the margin is visible before it is gone.
* UNKNOWN: no ledger can be read. A missing ledger is never a spend of zero.

The ledger is this run's own, and ``cli.collect_sections`` collects this section last. A run in which no section sent or
was refused a read (``--offline``, this section alone, or every answer from the cache) has not measured what a board
costs (:func:`_measured`). It never stands for one, live or archived: the row reads the newest full online reading of
the archive that did measure it, names it, and holds it to the age bound of the ``--kpi`` answer. The account's quota floor (``gh_quota_floor.py``) is another limit: the
``gh_rest_floor`` row grades what it refuses.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from check_platform import archive, kpi, kpi_config, weekly_freshness
from check_platform.api_budget import CORE_ENV, GRAPHQL_ENV, RESOURCES, budget_of
from check_platform.api_ledger import OUTSIDE, SECTION, SectionSpend, counts_of, read_sections
from check_platform.context import Context, guarded, parse_instant, state_dir
from check_platform.rows import BOARD_COMMAND, MeasureError, Row, Status

PLACE: Final = 10
ROW: Final = "api_board_ceiling"
TARGET: Final = "no GitHub read refused by the board's own call ceilings"
#: How many of the biggest spenders, and of the starved rows, the value names; the evidence holds every one.
TOP: Final = 4


@dataclass(frozen=True)
class Reading:
    """One run's ledger, its ceilings, and which run it is."""

    sections: dict[str, SectionSpend]
    limits: dict[str, int]
    source: str


@dataclass(frozen=True)
class Starved:
    """The reads one kind of limit refused, per resource (an own allowance: ``scope/resource``) and per section, and
    the rows that quote its refusal."""

    resources: Counter[str]
    sections: Counter[str]
    rows: tuple[str, ...]

    def __str__(self) -> str:
        sections = ", ".join(f"{name} {count}" for name, count in self.sections.items())
        more = f" and {len(self.rows) - TOP} more" if len(self.rows) > TOP else ""
        return f"reads of: {sections}; rows: {', '.join(self.rows[:TOP])}{more}"


def _measured(sections: Mapping[str, SectionSpend]) -> bool:
    """Whether a section of the run sent or was refused a read. The ledger names every section that ran, one served
    from the cache too, so a name in it proves no read; and a read made outside any section is no section's cost."""
    return any(spend.shared or spend.own or spend.refused or spend.refused_own
               for name, spend in sections.items() if name != OUTSIDE)


def _budget(folder: Path, held: dict[str, object]) -> tuple[dict[str, SectionSpend], object]:
    """The calls per section of one archived reading, and its ceilings as archived."""
    calls = archive.read_snapshot(folder, held).get("github_calls")
    budget = calls.get("budget") if isinstance(calls, dict) else None
    if not isinstance(budget, dict) or "by_section" not in budget:
        raise ValueError(f"the archived reading {held['archive']} holds no calls per section: a board older "
                         "than this row wrote it, or its reader had no call budget")
    return read_sections(budget["by_section"]), budget.get("limits")


def _newest_measured(ctx: Context, folder: Path) -> Reading:
    """The newest full online reading that measured a cost. Only one served from the cache is passed over: a stale or
    a damaged one stops the search, so an older reading never hides it."""
    cached = 0
    for held in reversed(weekly_freshness.full_online_readings(ctx, folder)):
        when = parse_instant(str(held["timestamp"]))
        # Another board may complete a reading after this run read its clock.
        now = ctx.now if when <= ctx.now else max(ctx.now, datetime.now(UTC))
        stale = kpi.staleness(when, now, kpi_config.load(), ctx.board.timezone)
        if stale:
            raise ValueError(stale if not cached else f"the {cached} newest full online readings were served from the "
                             f"cache, and the one before them, of {ctx.when(when)}, is too old")
        sections, limits = _budget(folder, held)
        if _measured(sections):
            return Reading(sections, counts_of(limits, "`limits`"),
                           f"archived reading of {ctx.when(when)}, {held['archive']}")
        cached += 1
    raise ValueError(f"{folder} holds no completed full-board online reading"
                     + (f" that sent a GitHub read: all {cached} were served from the cache" if cached else ""))


def _archived(ctx: Context) -> Reading:
    """:func:`_newest_measured`, or a named :class:`MeasureError`."""
    try:
        return _newest_measured(ctx, archive.directory(state_dir(ctx.board, ctx.home)))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MeasureError(kpi.ARCHIVE_COMMAND, f"no call ledger to read: {exc}") from exc


def read(ctx: Context) -> Reading:
    """This run's ledger once a section sent or was refused a read, else the archive's."""
    budget = budget_of(ctx.gh)
    if ctx.offline or (budget is not None and not _measured(budget.ledger.sections)):
        return _archived(ctx)
    if budget is None:
        raise MeasureError(BOARD_COMMAND, "no call ledger to read: this run's GitHub reader has no call budget")
    return Reading({name: spend for name, spend in budget.ledger.sections.items() if name != SECTION},
                   dict(budget.limits), "this run")


def _spenders(reading: Reading, resource: str) -> list[tuple[str, int]]:
    """The sections that spent the shared ceiling of ``resource``, the biggest first."""
    spent = [(name, spend.shared[resource]) for name, spend in reading.sections.items() if spend.shared.get(resource)]
    return sorted(spent, key=lambda pair: (-pair[1], pair[0]))


def _spent(reading: Reading, resource: str) -> str:
    """``spent: core 1200 of 1200, graphql 21 of 400; most core: host 812, ci 300``, then which run it is."""
    totals = ", ".join(f"{name} {sum(count for _section, count in _spenders(reading, name))} of {reading.limits[name]}"
                       for name in RESOURCES)
    most = ", ".join(f"{name} {count}" for name, count in _spenders(reading, resource)[:TOP])
    return f"spent: {totals}; most {resource}: {most or 'none'} [{reading.source}]"


def _starved(refused: Mapping[str, tuple[Mapping[str, int], Mapping[str, str]]]) -> Starved | None:
    """``refused`` (section to its refused reads and the rows that quote them) summed; ``None`` when none was."""
    resources: Counter[str] = Counter()
    sections: Counter[str] = Counter()
    rows: list[str] = []
    for name, (counts, quoting) in refused.items():
        if not sum(counts.values()):
            continue
        resources.update(counts)
        sections[name] = sum(counts.values())
        rows += ([f"{row_id} ({grade})" for row_id, grade in quoting.items()]
                 or [f"none of {name} quotes the refusal"])
    return Starved(resources, sections, tuple(rows)) if sections else None


def _line(name: str, spend: SectionSpend) -> str:
    """One section's evidence: its spend, its own allowance's, what was refused, and the rows that quote a refusal."""
    parts = [", ".join(f"{resource} {spend.shared.get(resource, 0)}" for resource in RESOURCES)]
    for words, counts in (("own allowance", spend.own), ("refused", spend.refused),
                          ("refused by its own allowance", spend.refused_own)):
        if counts:
            parts.append(f"{words}: " + ", ".join(f"{resource} {count}" for resource, count in sorted(counts.items())))
    if quoting := {**spend.rows, **spend.rows_own}:
        parts.append("rows: " + ", ".join(f"{row_id} ({grade})" for row_id, grade in quoting.items()))
    if (spend.refused and not spend.rows) or (spend.refused_own and not spend.rows_own):
        parts.append(f"no row quotes the {'ceiling' if spend.refused and not spend.rows else 'allowance'}'s refusal, "
                     "so one may show less, or an older answer")
    return f"{name}: {'; '.join(parts)}"


def _evidence(reading: Reading) -> tuple[str, ...]:
    """Which run it is, then every section that spent or was refused anything, the biggest core spender first."""
    order = sorted(reading.sections.items(),
                   key=lambda pair: (*(-pair[1].shared.get(resource, 0) for resource in RESOURCES), pair[0]))
    return (reading.source, *(_line(name, spend) for name, spend in order
                              if spend.shared or spend.own or spend.refused or spend.refused_own))


def _shared_row(reading: Reading, starved: Starved) -> Row:
    """FAIL: the spenders are those of the resource that refused the most reads."""
    ran_out = starved.resources.most_common(1)[0][0]
    first = next((name for name, _count in _spenders(reading, ran_out)), next(iter(starved.sections)))
    knob = CORE_ENV if ran_out == "core" else GRAPHQL_ENV
    value = (f"the shared {' and '.join(sorted(starved.resources))} ceiling refused {starved}; "
             f"{_spent(reading, ran_out)}")
    return Row(ROW, SECTION, Status.FAIL, value, TARGET, _evidence(reading),
               f"look at section {first} first and cut its {ran_out} reads: share one listing between its rows, page a "
               f"listing instead of one read per item, or cache a settled answer; raise {knob} only on a measured need")


def _own_row(reading: Reading, starved: Starved) -> Row:
    first, ran_out = starved.sections.most_common(1)[0][0], ", ".join(sorted(starved.resources))
    return Row(ROW, SECTION, Status.WARN,
               f"a scope's own allowance ({ran_out}) refused {starved}; {_spent(reading, 'core')}",
               TARGET, _evidence(reading),
               f"look at section {first} first: cut the reads of its scope whose allowance ran out, or raise that "
               "allowance in the section's module on a measured need")


def row(reading: Reading) -> Row:
    """The one row; the module docstring gives its grades."""
    missing = [name for name in RESOURCES if name not in reading.limits]
    if missing:
        raise MeasureError(kpi.ARCHIVE_COMMAND, f"no call ledger to read: {reading.source} names no ceiling for "
                           f"{', '.join(missing)}")
    shared = _starved({name: (spend.refused, spend.rows) for name, spend in reading.sections.items()})
    if shared is not None:
        return _shared_row(reading, shared)
    own = _starved({name: (spend.refused_own, spend.rows_own) for name, spend in reading.sections.items()})
    if own is not None:
        return _own_row(reading, own)
    return Row(ROW, SECTION, Status.PASS, f"the board's ceilings refused no read; {_spent(reading, 'core')}", TARGET,
               _evidence(reading))


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: row(read(ctx)))
