"""The markdown TABLE rules: what counts as a row, and what would be lost.

Split out of ``_ci_audit_body_shape`` when that file crossed the 400-line
budget (agent-review MEDIUM on #1604), the same way that file was split out
of ``_ci_audit_helpers`` before it. The seam is the one the shape rules
already had: a body is judged either against a markdown TABLE -- every line
a row, no line wide enough to lose cells -- or against prose and fences.
This module is the table half and imports nothing from the other.

``_ci_audit_body_shape`` re-exports these names, so no caller has to know
there is another file.

NOT a public API: the only supported call site is ``ci_audit_fragments.py``.
"""

from __future__ import annotations

import re

# Columns of leading whitespace at which CommonMark stops reading a line
# as ordinary content and opens an indented code block. Fixed by the
# spec, not a policy of ours.
_CODE_BLOCK_INDENT = 4


def _table_body_reason(section: str, body: str) -> str | None:
    """Why a table-row body is unfoldable. EVERY line must be a row.

    Not just every non-empty line: an internal blank line ends the
    markdown table, so the rows after it render as loose text — the
    silent landmine loss these checks exist to prevent.

    Nor just every line whose first non-space character is a pipe.
    CommonMark opens an INDENTED CODE BLOCK at four columns, so a row
    indented that far stops extending the table and renders as literal
    text inside a code box — the same silent loss wearing a disguise
    that ``lstrip()`` cannot see (review of hstack#1604).

    How WIDE a row may be is not judged here: that depends on the table it
    is folded into, which only the fold can see. ``over_wide_row_reason``
    answers it once the destination width is known.
    """
    for line in body.splitlines():
        if line.strip() and is_table_row(line):
            continue
        observed = _unfoldable_line_description(line)
        return (
            f"a '{section}' fragment is folded into a markdown table, so EVERY line "
            "must be a table row starting with '|' at fewer than "
            f"{_CODE_BLOCK_INDENT} columns of indent — a blank line ENDS the table, "
            "and that much indent opens a code block instead of extending it, either "
            f"way losing every row that follows; got {observed}"
        )
    return None


# A GFM table delimiter row: the ``|---|---|`` line that MUST sit under the
# header. Its presence is what makes the lines around it a table at all, and
# it is the only unambiguous marker of one -- which is why locating the table
# by it replaced four rounds of guessing whether a pipe-prefixed line counted
# (review of hstack#1604).
_DELIMITER_CELL = r":?-{1,}:?"
_DELIMITER_RE = re.compile(rf"^\|?\s*{_DELIMITER_CELL}\s*(\|\s*{_DELIMITER_CELL}\s*)*\|?$")


def is_table_delimiter(line: str) -> bool:
    """Whether ``line`` is the ``|---|---|`` row that DEFINES a table.

    GFM requires it: a run of pipe-prefixed lines with no delimiter row is
    not a table, it is paragraph text that happens to contain pipes. Earlier
    revisions asked "does this line look like a row?" and were wrong four
    times in a row -- an indented example, a code block, a fenced sample, a
    prose line quoting the row shape. The delimiter is not a heuristic.
    """

    if _indent_columns(line) >= _CODE_BLOCK_INDENT:
        return False
    stripped = line.strip()
    return "-" in stripped and _DELIMITER_RE.match(stripped) is not None


def is_table_row(line: str) -> bool:
    """Whether markdown reads ``line`` as a row EXTENDING a table.

    Both halves of this tool ask the question and both must answer it the
    same way. Validation asks it of a fragment body; folding asks it of the
    document, to find where the existing table ends. Folding kept the
    ``lstrip()`` test after validation was fixed, so a four-column-indented
    pipe line in a CommonMark code EXAMPLE counted as the table -- and a
    landmine row was inserted after that code line, as loose text, while the
    real table below went unextended (review of hstack#1604).
    """

    return _indent_columns(line) < _CODE_BLOCK_INDENT and line.lstrip().startswith("|")


def table_cell_count(line: str) -> int:
    """How many cells GFM reads in this row.

    The leading and trailing pipes are OPTIONAL delimiters of the row, not
    cells, so they are stripped before splitting; what is left is one cell per
    remaining pipe boundary. Escaped pipes are not separators, and a row that
    uses them is counted with them removed first.

    This exists so a header and its delimiter can be compared, which is what
    makes the pair a TABLE rather than two lines that both begin with a pipe.
    """

    # Scan rather than ``replace("\\|", "")``: that treats every backslash-pipe
    # pair as an escaped pipe, without noticing an escaped BACKSLASH first. In
    # ``a\\|b`` the backslashes escape each other and the pipe IS a separator
    # (2 cells), but the replace consumed the second backslash with the pipe and
    # counted 1 -- so an over-wide row passed validation, lost its surplus cell
    # when rendered into the narrower table, and had its fragment deleted
    # (review of hstack#1604). An escaped character -- whichever it is --
    # contributes no separator, so both pairs simply drop out.
    raw = line.strip()
    kept: list[str] = []
    index = 0
    while index < len(raw):
        if raw[index] == "\\" and index + 1 < len(raw):
            index += 2
            continue
        kept.append(raw[index])
        index += 1
    body = "".join(kept)
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|"):
        body = body[:-1]
    return len(body.split("|"))


def over_wide_row_reason(section: str, body: str, width: int) -> str | None:
    """Why folding ``body`` into a table ``width`` cells wide would lose content.

    ``width`` is the cell count of the DESTINATION table, read from the live
    document by the fold -- never a constant (round-29 review).

    ONLY an over-wide row is refused; the asymmetry is GFM's: a row with FEWER
    cells is PADDED with empty ones, visible and lossless, while one with MORE
    has the excess discarded. A check that stops a collect has to earn it.
    """
    for line in body.splitlines():
        cells = table_cell_count(line)
        if cells > width:
            return (
                f"a '{section}' fragment row has {cells} cells where the table "
                f"has {width}. GFM does not widen a table to fit a row: it "
                f"DISCARDS the cells past the header, so the extra content "
                f"would vanish from the rendered audit while this fragment was "
                f"deleted as consumed. An unescaped '|' inside a cell is the "
                f"usual cause — write it as '\\|'. Got: {line.strip()[:120]!r}"
            )
    return None


def _unfoldable_line_description(line: str) -> str:
    """Say WHICH of the three ways a line fails, not merely that it did.

    ``repr(line)`` alone leaves the author of an over-indented row
    staring at a string that plainly starts with a pipe, wondering what
    the checker is complaining about.
    """
    if not line.strip():
        return "a blank line"
    columns = _indent_columns(line)
    if columns >= _CODE_BLOCK_INDENT:
        return (
            f"{line.strip()[:60]!r} indented {columns} columns, which markdown reads "
            "as an indented code block rather than a table row"
        )
    return repr(line)


def _indent_columns(line: str) -> int:
    """Leading whitespace measured in COLUMNS, so one tab counts as four.

    Markdown measures the code-block threshold in columns, and a single
    leading tab already crosses it while ``len`` of the whitespace says
    one.
    """
    columns = 0
    for char in line:
        if char == "\t":
            columns += _CODE_BLOCK_INDENT - (columns % _CODE_BLOCK_INDENT)
        elif char == " ":
            columns += 1
        else:
            break
    return columns
