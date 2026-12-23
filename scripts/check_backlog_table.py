#!/usr/bin/env python3
"""Refuse a backlog table that breaks the "backlog" trigger rules of the managed rules block.

Four generic cores, each one rule of the trigger, read from a Markdown table by header name:

* ``no_zero``: no cost cell (``CPU-h``, ``AI %``, ``Cost``) is 0, empty or a dash (nothing is free); no ``Value``
  is 0, a dash or "decides" unless the row names its basis, ``confirmed_already`` or ``measured_no_gain``.
* ``started``: a row whose ``State`` reads running or started prints its cost cells as ``remaining / total``,
  with remaining at most total.
* ``ai_value``: when AI binds (a table with an ``AI %`` column, or ``--ai-binds yes``), the table has a
  ``Value/AI%`` column and every row with AI above 0 fills it with a number.
* ``owner_eta``: every ETA cell holds a time (``backlog_eta_cells.py`` decides what a time is); a row whose
  ``State`` says ``depends on`` carries the ``dep`` tag and a row run by another owner (``external``, ``ext``,
  ``blocked``) carries the ``ext`` tag.

A row whose ``#`` cell starts with ``Σ`` is a total and is exempt. Only the first table is read.

Exit 0 when every core passes, 1 with one ``FAIL <core> row <id> (<item>): <why>`` line per defect, 2 on an
unreadable table or a missing required column (never a pass).
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backlog_eta_cells as eta  # noqa: E402

BASES = ("confirmed_already", "measured_no_gain")
COST_COLUMNS = ("CPU-h", "AI %", "Cost")
DASHES = {"", "-", "—", "–", "n/a", "none"}
NUMBER = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
EXT_WORDS = re.compile(r"\b(?:external|ext|blocked)\b|blocked[¹²³⁴⁵⁶⁷⁸⁹]", re.IGNORECASE)
DEP_WORDS = re.compile(r"depends on", re.IGNORECASE)
STARTED_WORDS = re.compile(r"\b(?:running|started)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Row:
    """One data row: its id, its Item label and its cells by lower-cased header name."""

    ident: str
    item: str
    cells: dict[str, str]

    def get(self, name: str) -> str:
        return self.cells.get(name.casefold(), "")


@dataclass(frozen=True)
class Defect:
    """One refused row: the core that refused it, the row and the reason."""

    core: str
    row: Row
    why: str

    def line(self) -> str:
        return f"FAIL {self.core} row {self.row.ident or '?'} ({self.row.item or 'no Item column'}): {self.why}"


def read_rows(text: str) -> tuple[list[str], list[Row]]:
    """The header names and the non-total rows of the first table."""
    header, raw = eta.table_rows(text)
    names = [cell.strip(eta._DECORATION).casefold() for cell in header]
    rows: list[Row] = []
    for cells in raw:
        padded = cells + [""] * (len(names) - len(cells))
        by_name = {name: padded[i].strip() for i, name in enumerate(names)}
        ident = by_name.get("#", "").strip(eta._DECORATION)
        if ident.startswith(eta.TOTAL_MARK):
            continue
        rows.append(Row(ident, by_name.get("item", ""), by_name))
    return names, rows


def first_number(cell: str) -> float | None:
    """The first number of a cell, the REMAINING part of ``remaining / total``; None when there is none."""
    match = NUMBER.search(cell.replace("$", ""))
    return float(match.group().replace(",", "")) if match else None


def numbers(cell: str) -> list[float]:
    return [float(m.group().replace(",", "")) for m in NUMBER.finditer(cell.replace("$", ""))]


def no_zero(names: list[str], rows: list[Row]) -> list[Defect]:
    """No cost cell is 0 or a dash; no Value is 0, a dash or "decides" without a stated basis."""
    found: list[Defect] = []
    costs = [c for c in COST_COLUMNS if c.casefold() in names]
    for row in rows:
        for column in costs:
            cell = row.get(column).strip(eta._DECORATION)
            if cell.lower() in DASHES or first_number(cell) == 0:
                found.append(Defect("no_zero", row, f"{column} cell {cell!r} is 0 or empty: nothing is free"))
        if "value" in names and not any(basis in " ".join(row.cells.values()) for basis in BASES):
            value = row.get("value").strip(eta._DECORATION)
            if value.lower() in DASHES | {"decides"} or first_number(value) == 0:
                why = f"Value {value!r} has no confirmed_already or measured_no_gain basis"
                found.append(Defect("no_zero", row, why))
    return found


def started(names: list[str], rows: list[Row]) -> list[Defect]:
    """A running or started row prints its cost cells as ``remaining / total``, one number on each side of
    one slash, with remaining <= total."""
    found: list[Defect] = []
    costs = [c for c in ("CPU-h", "AI %") if c.casefold() in names]
    for row in rows:
        if not STARTED_WORDS.search(row.get("state")):
            continue
        for column in costs:
            cell = row.get(column).strip(eta._DECORATION)
            sides = [numbers(part) for part in cell.split("/")]
            if len(sides) != 2 or any(len(side) != 1 for side in sides):
                why = f"{column} cell {cell!r} of a started row is not 'remaining / total'"
                found.append(Defect("started", row, why))
            elif sides[0][0] > sides[1][0]:
                found.append(Defect("started", row, f"{column} cell {cell!r}: remaining is above total"))
    return found


def ai_value(names: list[str], rows: list[Row], ai_binds: str = "auto") -> list[Defect]:
    """When AI binds, a Value/AI% column exists and holds a number on every row with AI above 0."""
    binds = ai_binds == "yes" or (ai_binds == "auto" and "ai %" in names)
    if not binds:
        return []
    if "value/ai%" not in names:
        return [Defect("ai_value", Row("", "(table)", {}), "AI binds but the table has no 'Value/AI%' column")]
    found: list[Defect] = []
    for row in rows:
        ai = first_number(row.get("ai %")) if "ai %" in names else None
        if (ai is None or ai > 0) and first_number(row.get("value/ai%")) is None:
            why = f"Value/AI% cell {row.get('value/ai%')!r} holds no number beside AI {ai}"
            found.append(Defect("ai_value", row, why))
    return found


def owner_eta(names: list[str], rows: list[Row]) -> list[Defect]:
    """Every ETA cell holds a time, tagged ``dep`` for a dependent row and ``ext`` for an owner's row."""
    if "eta" not in names:
        raise eta.BacklogTableError(f"the table has no 'ETA' column; header is {names!r}")
    found: list[Defect] = []
    for row in rows:
        cell = row.get("eta")
        if not eta.eta_holds_a_time(cell):
            found.append(Defect("owner_eta", row, f"ETA cell {cell!r} is not a time"))
            continue
        tag = (cell.strip(eta._DECORATION).split() or [""])[0]
        state = row.get("state")
        if DEP_WORDS.search(state) and tag != "dep":
            found.append(Defect("owner_eta", row, f"ETA cell {cell!r} of a dependent row lacks the 'dep' tag"))
        elif EXT_WORDS.search(state) and not DEP_WORDS.search(state) and tag != "ext":
            found.append(Defect("owner_eta", row, f"ETA cell {cell!r} of an owner's row lacks the 'ext' tag"))
    return found


