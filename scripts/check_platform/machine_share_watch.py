"""One room post per machine whose projects went over their declared share, from the hourly ``--archive-tick``.

A project's share of a machine is its actor budget there: CPUs, RAM and disk, and on this host also its AI and disk
growth rates (``actor_budgets.actors`` for this host, ``actor_budgets.remote.budgets.<machine>`` for the others).
``host_actor_budget/*`` and ``host_actor_budget_remote/*`` grade it, but a board nobody reads tells nobody. After each
archive this tick grades the same rows from the same stored measures (nothing is measured here, no machine and no
GitHub is called), so the post and the board cannot disagree.

* An EPISODE is a row's span of FAIL. It is posted once, when a SECOND measure of the machine also reads FAIL: two
  readings of one measure are one reading, and a single hourly peak is not an episode.
* A row read PASS ends its episode, so the next one is posted again. UNKNOWN and UNMEASURED change nothing, nor does a
  machine whose history row is not PASS (its newest measure is old, failed or damaged), nor a FAIL that only repeats
  an older complete reading because the newest one is partial (:data:`CARRIED`).
* The rows of one machine that are due together make one post, in the room of the first
  ``check_platform.room_listeners`` entry, addressed to that entry's member.

``machine-share-watch.json`` in the board's state directory remembers the open episodes: ``first``, the time of the
first measure over the share, and ``told``, the time of the measure that was posted.

Nothing is swallowed: a failed post is not recorded (the next tick retries it) and the tick exits 1 naming the
machine; a budget reader that could not read and an unreadable state file exit 2 before any post. A tick another tick
holds the lock of defers with 75.

The watch is off without a room, said on stderr, and where no actor budget is declared. A tick that finds it off
removes the state file, unread: nobody sees how the open episodes end, and an old ``told`` would silence the next one.
So a project still over its share when the watch is on again is posted once more, at the second measure it then reads.

Guard tests: tests/test_check_platform_machine_share_watch.py
"""

from __future__ import annotations

import fcntl
import importlib
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from check_platform import actor_budget_remote_rows, actor_budget_rows
from check_platform.context import Context
from check_platform.machine_config import THIS_HOST
from check_platform.programme_ping import EXIT_DEFERRED, PingError, room_poster, write_state
from check_platform.room_listener_config import RoomListener
from check_platform.rows import Row, Status

STATE_NAME = "machine-share-watch.json"
LOCK_NAME = "machine-share-watch.lock"
SCHEMA = 1
LINE_CHARS = 190  #: the room's readability lint refuses a line over 200 characters
PROJECTS_SHOWN = 8
LOCAL, REMOTE = f"{actor_budget_rows.ACTOR_ROW}/", f"{actor_budget_remote_rows.ACTOR_ROW}/"
REMOTE_HISTORY = f"{actor_budget_remote_rows.HISTORY_ROW}/"
#: The one row each reader gives in place of all its others when it could not read at all.
READERS = (actor_budget_rows.NA_ROW, actor_budget_remote_rows.NA_ROW)
#: What the board prints after an OVER it kept from an older complete reading: the newest measure adds no reading.
CARRIED = "OVER (last complete, "
OVER = (Status.DANGER, Status.FAIL)
Post = Callable[[str], None]
Open = dict[str, dict[str, object]]


@dataclass(frozen=True)
class Measure:
    """One machine's newest stored measure; ``at`` is None when its history row does not read PASS."""

    label: str
    at: datetime | None = None


def split_id(row_id: str) -> tuple[str, str] | None:
    """(machine, project and runtime) of a project's budget row; ``None`` for any other row."""
    if row_id.startswith(LOCAL):
        return THIS_HOST, row_id.removeprefix(LOCAL)
    if row_id.startswith(REMOTE):
        machine, _, project = row_id.removeprefix(REMOTE).partition("/")
        return machine, project
    return None


def machine_of(row_id: str) -> str:
    found = split_id(row_id)
    return found[0] if found else ""


