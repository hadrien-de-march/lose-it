"""Section ``ci``: the pool's boxes that left because their disk stayed full.

A box of the CI pool reads its free disk after each job. Short of room, it removes the docker images and build cache
nobody uses; still short, it powers itself off, and the scaler replaces it while jobs wait
(``hcloud_ci_scaler_disk_room``). When boxes of one kind are short from their start, their image is too full, and the
scaler stops buying that kind (``hcloud_ci_scaler_disk_stop``).

``ci_pool_full_disk`` reads the last hour of the scaler's metrics file. It makes no GitHub call.

* FAIL: buying a kind has been stopped for :data:`STANDING` and one of its jobs waited that long: the one state a person
  may have to end, so ``gate_starvation_watch`` posts one room notice (:func:`notice`);
* WARN: a kind is stopped with no job standing still, or boxes left and were replaced;
* PASS: neither;
* UNMEASURED: no tick in the last :data:`MAX_SILENCE`, or the newest one's scaler does not write the field;
* UNKNOWN: the file or a row cannot be read;
* NA: neither ``check_platform.pool_served_ledger`` nor ``pool_member_ledger`` is declared, or no metrics file.

A member of a pool reads the whole pool: a full machine refuses the jobs of every member. A box counts only once the
scaler read its exit reason, which it holds for one tick at most; one that was not read in time is not counted.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from check_platform.context import Context, expand, guarded, parse_instant
from check_platform.gate_starvation import tail
from check_platform.pool_idle_cause import METRICS_NAME, METRICS_VERSION
from check_platform.pool_queue_wait import pool_ledger
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_pool_full_disk"
WINDOW: Final = timedelta(hours=1)
MAX_SILENCE: Final = timedelta(minutes=30)
STANDING: Final = timedelta(minutes=10)
TARGET = "no pool box leaves for a full disk in the last hour, and buying is stopped for no kind"
BUILD = "build a pool image with more free room, and buying starts again by itself"
OR_CLEAR: Final = "; to buy again before that: "
AND: Final = " ; "  #: between the clear commands of several kinds: the board's one line can be pasted whole
LINE_CHARS: Final = 190  #: the room refuses a line over 200 characters
ACTION = ("read the newest refused job's log: it says what the clean-up did. Then make that job write less, or rebuild "
          "the pool image if a fresh machine starts nearly full. Rerun the refused jobs")


@dataclass(frozen=True)
class Tick:
    at: datetime
    full: tuple[str, ...] | None  #: ``None``: a scaler that does not write the field, or a tick that read nothing
    stopped: dict[str, tuple[int, str, datetime | None]]  #: kind -> its waiting jobs, the command that ends the stop,
    #: and when the oldest of those jobs was queued


def _tick(node: object) -> Tick:
    if not isinstance(node, dict) or node.get("v") != METRICS_VERSION:
        raise ValueError(f"expected a version-{METRICS_VERSION} row, got {str(node)[:200]}")
    full = node.get("disk_full")
    if full is not None and not (isinstance(full, list) and all(isinstance(name, str) for name in full)):
        raise ValueError(f"disk_full must be a list of box names, got {full!r}"[:300])
    stopped = {str(kind): (int(said["waiting"]), str(said["clear"]),
                           None if said["oldest"] is None else parse_instant(str(said["oldest"])))
               for kind, said in node.get("disk_stopped", {}).items()}
    return Tick(parse_instant(str(node["at"])), None if full is None else tuple(full), stopped)


def read(path: Path, now: datetime) -> list[Tick]:
    """The ticks of the last two hours, oldest first: a box read again in the last hour may have left before it."""
    ticks: list[Tick] = []
    for part in (path.with_name(path.name + ".1"), path):
        for line in tail(part)[0] if part.exists() else []:
            try:
                tick = _tick(json.loads(line)) if line.strip() else None
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise MeasureError(f"read {part}", f"{type(exc).__name__}: {exc}; line {line[:200]}") from exc
            if tick is not None and now - 2 * WINDOW <= tick.at <= now:
                ticks.append(tick)
    return sorted(ticks, key=lambda tick: tick.at)


def _standing(ticks: list[Tick], kind: str) -> bool:
    """One job of ``kind`` has waited :data:`STANDING` or longer, and the stop has held as long. A queue that is never
    empty is not enough: the live boxes may serve each of its jobs within a minute."""
    since, oldest = ticks[-1].at, ticks[-1].stopped[kind][2]
    if oldest is None or since - oldest < STANDING:
        return False
    for tick in reversed(ticks):
        if kind not in tick.stopped:
            break
        since = tick.at
    return ticks[-1].at - since >= STANDING


def _stopped_row(ticks: list[Tick], evidence: tuple[str, ...]) -> Row:
    """The newest tick's stopped kinds, those with jobs standing still first."""
    stopped = ticks[-1].stopped
    kinds = sorted(stopped, key=lambda kind: (not _standing(ticks, kind), kind))
    said = ", ".join(f"{stopped[kind][0]} {kind} job(s) wait" for kind in kinds)
    return Row(ROW, SECTION, Status.FAIL if _standing(ticks, kinds[0]) else Status.WARN,
               f"new machines start with a full disk, so none is bought: {said}"[:VALUE_CHARS], TARGET, evidence,
               BUILD + OR_CLEAR + AND.join(stopped[kind][1] for kind in kinds))


