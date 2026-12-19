#!/usr/bin/env python3
"""Refuse a backlog table whose ETA cells do not all hold a time.

OPERATOR RULING 2026-11-25, verbatim: "I DO NOT unsderstand the ETA of 1, for the after dep, you have ETA
of the dep and prio of all, give ETA consequently", then "set a rule so that it is done properly in the
future". The "backlog" trigger of the managed rules block states the rule: a row another session, pool or
batch runs prints its owner's stated ETA tagged ``ext``; a row that depends on others prints the time its
dependencies and its rank give, tagged ``dep`` (``≥`` when an input is an earliest date). "external",
"after <it>" and "no ETA" are unfilled cells, and this check fails on them.

Input: a Markdown backlog table (a file, or ``-`` for stdin). The columns are found by header name:
``ETA`` is required; ``#`` names the row and ``Item`` labels it when present. A row whose ``#`` cell starts
with ``Σ`` is a total and is exempt.

An accepted cell is, in order: an optional ``ext`` or ``dep`` tag, an optional ``≥`` (or ``>=``), then a time
(``YYYY-MM-DD HH:MM``, ``YYYY-MM-DD``, ``MM-DD HH:MM`` or ``HH:MM``) that names a real date and clock time,
then optionally ``Paris`` and a ``[J]``/``[M]`` measured-or-judged tag. A full date and clock time followed by
``Paris`` must be a Paris instant that exists (not in the spring-forward gap). Bold or code markers around the cell
are ignored. Only the first table is read: its header line, the separator line right below it, then the rows up
to its first line that does not start with ``|``. An escaped pipe (``\\|``) inside a cell is cell content.

Exit 0 when every row's ETA holds a time, 1 with one line per refused row naming its id, item and cell,
2 on an unreadable table (a read or UTF-8 decode error, no table, no separator under its header) or a missing
ETA column.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_TIME = r"(?:\d{4}-\d{2}-\d{2}(?:[ T]\d{1,2}:\d{2})?|\d{2}-\d{2} \d{1,2}:\d{2}|\d{1,2}:\d{2})"
ETA_CELL_RE = re.compile(
    rf"^(?:(?P<tag>ext|dep)\s+)?(?:(?:≥|>=)\s*)?(?P<time>{_TIME})(?:\s+(?P<paris>Paris))?(?:\s*\[(?:J|M)\])?$"
)
_DECORATION = "*`_ "
PARIS_ZONE = "Europe/Paris"
# A pipe after an even number of backslashes (none included) delimits cells; after an odd number it is escaped.
_CELL_DELIMITER = re.compile(r"(?<!\\)((?:\\\\)*)\|")
TOTAL_MARK = "Σ"


class BacklogTableError(ValueError):
    """The input is not a readable backlog table (no table, or no ETA column)."""


@dataclass(frozen=True)
class Refusal:
    """One data row whose ETA cell does not hold a time."""

    row_id: str
    item: str
    cell: str

    def line(self) -> str:
        """The refusal as one line naming the row, its item and the offending cell."""
        return f"row {self.row_id or '?'} ({self.item or 'no Item column'}): ETA cell {self.cell!r} is not a time"


def split_row(line: str) -> list[str]:
    """The stripped cells of one Markdown table line, outer pipes dropped.

    An escaped pipe ``\\|`` stays inside its cell: splitting on every pipe moved the ETA column of a row whose
    Item held ``A \\| B`` (hstack#4964).
    """
    body = line.strip()
    cells: list[str] = []
    start = 0
    for delimiter in _CELL_DELIMITER.finditer(body):
        cells.append(body[start : delimiter.end(1)])
        start = delimiter.end()
    cells.append(body[start:])
    if body.startswith("|"):
        cells = cells[1:]
    if len(cells) > 1 and start == len(body):
        cells = cells[:-1]
    return [cell.strip() for cell in cells]


def _is_separator(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-+:?", cell) for cell in cells)


def table_rows(text: str) -> tuple[list[str], list[list[str]]]:
    """The header cells and the data rows of the first Markdown table in ``text``.

    The table ends at its first line that does not start with ``|``. A later summary table has columns of its own
    and was graded against the backlog's ETA column (ToDoVibeManager #107, hstack#4974). Only the line right under
    the header is the separator: a data row such as ``| --- | |`` used to be dropped as one, so its empty ETA
    passed (hstack#4964). A missing separator names the physical line under the header, prose included, or the
    end of input (hstack#5232).
    """
    source_lines = text.splitlines()
    lines: list[str] = []
    header_index = 0
    for index, line in enumerate(source_lines):
        if line.strip().startswith("|"):
            if not lines:
                header_index = index
            lines.append(line)
        elif lines:
            break
    if not lines:
        raise BacklogTableError("no Markdown table found (no line starts with '|')")
    header = split_row(lines[0])
    separator = split_row(lines[1]) if len(lines) > 1 else []
    if len(separator) != len(header) or not _is_separator(separator):
        raise BacklogTableError(
            f"the first table has no separator line under its header: expected {len(header)} cells like '---', "
            f"got {_line_after(source_lines, header_index)}"
        )
    return header, [split_row(line) for line in lines[2:]]


def _line_after(source_lines: list[str], header_index: int) -> str:
    """The physical line right under the header, numbered from 1, or ``end of input`` when there is none."""
    index = header_index + 1
    if index < len(source_lines):
        return f"line {index + 1}: {source_lines[index].strip()!r}"
    return "end of input"


def column_index(header: list[str], name: str, *, required: bool) -> int | None:
    """The position of the column named ``name`` (case-insensitive), or None when absent and optional."""
    wanted = name.casefold()
    for index, cell in enumerate(header):
        if cell.strip(_DECORATION).casefold() == wanted:
            return index
    if required:
        raise BacklogTableError(f"the table has no {name!r} column; header is {header!r}")
    return None


def eta_holds_a_time(cell: str) -> bool:
    """True when the ETA cell is a real time, with the optional ``ext``/``dep`` tag and ``≥``."""
    match = ETA_CELL_RE.fullmatch(cell.strip(_DECORATION))
    return match is not None and _real_time(match.group("time"), paris=match.group("paris") is not None)


def _real_time(text: str, *, paris: bool) -> bool:
    """Whether a ``_TIME`` match names a real date and clock time.

    The pattern alone accepted ``2026-02-30`` and ``dep 25:99 Paris`` as resolved ETAs (ShapeVibeManager #163,
    ToDoVibeManager #107, hstack#4974). A month-day with no year is read in a leap year, so ``02-29`` stays possible.
    A dated ``Paris`` clock time must exist in Paris: ``2026-03-29 02:30 Paris`` falls in the spring-forward gap
    (hstack#5062). A cell without ``Paris`` or without a year gets no zone or year inferred.
    """
    parts = text.replace("T", " ").split(" ")
    date = parts[0] if "-" in parts[0] else None
    clock = parts[-1] if ":" in parts[-1] else None
    try:
        if date is not None:
            datetime.strptime(date if len(date) == 10 else f"2000-{date}", "%Y-%m-%d")
        if clock is not None:
            datetime.strptime(clock, "%H:%M")
    except ValueError:
        return False
    if paris and date is not None and len(date) == 10 and clock is not None:
        return _paris_instant_exists(datetime.strptime(f"{date} {clock}", "%Y-%m-%d %H:%M"))
    return True


def _paris_instant_exists(local: datetime) -> bool:
    """Whether a naive Paris wall-clock time exists (False in a spring-forward gap).

    PEP 495: in a gap the first fold carries the earlier, smaller offset; in a fall-back overlap the larger one;
    elsewhere both folds agree. Comparing offsets never converts to UTC, so ``0001-01-01 00:00 Paris`` cannot overflow.
    The zone is loaded here, not at import: a host without IANA data still checks zone-free ETAs, and a dated
    ``Paris`` ETA there exits 2 naming the zone instead of passing unchecked.
    """
    try:
        zone = ZoneInfo(PARIS_ZONE)
    except ZoneInfoNotFoundError as exc:
        stamp = f"{local:%Y-%m-%d %H:%M}"
        raise BacklogTableError(f"cannot check the Paris ETA {stamp}: no {PARIS_ZONE} zone data ({exc})") from exc
    first = local.replace(tzinfo=zone, fold=0).utcoffset()
    second = local.replace(tzinfo=zone, fold=1).utcoffset()
    if first is None or second is None:
        raise BacklogTableError(f"{PARIS_ZONE} gave no UTC offset for {local:%Y-%m-%d %H:%M}")
    return first >= second


def _cell(row: list[str], index: int | None) -> str:
    if index is None or index >= len(row):
        return ""
    return row[index]


def refusals(text: str) -> list[Refusal]:
    """Every non-total data row of the table whose ETA cell is not a time."""
    header, rows = table_rows(text)
    eta = column_index(header, "ETA", required=True)
    row_id = column_index(header, "#", required=False)
    item = column_index(header, "Item", required=False)
    found: list[Refusal] = []
    for row in rows:
        ident = _cell(row, row_id).strip(_DECORATION)
        if ident.startswith(TOTAL_MARK):
            continue
        cell = _cell(row, eta)
        if not eta_holds_a_time(cell):
            found.append(Refusal(row_id=ident, item=_cell(row, item), cell=cell))
    return found


def _read(source: str) -> str:
    """The table text; a read or UTF-8 decode error names the source (hstack#4964: byte 0xFF gave a traceback)."""
    label = "stdin" if source == "-" else source
    try:
        if source == "-":
            # Bytes decoded strictly here: the text stream's own error handler may replace 0xFF silently.
            # An in-memory text stream (io.StringIO) has no bytes behind it and already holds decoded text.
            raw = getattr(sys.stdin, "buffer", None)
            return sys.stdin.read() if raw is None else raw.read().decode("utf-8")
        return Path(source).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BacklogTableError(f"cannot read the backlog table {label}: {exc}") from exc


def main(argv: list[str] | None = None) -> int:
    """CLI: exit 0 clean, 1 with one line per refused row, 2 on an unreadable table."""
    parser = argparse.ArgumentParser(description="Refuse backlog rows whose ETA cell is not a time.")
    parser.add_argument("table", help="Markdown backlog table file, or - for stdin")
    args = parser.parse_args(argv)
    try:
        found = refusals(_read(args.table))
    except BacklogTableError as exc:
        print(f"backlog_eta_cells: {exc}", file=sys.stderr)
        return 2
    for refusal in found:
        print(f"FAIL {refusal.line()}")
    if found:
        print(f"backlog_eta_cells: {len(found)} row(s) without a time in the ETA cell", file=sys.stderr)
        return 1
    print("backlog_eta_cells: every ETA cell holds a time")
    return 0


if __name__ == "__main__":
    sys.exit(main())