def _history_of(row_id: str) -> str:
    """The machine whose history row this is, else ``""``."""
    if row_id == actor_budget_rows.HISTORY_ROW:
        return THIS_HOST
    return row_id.removeprefix(REMOTE_HISTORY) if row_id.startswith(REMOTE_HISTORY) else ""


def _newest(machine: str, log: Path, now: datetime) -> Measure:
    """The measure the rows graded: this host's reader leaves out a line dated after the board time."""
    history = importlib.import_module("actor_budgets_history")
    local = machine == THIS_HOST
    timed = [(when, line) for line in history.scan(log)[0]
             if (when := history.parse_time(line.get("taken_at"))) is not None and (when <= now or not local)]
    if not timed:
        return Measure(machine)
    when, line = timed[-1]
    return Measure(str(line.get("host") or machine) if local else machine, when)


def measures(rows: Sequence[Row], now: datetime) -> dict[str, Measure]:
    """Every machine that has a history row; one whose newest measure is old, failed or damaged has no time."""
    named = {_history_of(row.id): row for row in rows if _history_of(row.id)}
    return {machine: _newest(machine, Path(row.evidence[0]), now) if row.status is Status.PASS else Measure(machine)
            for machine, row in named.items()}


def _cells(row: Row) -> list[str]:
    """The readings over the share that the newest measure took, as the row prints them."""
    return [cell.partition(" OVER")[0] for cell in row.value.partition(": ")[2].split("; ")
            if " OVER" in cell and CARRIED not in cell]


def _is_over(row: Row) -> bool:
    """FAIL at the newest measure; a value cut before its readings is taken at its grade."""
    return row.status in OVER and (bool(_cells(row)) or CARRIED not in row.value)


def advance(rows: Sequence[Row], opened: Mapping[str, Mapping[str, object]],
            found: Mapping[str, Measure]) -> tuple[Open, dict[str, list[Row]]]:
    """(the open episodes after this tick, the rows to post by machine)."""
    measured = {machine: one.at.isoformat() for machine, one in found.items() if one.at is not None}
    graded = {row.id: row for row in rows if machine_of(row.id) in measured}
    kept = {row_id: dict(entry) for row_id, entry in opened.items() if machine_of(row_id) in found
            and (row_id in graded or machine_of(row_id) not in measured)}
    due: dict[str, list[Row]] = {}
    for row_id, row in graded.items():
        if row.status is Status.PASS:
            kept.pop(row_id, None)
        elif _is_over(row):
            machine = machine_of(row_id)
            entry = kept.setdefault(row_id, {"first": measured[machine]})
            if "told" not in entry and entry["first"] != measured[machine]:
                due.setdefault(machine, []).append(row)
    return kept, due


def message(machine: str, rows: Sequence[Row], at: str) -> str:
    """The post: what happened, one paragraph per project, what to do."""
    named = [((split_id(row.id) or ("", row.id))[1], ", ".join(_cells(row)) or row.value) for row in rows]
    shown = [f"\N{LARGE RED CIRCLE} {name}: {readings}"[:LINE_CHARS] for name, readings in named[:PROJECTS_SHOWN]]
    more = len(rows) - PROJECTS_SHOWN
    return "\n\n".join((
        f"\N{LARGE RED CIRCLE} Machine share: {len(rows)} over the declared share on {machine}"[:LINE_CHARS], *shown,
        *([f"and {more} more, all on the board"] if more > 0 else []),
        "Do now: queue or shed new work of these projects on this machine, never a running job, or change the budget "
        "with a new decision.",
        f"\N{STOPWATCH} {at}"))


def _is_episode(entry: object) -> bool:
    """Whether a state entry holds a ``first`` time and, once posted, a ``told`` time, both with a time zone."""
    if not isinstance(entry, dict) or "first" not in entry:
        return False
    try:
        return all(datetime.fromisoformat(entry[key]).tzinfo is not None for key in ("first", "told") if key in entry)
    except (TypeError, ValueError):
        return False


