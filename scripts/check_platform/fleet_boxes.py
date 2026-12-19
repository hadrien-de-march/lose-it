"""``fleet_unused_boxes`` (section ``cost``): a paid cloud box nothing uses, or that no owner declares.

THIS ROW NEVER MEASURES. ``hstack compute-pool fleet status`` reads the provider and GitHub;
the board only reads the JSON document that command leaves after each COMPLETE run,
``<cost_snapshot_dir>/fleet-status.json``, beside the cost snapshots. So a board run costs
no call, and the row is as fresh as the last time someone looked at the fleet.

* PASS: the document is at most 24 h old and no paid box in it is ``UNUSED``, ``DECLARED-IDLE`` or ``UNDECLARED``.
* WARN: one or more are, each named with its verdict and monthly cost. An ``UNUSED`` box needs work or the
  operator's decision to close it. A ``DECLARED-IDLE`` one is declared on live duty by its owner, whose duty
  command measured nothing running there: the declaration is stale. An ``UNDECLARED`` one has low CPU and no
  runner but no owner declares it: its owner must say whether it has a duty. The board never deletes a box.
* UNMEASURED: no document, or one older than 24 h. The action is the command to run.
* NA: the document says no provider project is configured.
* UNKNOWN: the document is not the shape the command writes.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from check_platform.context import Context, guarded, parse_instant
from check_platform.rows import MeasureError, Row, Status

SECTION = "cost"
ROW = "fleet_unused_boxes"
STATE = "fleet-status.json"
MAX_AGE = timedelta(hours=24)
COMMAND = "hstack compute-pool fleet status"
FLAGGED = "UNUSED, DECLARED-IDLE or UNDECLARED"
TARGET = f"no paid box is {FLAGGED}, in a fleet status at most 24 h old"
IDLE = "IDLE"
#: The verdicts that WARN, in the order the row names them, each with what to do about it now.
WARNED = {
    "UNUSED": "give it work or ask the operator to close it",
    "DECLARED-IDLE": "have its owner correct the stale declaration or give the box up",
    "UNDECLARED": "have its owner declare it (`fleet_status.owners`)",
}
MEASURE = (f"run `{COMMAND}` (read-only: provider reads and one runner listing per repository; it writes this "
           "file after a complete run), then rerun the board; this board never runs it")


def _document(path: Path) -> dict[str, object]:
    """The command's JSON document, or a named failure when it is not one."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {path}", f"not readable JSON ({exc})") from exc
    shaped = (isinstance(doc, dict) and isinstance(doc.get("generated_at"), str)
              and isinstance(doc.get("rows"), list) and isinstance(doc.get("totals"), dict))
    if not shaped:
        raise MeasureError(f"read {path}", "expected an object with `generated_at`, `rows` and `totals`")
    return dict(doc)


def _verdicts(doc: dict[str, object], path: Path) -> list[tuple[str, str, object]]:
    """``(name, verdict, eur_per_month)`` of every row; a row without a name or a verdict proves nothing."""
    rows = doc["rows"]
    found: list[tuple[str, str, object]] = []
    for index, row in enumerate(rows if isinstance(rows, list) else []):
        if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not isinstance(row.get("verdict"), str):
            raise MeasureError(f"read {path}", f"row #{index} is not an object with `name` and `verdict`")
        found.append((row["name"], row["verdict"], row.get("eur_per_month")))
    return found


def _priced(name: str, cost: object) -> str:
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return f"{name} (price not read)"
    return f"{name} (EUR {cost:.2f}/month)"


def _graded(doc: dict[str, object], path: Path, evidence: tuple[str, ...]) -> Row:
    totals = doc["totals"]
    if isinstance(totals, dict) and totals.get("projects") == 0:
        return Row(ROW, SECTION, Status.NA, "no provider project is configured, so there is no paid box", "no target",
                   evidence)
    rows = _verdicts(doc, path)
    named = {verdict: [_priced(name, cost) for name, found, cost in rows if found == verdict] for verdict in WARNED}
    hit = [verdict for verdict in WARNED if named[verdict]]
    if hit:
        value = "; ".join(f"{len(named[verdict])} {verdict}: {', '.join(named[verdict])}" for verdict in hit)
        action = "; ".join(f"{verdict}: {WARNED[verdict]}" for verdict in hit)
        return Row(ROW, SECTION, Status.WARN, value, TARGET, evidence,
                   action=f"{action}; `{COMMAND}` says why (the board never deletes a box)")
    idle = sum(1 for _, verdict, _ in rows if verdict == IDLE)
    return Row(ROW, SECTION, Status.PASS, f"0 of {len(rows)} paid boxes {FLAGGED} ({idle} IDLE)", TARGET,
               evidence)


def _row(ctx: Context) -> Row:
    path = ctx.cost_dir / STATE
    if not path.exists():
        return Row(ROW, SECTION, Status.UNMEASURED, f"no fleet status in {path}", TARGET, (str(path),), MEASURE)
    doc = _document(path)
    taken = parse_instant(str(doc["generated_at"]))
    age = ctx.now - taken
    evidence = (str(path), f"generated_at={doc['generated_at']}")
    if age > MAX_AGE:
        value = f"fleet status of {ctx.when(taken)} is {age.total_seconds() / 3600:.1f} h old"
        return Row(ROW, SECTION, Status.UNMEASURED, value, TARGET, evidence, MEASURE)
    return _graded(doc, path, evidence)


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx))
