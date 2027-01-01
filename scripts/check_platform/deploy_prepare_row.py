"""Row ``deploy_prepare_tick_wall``: do the preparation ticks still come, end in time and prepare something?

A tick that leaves its build running, or that finds no room, says so in a log nobody reads, and a schedule that
stopped says nothing at all. The row reads the two lines ``scripts/deploy_prepare_tick.py`` records for each tick
(:mod:`check_platform.deploy_records`), on the machine that runs them. Over the last 24 h, the first answer wins:

* the project has no deploy group, or ``deploy.prepare`` is off: NA;
* no tick recorded, or only one that still runs: UNMEASURED;
* WARN, absent: no tick since ``deploy.prepare.interval_seconds`` plus ``tick_seconds`` after the last end, or since
  a tick without an end that started over 24 h ago;
* WARN, late: a tick runs, or ran its preparation, for longer than ``deploy.prepare.tick_seconds``, or left it
  running. The worst one stays named for 24 h, so a fast tick after it does not hide it, unless ``PROOF_VERSIONS``
  other versions in a row were prepared on time after the newest late one. The row then passes and still names it;
* WARN, cut off: a tick left no end and its process is gone;
* WARN, not completed: the newest tick that had something to prepare refused or failed;
* WARN, stale: ticks had something to prepare and none prepared it;
* PASS when one prepared, UNMEASURED when there was nothing to prepare.

While a pause is in force (``scripts/deploy_prepare_pause.py``) the ticks go on and prepare nothing: the row grades the
ticks before it as ever and names the pause, its owner and its end. A pause file the tick would refuse is UNKNOWN:
this board belongs to another group, so it checks the file itself (``tests/test_deploy_prepare_pause.py`` holds both
to the same files).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Final

from check_platform.context import Context, guarded
from check_platform.deploy_records import (
    NO_GROUP,
    NO_SHA,
    SECTION,
    TICKS_NAME,
    WINDOW,
    Reading,
    Run,
    not_applicable,
    read,
    setting,
    settings,
)
from check_platform.rows import MeasureError, Row, Status

PLACE: Final = 20
ROW: Final = "deploy_prepare_tick_wall"
TARGET: Final = "a preparation tick every interval, each whole within `deploy.prepare.tick_seconds`"
#: The pause's file, beside the ticks' records (``deploy_prepare_pause.py`` writes it).
PAUSE_NAME: Final = "deploy-prepare-pause.json"
#: The longest pause the command takes.
LONGEST_PAUSE: Final = timedelta(hours=36)
#: UNVALIDATED: more than one board reading lasts. A pause set while the board reads ends that much later than it
#: could at the reading's start, which is the ``now`` of every row.
READING_ROOM: Final = timedelta(hours=1)
#: UNVALIDATED: a late tick proves that the bound was missed, this many other versions prepared on time after it prove
#: that it is kept again. Any new late tick starts the count again.
PROOF_VERSIONS: Final = 6
PREPARED: Final = "prepared"
LEFT_RUNNING: Final = "deferred_still_preparing"
#: The tokens of a tick that started the preparation, so its time is a preparation's time.
RAN: Final = frozenset({PREPARED, LEFT_RUNNING, "deferred_lock_held", "refused_no_room", "prepare_failed"})
NOT_COMPLETED: Final = frozenset({"prepare_failed", "refused_no_room", "refused_no_room_on_build_host",
                                  "failed_unreadable"})
_LOG = "read that tick in the log `bash scripts/install-deploy-prepare-launchd.sh render` names (StandardOutPath)"


@dataclass(frozen=True)
class Pause:
    until: str
    by: str
    why: str

    def end(self, now: datetime) -> datetime:
        """Its end; a ``ValueError`` when it names no owner, no reason or an end the command would not have taken."""
        end = datetime.strptime(self.until, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if not self.by.strip() or not self.why.strip():
            raise ValueError("it names no owner or no reason")
        if end - now > LONGEST_PAUSE + READING_ROOM:
            raise ValueError(f"it ends more than {LONGEST_PAUSE} from now")
        return end


def _seconds(run: Run, now: datetime) -> float:
    return ((run.end or now) - run.start).total_seconds()


def _named(ctx: Context, run: Run) -> str:
    return f"{run.status or 'no end'} {run.sha[:9]} at {ctx.when(run.start)}, {_seconds(run, ctx.now):.0f} s"


def _late_ticks(ctx: Context, ticks: Sequence[Run], bound: int) -> list[Run]:
    return [run for run in ticks if run.status == LEFT_RUNNING
            or (run.status in RAN or run.alive(ctx.now)) and _seconds(run, ctx.now) > bound]


def _on_time_since(ticks: Sequence[Run], late: Run) -> int:
    """How many versions other than its own were prepared after ``late``, the newest late tick: each of them on time."""
    return len({run.sha for run in ticks if run.status == PREPARED and run.start > late.start} - {late.sha, NO_SHA})


def _late(ctx: Context, ticks: Sequence[Run], bound: int) -> tuple[str, str] | None:
    late = _late_ticks(ctx, ticks, bound)
    if not late:
        return None
    if _on_time_since(ticks, late[-1]) >= PROOF_VERSIONS and not any(run.alive(ctx.now) for run in late):
        return None
    worst = max(late, key=lambda run: _seconds(run, ctx.now))
    return (f"late: {len(late)} tick(s) not whole within {bound} s, worst {_named(ctx, worst)}",
            f"{_LOG}: the build's own output says which step took the time")


def _absent(ctx: Context, ticks: Sequence[Run], allowed: int) -> tuple[str, str] | None:
    newest = ticks[-1]
    if newest.end is None and newest.at >= ctx.now - WINDOW:  # late or cut off says more, as long as either sees it
        return None
    if (idle := (ctx.now - newest.at).total_seconds()) <= allowed:
        return None
    return (f"absent: no tick for {idle:.0f} s, since {ctx.when(newest.at)}",
            "`bash scripts/install-deploy-prepare-launchd.sh install` in the shared checkout loads the schedule again")


def _cut_off(ctx: Context, ticks: Sequence[Run]) -> tuple[str, str] | None:
    lost = [run for run in ticks if run.end is None and not run.alive(ctx.now)]
    if not lost:
        return None
    return (f"cut off: {len(lost)} tick(s) left no end, last {_named(ctx, lost[-1])}",
            f"{_LOG}: its last lines say how far it came")


def _not_prepared(ctx: Context, ticks: Sequence[Run]) -> tuple[str, str] | None:
    """The newest tick that had something to prepare did not complete, or none of them prepared it."""
    tried = [run for run in ticks if run.end and not run.status.startswith("skipped_")]
    if tried and tried[-1].status in NOT_COMPLETED:
        return f"not completed: {_named(ctx, tried[-1])}", f"{_LOG}: it names the refusal or the error to repair"
    if tried and not any(run.status == PREPARED for run in tried):
        return (f"stale: {len(tried)} tick(s) had something to prepare and none did, last {_named(ctx, tried[-1])}",
                f"{_LOG}: it names what each tick waited for")
    return None


def grade(ctx: Context, reading: Reading, bound: int, interval: int) -> Row:
    evidence, recent = (str(reading.path),), reading.recent(ctx.now)
    if not reading.runs or (len(reading.runs) == 1 and reading.runs[0].alive(ctx.now)):
        return Row(ROW, SECTION, Status.UNMEASURED, "no finished preparation tick recorded on this machine", TARGET,
                   evidence, "read this board on the machine that prepares; to schedule the tick on this one: "
                   "`bash scripts/install-deploy-prepare-launchd.sh install`")
    found = (_absent(ctx, reading.runs, interval + bound) or _late(ctx, recent, bound) or _cut_off(ctx, recent)
             or _not_prepared(ctx, recent))
    if found:
        return Row(ROW, SECTION, Status.WARN, found[0], TARGET, evidence, found[1])
    prepared = [run for run in recent if run.status == PREPARED]
    if not prepared:
        return Row(ROW, SECTION, Status.UNMEASURED, f"{len(recent)} tick(s) in 24 h, none had anything to prepare",
                   TARGET, evidence, "nothing to do: the next green commit gives the tick something to prepare")
    worst = max(prepared, key=lambda run: _seconds(run, ctx.now))
    value = f"{len(prepared)} prepared in 24 h, slowest {_named(ctx, worst)}"
    if late := _late_ticks(ctx, recent, bound):
        value += (f"; {len(late)} tick(s) not whole within {bound} s, the last {_named(ctx, late[-1])}: "
                  f"{_on_time_since(recent, late[-1])} other versions on time since")
    return Row(ROW, SECTION, Status.PASS, value, TARGET, evidence)


def _paused(ctx: Context, path: Path) -> str:
    """The words for the pause in force now, or nothing."""
    try:
        pause = Pause(**json.loads(path.read_text(encoding="utf-8")))
        end = pause.end(ctx.now)
    except FileNotFoundError:
        return ""
    except (OSError, AttributeError, TypeError, ValueError) as exc:
        raise MeasureError(f"cat {path}", f"it holds no pause ({type(exc).__name__}: {exc}); `python3 "
                           "scripts/deploy_prepare_pause.py end` clears it") from exc
    return f"; paused by {pause.by} until {ctx.when(end)}: {pause.why}" if end > ctx.now else ""


def _build(ctx: Context) -> Row:
    values: Mapping[str, str] | None = settings(ctx)
    if values is None:
        return not_applicable(ROW, TARGET, NO_GROUP)
    if setting(values, "DEPLOY_PREPARE_ENABLED") != "true":
        return not_applicable(ROW, TARGET, "this project prepares no deploy ahead (`deploy.prepare` is off)")
    reading = read(ctx, values, TICKS_NAME)
    row = grade(ctx, reading, int(setting(values, "DEPLOY_PREPARE_TICK_SECONDS")),
                int(setting(values, "DEPLOY_PREPARE_INTERVAL_SECONDS")))
    return replace(row, value=row.value + _paused(ctx, reading.path.with_name(PAUSE_NAME)))


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: _build(ctx))
