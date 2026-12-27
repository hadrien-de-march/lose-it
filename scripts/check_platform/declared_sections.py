"""The sections a repository adds to its own board: ``check_platform.sections`` of its ``.hstack.yaml``.

``check_platform.sections.SECTIONS`` holds the sections every board has. A repository that measures something of its
own declares it instead of copying the board: a module under its ``scripts/`` exposing ``collect(ctx) -> list[Row]``,
and one entry naming it. :func:`board_registry` is the built-in registry with those entries added; with none declared
it is the built-in registry, name for name and in the same order.

A declared module is imported when its section runs, never before: one that is missing or broken is that section's ONE
UNKNOWN row, naming the module and the cause, and every other section still runs. It is timed, bounded and archived
like a built-in section.

``hstack sync`` validated the entries (``hstack.check_platform_sections``); this reader refuses a hand-edited file.
"""

from __future__ import annotations

import importlib
import re
import signal
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from itertools import chain, count
from pathlib import Path
from typing import TYPE_CHECKING

from check_platform.rows import BOARD_COMMAND, MeasureError, Row, Status, unknown_row

if TYPE_CHECKING:
    from check_platform.context import Context

    Collector = Callable[[Context], list[Row]]

_NAME = re.compile(r"[a-z][a-z0-9_]*")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MODULE = re.compile(rf"{_IDENTIFIER.pattern}(?:\.{_IDENTIFIER.pattern})*")
#: ``SectionClock.on_signals`` ends a stopped board with these codes; any other exit is the module's own.
_STOPPED = (128 + signal.SIGTERM, 128 + signal.SIGINT)


class SectionError(ValueError):
    """The declared sections do not fit the built-in ones: a name taken twice, or an unknown ``before``."""


@dataclass(frozen=True)
class DeclaredSection:
    """One section of the repository's own."""

    name: str  #: the ``--section`` value and the heading the board prints
    module: str  #: importable from ``scripts/``, which the wrapper puts on the path
    collector: str = "collect"  #: the module's function: ``(ctx) -> list[Row]``
    before: str | None = None  #: the section it is printed and run just before; ``None``: after every other one

    @property
    def reference(self) -> str:
        return f"{self.module}:{self.collector}"

    @property
    def command(self) -> str:
        return f"{BOARD_COMMAND} --section {self.name}"


def read_sections(payload: Mapping[str, object], path: Path, error: type[Exception]) -> tuple[DeclaredSection, ...]:
    """``sections``: a list of ``{name, module, collector, before}``; absent (none declared, or an older render) is
    none."""
    raw = payload.get("sections", [])
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise error(f"{path}: 'sections' must be a list of objects, got {raw!r}")
    out: list[DeclaredSection] = []
    for item in raw:
        fields = (("name", _NAME), ("module", _MODULE), ("collector", _IDENTIFIER))
        valid = all(isinstance(item.get(key), str) and pattern.fullmatch(item[key]) for key, pattern in fields)
        before = item.get("before")
        if not valid or not (before is None or isinstance(before, str)):
            raise error(f"{path}: a 'sections' entry needs a lower-case 'name', an importable 'module', a function "
                        f"name 'collector' and a section name or null 'before', got {item!r}")
        out.append(DeclaredSection(item["name"], item["module"], item["collector"], before))
    return tuple(out)


def board_registry(built_in: Mapping[str, Collector], declared: Iterable[DeclaredSection]) -> dict[str, Collector]:
    """Section name to collector, in the order the board prints: ``built_in``, each declared section at its place."""
    names, collectors = list(built_in), dict(built_in)
    for section in declared:
        if section.name in collectors:
            raise SectionError(f"check_platform.sections declares {section.name!r}, which this board already has; "
                               "rename the entry, or delete it when the board's own section replaces it")
        if section.before is not None and section.before not in collectors:
            raise SectionError(f"check_platform.sections places {section.name!r} before {section.before!r}, which is "
                               f"no section declared above it nor one of {list(built_in)}")
        names.insert(len(names) if section.before is None else names.index(section.before), section.name)
        collectors[section.name] = _collector(section)
    return {name: collectors[name] for name in names}


def _collector(section: DeclaredSection) -> Collector:
    """The section's collector; every failure names the declared module, not the board's own package."""

    def collect(ctx: Context) -> list[Row]:
        failed = "(check_platform.sections) cannot be loaded from scripts/:"
        try:
            found = getattr(importlib.import_module(section.module), section.collector)
            if not callable(found):
                raise TypeError(f"{found!r} is no function")
            failed = "raised"
            rows = found(ctx)
        except MeasureError as exc:  # its own command stays the one to rerun
            raise MeasureError(exc.command, f"{section.reference} {failed} {type(exc).__name__}: {exc.detail}") from exc
        except (Exception, SystemExit) as exc:  # becomes the section's one UNKNOWN row
            if isinstance(exc, SystemExit) and exc.code in _STOPPED:
                raise
            raise MeasureError(section.command,
                               f"{section.reference} {failed} {type(exc).__name__}: {exc}") from exc
        if not isinstance(rows, list) or not rows or not all(isinstance(row, Row) for row in rows):
            raise MeasureError(section.command, f"{section.reference} must return a non-empty list of "
                                                f"check_platform.rows.Row, got {rows!r}")
        return rows

    return collect


def without_repeated_ids(board: dict[str, list[Row]], declared: Iterable[DeclaredSection]) -> dict[str, list[Row]]:
    """``board`` with the declared rows whose id another row also has replaced by one UNKNOWN row naming them: the
    archive refuses a whole run that holds an id twice. That row's own id is numbered when a row that stays has it.
    A built-in NA row has no grade here to lose: it gives way to the one declared row of its id."""
    declared = tuple(declared)
    names = {section.name for section in declared}
    own = Counter(row.id for name in names for row in board.get(name, []))
    out = {name: [row for row in rows if name in names or row.status is not Status.NA or own[row.id] != 1]
           for name, rows in board.items()}
    board = dict(out)
    seen = Counter(row.id for rows in board.values() for row in rows)
    taken = {row.id for name, rows in board.items() for row in rows if name not in names or seen[row.id] == 1}
    for section in declared:
        twice = [row for row in board.get(section.name, []) if seen[row.id] > 1]
        if twice:
            named = ", ".join(sorted(f"{row.id} ({row.status.value})" for row in twice))
            cause = MeasureError(section.command, f"{section.reference} repeats row ids of this board: {named}")
            wanted = f"{section.name}_section"
            free = next(name for name in chain([wanted], (f"{wanted}_{n}" for n in count(2))) if name not in taken)
            taken.add(free)
            out[section.name] = [row for row in board[section.name] if seen[row.id] == 1] + [
                unknown_row(free, section.name, "row ids no other row of the board has", cause)]
    return out