def stop_ended(row: Row) -> bool:
    """Whether ``row`` warns of boxes that left while no kind is stopped. A stop that goes on with no job standing
    still warns too, and is the same episode."""
    return row.id == ROW and row.status is Status.WARN and row.action == ACTION


def notice(row: Row) -> str:
    """The room notice of a FAIL, for a reader who knows neither the scaler nor the board."""
    commands = row.action.partition(OR_CLEAR)[2].split(AND)
    lines = [command for command in commands if len(command) <= LINE_CHARS]
    if len(lines) < len(commands):
        lines.append(f"See the board row {ROW} for the whole of each command.")
    return "\n".join((
        "CI has stopped buying machines: new CI machines start with a full disk.",
        f"Waiting: {row.value.rpartition(': ')[2]}."[:LINE_CHARS],
        "The system stopped by itself, so no more money goes into machines that cannot work.",
        "To do: nothing if the platform session is building a new machine image; otherwise ask it to.",
        "It buys again by itself with the new image. To make it buy now, run:",
        *lines))


def _row(path: Path, now: datetime, when: Callable[[datetime], str]) -> Row:
    evidence = (str(path),)
    if not path.exists():
        return Row(ROW, SECTION, Status.NA, f"no scaler tick metrics at {path}", TARGET, evidence)
    read_ticks = [tick for tick in read(path, now) if tick.full is not None]
    if not read_ticks or now - read_ticks[-1].at > MAX_SILENCE:
        return Row(ROW, SECTION, Status.UNMEASURED, "no scaler tick of the last "
                   f"{MAX_SILENCE.total_seconds() / 60:.0f} min says which boxes left for a full disk", TARGET,
                   evidence,
                   "install the pool scaler's newest snapshot when its ticks run; otherwise read its log for FATAL")
    if read_ticks[-1].stopped:
        return _stopped_row(read_ticks, evidence)
    first: dict[str, datetime] = {}
    for tick in read_ticks:
        for name in tick.full or ():
            first.setdefault(name, tick.at)
    first = {name: at for name, at in first.items() if now - at <= WINDOW}
    if not first:
        return Row(ROW, SECTION, Status.PASS, "none in the last hour", TARGET, evidence)
    named = ", ".join(f"{name} at {when(at)}" for name, at in reversed(first.items()))
    said = f"{len(first)} box(es) left for a full disk in the last hour; {named}"[:VALUE_CHARS]
    return Row(ROW, SECTION, Status.WARN, said, TARGET, evidence, ACTION)


def last_without_stop(source: tuple[str | None, str | None], now: datetime, home: Path) -> datetime | None:
    """The newest tick of the last two hours that read its boxes and held no stop; ``None`` when there is none. A tick
    that read nothing says neither."""
    if source[0] is None:
        return None
    ticks = read(expand(source[0], home).with_name(METRICS_NAME), now)
    return max((tick.at for tick in ticks if tick.full is not None and not tick.stopped), default=None)


def grade(source: tuple[str | None, str | None], now: datetime, home: Path,
          when: Callable[[datetime], str]) -> list[Row]:
    """The row from ``source`` (``pool_queue_wait.ledger_of``): the ledger the metrics file sits beside."""
    ledger, _member = source
    if ledger is None:
        return [Row(ROW, SECTION, Status.NA, "no pool scaler declared: check_platform.pool_served_ledger is unset, as "
                                             "is pool_member_ledger", "no target")]
    path = expand(ledger, home).with_name(METRICS_NAME)
    return guarded(ROW, SECTION, TARGET, lambda: _row(path, now, when))


def collect(ctx: Context) -> list[Row]:
    return grade(pool_ledger(ctx), ctx.now, ctx.home, ctx.when)
