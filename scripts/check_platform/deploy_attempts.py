"""Rows ``deploy_attempts_24h`` and ``deploy_hidden_failures``: did the deploys of the last 24 h end well, and wholly?

Both read the ledger that every entry point using ``scripts/deploy_status.sh`` writes beside its run
(:mod:`check_platform.deploy_records`); nothing here deploys, reaches a host or calls GitHub. An attempt that ran
inside another one is graded with it, on the second row, never counted on its own on the first.

An attempt's outcome comes from its status token and exit code, as the group names them: ``refused_*`` and
``deferred_*`` shipped nothing on purpose; any other non-zero end failed; one of those names, ``failed_*`` or
``aborted_*`` beside exit 0 contradicts itself; ``usage`` deployed nothing. A start with no end is running while its
process lives, at most :data:`~check_platform.deploy_records.LONGEST_RUN`, and was cut off otherwise.

WARN is the worst grade of both rows.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Final

from check_platform.context import Context, guarded
from check_platform.deploy_records import (
    ATTEMPTS_NAME,
    NO_GROUP,
    SECTION,
    Reading,
    Run,
    not_applicable,
    read,
    settings,
)
from check_platform.rows import Row, Status

PLACE: Final = 30
ATTEMPTS_ROW: Final = "deploy_attempts_24h"
HIDDEN_ROW: Final = "deploy_hidden_failures"
TARGET_ATTEMPTS: Final = "every deploy started in the last 24 h ended, and ended well"
TARGET_HIDDEN: Final = "no step refused or failed inside a deploy that ended well in the last 24 h"
OK, RUNNING, NOTHING = "succeeded", "running", "deployed nothing"
REFUSED, FAILED, CUT_OFF, CONTRADICTORY = "refused", "failed", "left no end", "contradicts itself"
BAD: Final = (FAILED, CUT_OFF, CONTRADICTORY, REFUSED)
SHOWN: Final = 8
_NOT_NOW, _NOT_WELL = ("refused_", "deferred_"), ("refused_", "deferred_", "failed_", "aborted_")
_FIRST = "nothing to fix: the first deploy with this project's deploy scripts after its sync writes the record"
_STEPS_HELP = "docs/deploy-runbook.md, section 1, says which steps are recorded and how a deploy script adds its own"


def outcome(run: Run, now: datetime) -> str:
    if run.end is None:
        return RUNNING if run.alive(now) else CUT_OFF
    if run.exit:
        return REFUSED if run.status.startswith(_NOT_NOW) else FAILED
    if run.status == "usage":
        return NOTHING
    return CONTRADICTORY if run.status.startswith(_NOT_WELL) else OK


def _named(ctx: Context, run: Run) -> str:
    how = f"{run.status} exit {run.exit}" if run.end else f"no end recorded, process {run.pid}"
    return f"{run.entry} at {ctx.when(run.start)}: {outcome(run, ctx.now)} ({how})"


def attempts_row(ctx: Context, reading: Reading) -> Row:
    """The attempts of the last 24 h by outcome, those inside another one left out."""
    known, recent = {run.id for run in reading.runs}, reading.recent(ctx.now)
    recent = [run for run in recent if run.parent not in known]
    if not reading.runs:
        return Row(ATTEMPTS_ROW, SECTION, Status.UNMEASURED, "no deploy attempt recorded on this machine yet",
                   TARGET_ATTEMPTS, (str(reading.path),), _FIRST)
    counted = Counter(outcome(run, ctx.now) for run in recent)
    value = ", ".join(f"{number} {name}" for name, number in counted.most_common()) or "no attempt in the last 24 h"
    ended_well = [run.at for run in reading.runs if run.parent not in known and outcome(run, ctx.now) == OK]
    value += f"; last one that ended well: {ctx.when(max(ended_well)) if ended_well else 'none recorded'}"
    bad = [_named(ctx, run) for name in BAD for run in recent if outcome(run, ctx.now) == name]
    if bad:
        return Row(ATTEMPTS_ROW, SECTION, Status.WARN, value, TARGET_ATTEMPTS, (str(reading.path), *bad[:SHOWN]),
                   "read the output of each deploy named here for the step that refused or failed; for one that left "
                   "no end, measure what runs first: `python3 scripts/deploy_revision_state.py`")
    return Row(ATTEMPTS_ROW, SECTION, Status.PASS if counted[OK] else Status.NA, value, TARGET_ATTEMPTS,
               (str(reading.path),))


def _inside(reading: Reading, run: Run) -> list[Run]:
    """Every attempt that ran inside ``run``, at any depth."""
    found, look = [], [run.id]
    while look:
        parent = look.pop()
        children = [child for child in reading.runs if child.parent == parent and child not in found]
        found += children
        look += [child.id for child in children]
    return found


def _open_steps(reading: Reading, run: Run, now: datetime, outcomes: Sequence[str]) -> list[str]:
    """What did not pass inside ``run``: its own steps of these ``outcomes``, and those of the attempts inside it."""
    inside = _inside(reading, run)
    steps = [f"{one.entry}: step {step.name} {step.outcome}" for one in (run, *inside) for step in one.steps or ()
             if step.outcome in outcomes]
    if "failed" in outcomes:
        steps += [f"{run.entry}: {child.entry} inside it {outcome(child, now)} ({child.status or 'no end'})"
                  for child in inside if outcome(child, now) in BAD]
    return steps


def _blind(reading: Reading, run: Run) -> str:
    """Why ``run`` cannot be called whole: some steps are unreadable, or neither it nor an attempt inside it recorded
    one (that an attempt ran inside it proves no step); empty when it can."""
    every = (run, *_inside(reading, run))
    if any(one.steps is None for one in every):
        return "its steps could not be read back"
    return "" if any(one.steps_seen for one in every) else "it recorded no step"


def hidden_row(ctx: Context, reading: Reading) -> Row:
    """The deploys of the last 24 h that ended well, graded by what did not pass inside them."""
    known = {run.id for run in reading.runs}
    well = [run for run in reading.recent(ctx.now) if run.parent not in known and outcome(run, ctx.now) == OK]
    if not well:
        return not_applicable(HIDDEN_ROW, TARGET_HIDDEN, "no deploy that ended well in the last 24 h") if reading.runs \
            else Row(HIDDEN_ROW, SECTION, Status.UNMEASURED, "no deploy attempt recorded on this machine yet",
                     TARGET_HIDDEN, (str(reading.path),), _FIRST)
    hidden = [line for run in well for line in _open_steps(reading, run, ctx.now, ("refused", "failed"))]
    skipped = [line for run in well for line in _open_steps(reading, run, ctx.now, ("skipped",))]
    every = [one for run in well for one in (run, *_inside(reading, run))]
    more_bad, more_skipped = sum(one.failed_dropped for one in every), sum(one.skipped_dropped for one in every)
    value = (f"{len(well)} ended well, {len(hidden) + more_bad} step(s) refused or failed inside them, "
             f"{len(skipped) + more_skipped} skipped"
             + (f"; the record names all but {more_bad + more_skipped}" if more_bad + more_skipped else ""))
    evidence = (str(reading.path), *(hidden + skipped)[:SHOWN])
    blind = [f"{run.entry} at {ctx.when(run.start)}: {why}" for run in well if (why := _blind(reading, run))]
    if blind:
        value, evidence = f"{value}; {len(blind)} cannot be judged", (*evidence, *blind)
    if hidden:
        return Row(HIDDEN_ROW, SECTION, Status.WARN, value, TARGET_HIDDEN, evidence,
                   "find each step named here in the output of its deploy, repair it, then deploy again")
    if blind:
        return Row(HIDDEN_ROW, SECTION, Status.UNMEASURED, value, TARGET_HIDDEN, evidence, _STEPS_HELP)
    return Row(HIDDEN_ROW, SECTION, Status.PASS, value, TARGET_HIDDEN, evidence)


def collect(ctx: Context) -> list[Row]:
    def one(row_id: str, target: str, build: Callable[[Context, Reading], Row]) -> Row:
        values = settings(ctx)
        return not_applicable(row_id, target, NO_GROUP) if values is None \
            else build(ctx, read(ctx, values, ATTEMPTS_NAME))

    return [*guarded(ATTEMPTS_ROW, SECTION, TARGET_ATTEMPTS, lambda: one(ATTEMPTS_ROW, TARGET_ATTEMPTS, attempts_row)),
            *guarded(HIDDEN_ROW, SECTION, TARGET_HIDDEN, lambda: one(HIDDEN_ROW, TARGET_HIDDEN, hidden_row))]