def all_defects(text: str, ai_binds: str = "auto") -> list[Defect]:
    """Every defect of every core over the first table; raises BacklogTableError on an unreadable table."""
    names, rows = read_rows(text)
    cores: list[Callable[[list[str], list[Row]], list[Defect]]] = [no_zero, started, owner_eta]
    found = [d for core in cores for d in core(names, rows)]
    return found + ai_value(names, rows, ai_binds)


def main(argv: list[str] | None = None) -> int:
    """CLI: exit 0 clean, 1 with a line per defect, 2 on an unreadable table."""
    parser = argparse.ArgumentParser(description="Refuse a backlog table that breaks the backlog trigger rules.")
    parser.add_argument("table", help="Markdown backlog table file, or - for stdin")
    parser.add_argument(
        "--ai-binds", choices=("auto", "yes", "no"), default="auto",
        help="require Value/AI%% (auto: when an 'AI %%' column exists)",
    )
    args = parser.parse_args(argv)
    try:
        found = all_defects(eta._read(args.table), args.ai_binds)
    except eta.BacklogTableError as exc:
        print(f"check_backlog_table: {exc}", file=sys.stderr)
        return 2
    for defect in found:
        print(defect.line())
    if found:
        print(f"check_backlog_table: {len(found)} defect(s)", file=sys.stderr)
        return 1
    print("check_backlog_table: every core passes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
