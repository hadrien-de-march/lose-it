#!/usr/bin/env python3
"""Split a PR head's ``statusCheckRollup`` into the three lists the focus waiver needs.

Reads the ``gh pr view --json statusCheckRollup`` payload on stdin and prints
exactly three lines::

    PENDING=<names that have NOT reported>
    FAILED=<names carrying at least one RED row (a CANCELLED row included)>
    SUPERSEDED=<the FAILED names that ALSO have a SUCCESS row on this head>

Ported from QTP (#9721, #9764). ``scripts/focus-aware-merge.sh`` reads FAILED
minus SUPERSEDED as the lanes a focus-waiver merge is about to take over RED,
announces them, and records them in the unproven-waiver ledger
(``scripts/waiver_merge_ledger.py``) once the merge has landed.

MULTI-ROW RESOLUTION, and why SUPERSEDED is a separate line. One check NAME can
have SEVERAL rows on ONE head: a run is superseded, GitHub cancels it, and the
head then carries both a ``success`` row and a ``cancelled`` row for the same
name. That is normal disposal, not a red lane: the check ran on this head and
it PASSED. Measured on QTP #9721 (a GREEN deferral refused on exactly that
shape, ``'empty-pr-push-backstop' conclusion='CANCELLED'`` beside its SUCCESS
twin). So a name with ANY red row is emitted in FAILED, and SUPERSEDED then
says which of those names the head ALSO has a SUCCESS row for, so the caller
never ledgers a red that is not real -- a ledger whose rows are not real is a
ledger nobody reads.

ROW SHAPES, both of which appear on a live head: a CheckRun row carries
``name``/``status``/``conclusion``; a StatusContext row carries
``context``/``state`` and NO conclusion. The verdict is read from whichever the
row has.

AGENT-REVIEW ROWS ARE NEVER IN ANY LIST. They are the review the whole waiver
rests on; ``guarded-gh-pr-merge.sh`` refuses to waive them whatever a caller
asks, so this is belt AND braces -- deliberately.
"""

from __future__ import annotations

import json
import sys

#: A CheckRun conclusion, or a StatusContext state, that means THIS ROW IS RED.
#: NEUTRAL/SKIPPED/SUCCESS are not here: they are terminal-and-allowed.
FAILING_VERDICTS = frozenset(
    {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
)
#: Proof the check GENUINELY RAN AND PASSED on this head -- the only verdict
#: that may call a red sibling row "superseded". SKIPPED means the check never
#: ran (a focus window shed it), and NEUTRAL is not a pass either, so neither
#: proves a sibling FAILURE row is disposal (QTP #9764: a SKIPPED + FAILURE pair
#: used to classify as superseded and the red went unrecorded).
SUPERSEDING_VERDICTS = frozenset({"SUCCESS"})
#: A StatusContext state that means "still running".
PENDING_STATES = frozenset({"PENDING", "EXPECTED", ""})


def row_name(row: dict[str, object]) -> str:
    """The row's check name (CheckRun ``name`` or StatusContext ``context``)."""
    return str(row.get("name") or row.get("context") or "").strip()


def row_verdict(row: dict[str, object]) -> str:
    """This row's terminal verdict, or "" when it has not reported one."""
    conclusion = str(row.get("conclusion") or "").strip().upper()
    if conclusion:
        return conclusion
    state = str(row.get("state") or "").strip().upper()
    return "" if state in PENDING_STATES else state


def refuse_unlistable(name: str) -> None:
    """A name that cannot ride a comma-separated knob is refused, never split."""
    # Quoted shell variable transport preserves expression text as literal data.
    if "," in name or "\n" in name or "\r" in name or '"' in name:
        raise ValueError(f"refusing a check name that cannot be carried in a comma-separated list: {name!r}")


def verdicts_by_name(rows: list[object]) -> dict[str, list[str]]:
    """Every terminal verdict each check NAME carries on this head, in rollup order."""
    verdicts: dict[str, list[str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"a statusCheckRollup row is {type(row).__name__}, not an object")
        name = row_name(row)
        # Match the protected prefix families, as focus_merge_knobs does.
        # A control job can mention the review without being its verdict.
        if not name or name.lower().startswith(("agent-review", "agent pr review")):
            continue
        verdicts.setdefault(name, []).append(row_verdict(row))
    return verdicts


def classify(seen: list[str]) -> str:
    """One name from all of its rows: ``failed`` / ``superseded`` / ``pending`` / ``""``."""
    if any(verdict in FAILING_VERDICTS for verdict in seen):
        return "superseded" if any(v in SUPERSEDING_VERDICTS for v in seen) else "failed"
    return "pending" if any(not verdict for verdict in seen) else ""


def split_rows(rows: list[object]) -> tuple[list[str], list[str], list[str]]:
    """Resolve the rollup PER NAME into (pending, failed, superseded); superseded is a subset of failed."""
    pending: list[str] = []
    failed: list[str] = []
    superseded: list[str] = []
    for name, seen in verdicts_by_name(rows).items():
        verdict = classify(seen)
        # Only a name that LANDS in a list must ride the comma-separated knob.
        # A green/skipped row (e.g. a matrix job GitHub never expanded,
        # ``quality-shard · ${{ matrix.shard }}`` SKIPPED, QTP #13331) is in no
        # list, so refusing it voided the whole read and made the caller wait
        # on every QUEUED row instead.
        if verdict:
            refuse_unlistable(name)
        if verdict == "pending":
            pending.append(name)
        elif verdict in ("failed", "superseded"):
            failed.append(name)
            if verdict == "superseded":
                superseded.append(name)
    return pending, failed, superseded


def read_rollup(raw: str) -> list[object]:
    """The ``statusCheckRollup`` list, ``[]`` when legitimately absent; ValueError when unreadable."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"not JSON ({exc}); payload was: {raw[:500]!r}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object, got {type(data).__name__}; payload was: {raw[:500]!r}")
    rows = data.get("statusCheckRollup")
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ValueError(f"statusCheckRollup is {type(rows).__name__}, expected a list")
    return rows


def main() -> int:
    try:
        pending, failed, superseded = split_rows(read_rollup(sys.stdin.read()))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("PENDING=" + ",".join(pending))
    print("FAILED=" + ",".join(failed))
    print("SUPERSEDED=" + ",".join(superseded))
    return 0


if __name__ == "__main__":
    sys.exit(main())