def load_open(path: Path) -> Open:
    """The ``open`` map of the state file; none yet is empty, an unreadable one is a :class:`PingError`."""
    if not path.exists():
        return {}
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
        opened = raw["open"] if isinstance(raw, dict) else None
        if not isinstance(opened, dict):
            raise ValueError("`open` must map row ids to episodes")
        damaged = sorted(str(row_id) for row_id, one in opened.items() if not _is_episode(one))
        if damaged:
            raise ValueError(f"no valid `first` or `told` time in {', '.join(damaged)}")
    except (OSError, KeyError, ValueError) as exc:
        raise PingError(f"{path}: unreadable machine share state ({exc}); repair it by hand, or delete it to post "
                        "every open episode once more") from exc
    return {str(row_id): dict(entry) for row_id, entry in opened.items()}


def tick(rows: Sequence[Row], opened: Mapping[str, Mapping[str, object]], found: Mapping[str, Measure], post: Post,
         when: Callable[[datetime], str]) -> tuple[Open, list[str], list[str]]:
    """(the new ``open`` map, the machines posted, the failed posts)."""
    kept, due = advance(rows, opened, found)
    sent: list[str] = []
    failures: list[str] = []
    for machine, over in due.items():
        one = found[machine]
        assert one.at is not None  # advance() returns measured machines only
        try:
            post(message(one.label, over, when(one.at)))
        except PingError as exc:
            failures.append(f"{one.label}: {exc}")
            continue
        for row in over:
            kept[row.id]["told"] = one.at.isoformat()
        sent.append(one.label)
    return kept, sent, failures


def _forget(path: Path) -> int:
    """What a tick that finds the watch off does with the state file, damaged or not; the caller holds the lock."""
    if path.exists():
        path.unlink()
        print(f"machine share watch off: {path} removed, so an episode left open does not silence the next one",
              file=sys.stderr)
    return 0


def _locked(path: Path, ctx: Context, post: Post) -> int:
    rows = actor_budget_rows.collect(ctx) + actor_budget_remote_rows.collect(ctx)
    blind = [row for row in rows if row.id in READERS and row.status is Status.UNKNOWN]
    if blind:
        raise PingError("; ".join(f"{row.id}: {row.value}" for row in blind))
    found = measures(rows, ctx.now)
    if not found:
        return _forget(path)  # no actor budget is declared here
    kept, sent, failures = tick(rows, load_open(path), found, post,
                                lambda instant: actor_budget_rows.local_time(ctx, instant))
    write_state(path, {"schema": SCHEMA, "measured_at": ctx.now.isoformat(), "open": kept})
    for line in (*(f"machine share watch posted: {machine}" for machine in sent),
                 *(f"machine share watch FAILED: {item}" for item in failures)):
        print(line, file=sys.stderr)
    return 1 if failures else 0


def _under_lock(state_dir: Path, work: Callable[[Path], int]) -> int:
    """``work`` on the state file while this tick holds the watch's lock; 75 when another tick holds it."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / LOCK_NAME).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("machine share watch deferred: another tick holds its lock", file=sys.stderr)
            return EXIT_DEFERRED
        return work(state_dir / STATE_NAME)


def board_tick(state_dir: Path, ctx: Context, listeners: Sequence[RoomListener]) -> int:
    """The archive tick's watch: one tick, or without a room off, said on stderr, and its state file removed."""
    try:
        if not listeners:
            print("machine share watch off: no check_platform.room_listeners entry names a room", file=sys.stderr)
            return _under_lock(state_dir, _forget) if (state_dir / STATE_NAME).exists() else 0
        poster, member = room_poster(listeners[0]), listeners[0].member
        return _under_lock(state_dir, lambda path: _locked(path, ctx, lambda text: poster(member, text)))
    except Exception as exc:  # noqa: BLE001 - the archive is done: name the failure and exit non-zero, no traceback
        print(f"machine share watch FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
