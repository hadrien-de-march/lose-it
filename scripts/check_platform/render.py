"""The board as a human table (default) or one JSON document (``--json``)."""

from __future__ import annotations

import json
import textwrap
from collections.abc import Sequence

from check_platform import api_budget, archive_changes
from check_platform.context import Context
from check_platform.rows import NO_ACTION_NEEDED, Row, Status, counts, exit_code

SCHEMA_VERSION = 1
WIDTH = 118
INDENT = " " * 12


def totals_line(label: str, rows: Sequence[Row]) -> str:
    """``label  [DANGER n | ]FAIL n | UNKNOWN n | WARN n | UNMEASURED n | PASS n | NA n | total n``."""
    parts = [f"{status} {n}" for status, n in counts(rows).items()]
    return f"{label}  {' | '.join(parts)} | total {len(rows)}"


def _wrapped(prefix: str, text: str) -> list[str]:
    return textwrap.wrap(text, width=WIDTH, initial_indent=INDENT + prefix, subsequent_indent=INDENT + "  ") or []


def _row_lines(row: Row) -> list[str]:
    lines = [f"{row.status.value:<11} {row.id}"]
    lines += _wrapped("value:  ", row.value)
    lines += _wrapped("target: ", row.target)
    if row.status not in NO_ACTION_NEEDED or row.id == archive_changes.ROW:  # its evidence names the changed rows
        for item in row.evidence:
            lines += _wrapped("proof:  ", item)
        lines += _wrapped("ACTION: ", row.action)
    return lines


def danger_lead(rows: Sequence[Row]) -> list[str]:
    """Every DANGER row whole, ahead of the sections: money at risk now is never something to scroll to. Nothing on
    a board without one; each row prints again in its own section, so the counts still add up there."""
    danger = [row for row in rows if row.status is Status.DANGER]
    if not danger:
        return []
    return [f"== DANGER, act on these first ({len(danger)}) ==", *(line for row in danger for line in _row_lines(row)),
            ""]


def render_table(ctx: Context, sections: dict[str, list[Row]]) -> str:
    """Section blocks, each with its totals line, then the board's totals and the GitHub cost."""
    every = [row for rows in sections.values() for row in rows]
    title = f"check-platform — {ctx.repo} — {ctx.when(ctx.now)}"
    out = [title + (" — OFFLINE (cache only)" if ctx.offline else ""), ""]
    out += danger_lead(every)
    for name, rows in sections.items():
        out.append(f"== {name} ==")
        for row in rows:
            out += _row_lines(row)
        out += [totals_line(f"-- {name}:", rows), ""]
    out.append(totals_line("TOTAL", every))
    out.append(f"GitHub calls this run: {ctx.gh.calls} counted + ~{ctx.gh.helper_calls} inside reused helpers "
               "(cached answers cost none)")
    legend = "0 no FAIL/UNKNOWN, 1 any FAIL, 2 any UNKNOWN without FAIL"
    if "DANGER" in counts(every):  # named only on a board that carries it, as in its totals line
        legend = "0 no DANGER/FAIL/UNKNOWN, 1 any DANGER or FAIL, 2 UNKNOWN without DANGER or FAIL, or empty board"
    out.append(f"exit {exit_code(every)} ({legend})")
    return "\n".join(out)


def board_payload(ctx: Context, sections: dict[str, list[Row]]) -> dict[str, object]:
    """The ``--json`` document as an object; ``--archive`` publishes the same object."""
    every = [row for rows in sections.values() for row in rows]
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": ctx.now.isoformat(),
        "repo": ctx.repo,
        "offline": ctx.offline,
        "live": ctx.live,
        "sections": list(sections),
        "rows": [row.to_json() for row in every],
        "totals": {**counts(every), "total": len(every)},
        "totals_by_section": {name: {**counts(rows), "total": len(rows)} for name, rows in sections.items()},
        "github_calls": {"counted": ctx.gh.calls, "inside_helpers_estimate": ctx.gh.helper_calls,
                         "budget": api_budget.snapshot_of(ctx.gh)},
        "exit_code": exit_code(every),
    }


def render_json(ctx: Context, sections: dict[str, list[Row]]) -> str:
    return json.dumps(board_payload(ctx, sections), indent=2)
