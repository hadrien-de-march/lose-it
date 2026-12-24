#!/usr/bin/env python3
"""``worktree_events.py net``: the NET worktree disk rate per repo x runtime over a window.

Read from the per-host event log (``worktree_events.py``). Per repo x runtime, over the window:

* ``claims`` (a claim that re-entered the caller's own slot is not a new tree), ``releases``, ``reaps``;
* ``held``: the worktrees whose latest event, over the whole log, is a claim (held since the log began);
* ``tree_gib``: the median measured tree, from every measured release or reap of that repo x runtime in the log
  (the host's median when the group has none yet, marked ``host``);
* ``gross_gib`` = claims x tree_gib, the disk the window's claims will take once their trees fill;
* ``freed_gib``: the measured private bytes of the window's releases and reaps, each unmeasured one counted at
  tree_gib (``unmeasured`` says how many);
* ``estimate``: why the rate rests on a tree size nobody measured for these events (an unmeasured release or reap, or
  claims with no measured tree of the group's own), empty when it does not;
* ``net_gib_per_h`` = (gross - freed) / window hours, signed: negative means the reapers free more than claims take.

A figure with no measured tree to stand on reads null, never 0. A log line that is not a JSON event, or an event
whose timestamp is no time, makes the command refuse naming the log (exit 1, no rate): it may be a lost claim or
release, which changes the sign of a rate (``require_intact``, shared with the actor measure).
"""
from __future__ import annotations

import datetime
import io
import json
import os
import re
import stat
import statistics
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

GIB = 1024 ** 3
EVENTS = ("claim", "release", "reap")
_WINDOW = re.compile(r"^(\d+(?:\.\d+)?)([mhd])$")
_UNIT_HOURS = {"m": 1 / 60, "h": 1.0, "d": 24.0}


@dataclass
class Group:
    claims: int = 0
    releases: int = 0
    reaps: int = 0
    held: int = 0
    unmeasured: int = 0
    freed_bytes: int = 0
    sizes: list[int] = field(default_factory=list)


def window_hours(text: str) -> float:
    """``90m``, ``3h`` or ``2d`` in hours; anything else is refused naming the value."""
    match = _WINDOW.match(text.strip())
    if not match or float(match.group(1)) <= 0:
        raise SystemExit(f"worktree_events net: --window {text!r} is not a positive duration such as 90m, 3h or 2d")
    return float(match.group(1)) * _UNIT_HOURS[match.group(2)]


def read_log_text(log: Path) -> str | None:
    """The text of the event log, None when it does not exist: the one reader of every caller (the budget check,
    ``net`` and the measure's ``actor_resources_disk.net_rates``, hstack#5713).

    ONE non-blocking open, and the OPENED descriptor must be a regular file: a check before a second open could be
    raced by a FIFO (which would block the caller) or by a removal (which would read as an intact empty log). The
    bytes decode strictly: a corrupt byte inside a quoted repo name would still parse as JSON and charge the event
    to another actor, so it raises naming the log and the byte offset. Both raise OSError, which a budget check
    reads as UNKNOWN. A dangling link is not a missing log: its target is unavailable, so it raises (hstack#5718)."""
    try:
        descriptor = os.open(log, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        if os.path.islink(log):
            raise OSError(f"{log}: the worktree event log is a symbolic link whose target is gone") from None
        return None
    try:
        mode = _named(log, lambda: os.fstat(descriptor).st_mode)
        if not stat.S_ISREG(mode):
            raise OSError(f"{log}: the worktree event log must be a regular file, found {stat.filemode(mode)} "
                          "(a directory, FIFO or device); move it aside")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = _named(log, stream.read)
    finally:
        os.close(descriptor)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise OSError(f"{log}: invalid UTF-8 at byte {exc.start} ({exc.reason}); repair or move the log aside") from exc


_T = TypeVar("_T")


def _named(log: Path, call: Callable[[], _T]) -> _T:  # noqa: UP047 - the claim gate may run Python 3.11 (#5718)
    """``call()``; an OSError of a descriptor operation (fstat, read) is re-raised naming the log, its errno and
    cause kept (hstack#5718)."""
    try:
        return call()
    except OSError as exc:
        raise OSError(exc.errno, exc.strerror or str(exc), str(log)) from exc


def read_events(log: Path) -> tuple[list[dict[str, object]], int]:
    """(events in log order, unreadable lines). A missing log is an empty one: nothing was recorded yet. Events
    with no valid timestamp are returned: the budget check judges them per actor (hstack#5640), while every
    window RATE (``run`` here, ``actor_resources_disk.net_rates``) refuses them through ``require_intact``."""
    text = read_log_text(log)
    if text is None:
        return [], 0
    return parse_log_text(text)


def parse_log_text(text: str) -> tuple[list[dict[str, object]], int]:
    """(events, unreadable lines) of the log's whole text, split on newlines ONLY: ``str.splitlines`` also splits on
    U+2028 and the other separators JSON allows inside a string, which broke one valid event in two (hstack#5718)."""
    with io.StringIO(text, newline=None) as lines:
        return read_event_lines(lines)


def require_intact(events: Iterable[dict[str, object]], unreadable: int, log: Path, window: str) -> None:
    """Raise OSError naming the log unless every line is a placeable event: an unreadable line may be a lost claim
    or release, so no window rate is published from the readable subset (hstack#5718 round 2). The one check of
    every window rate: ``run`` here and ``actor_resources_disk.net_rates``."""
    if unreadable:
        raise OSError(f"{log}: {unreadable} unreadable event line(s), so the net GiB/h over {window} cannot be "
                      "computed; repair or remove those lines")
    require_timestamps(events, log)


def require_timestamps(events: Iterable[dict[str, object]], log: Path) -> None:
    """Raise OSError naming the log, the count and the first event whose ``ts`` is no time: its window membership
    is unknown, so no window rate may be published from the log (hstack#5718: one validator for ``net`` and the
    actor measure). Filtering the event out instead would publish the remaining rows as if complete."""
    bad = unplaceable(events)
    if bad:
        first = bad[0]
        raise OSError(f"{log}: {len(bad)} event(s) with no valid timestamp, e.g. {first.get('event')!r} of "
                      f"{first.get('path')!r} stamped {first.get('ts')!r}, so no window rate can be computed; "
                      "repair or remove those lines")


def read_event_lines(lines: Iterable[str]) -> tuple[list[dict[str, object]], int]:
    """(events in order, unreadable lines) of the log's text lines: the one parser of every reader, so a caller
    that opened and checked the file itself (``actor_resources_disk.net_rates``) validates lines the same way."""
    events: list[dict[str, object]] = []
    unreadable = 0
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            unreadable += 1
            continue
        if isinstance(row, dict) and isinstance(row.get("ts"), str) and row.get("event") in EVENTS:
            events.append(row)
        else:
            unreadable += 1
    return events, unreadable


def unplaceable(events: Iterable[dict[str, object]]) -> list[dict[str, object]]:
    """The events whose ``ts`` is no time: their window membership is unknown, so no window rate may count them."""
    return [event for event in events if _when(event) is None]


def _when(event: dict[str, object]) -> datetime.datetime | None:
    try:
        stamp = datetime.datetime.fromisoformat(str(event["ts"]))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=datetime.UTC)


def _key(event: dict[str, object]) -> tuple[str, str]:
    return str(event.get("repo") or "unknown"), str(event.get("runtime") or "unknown")


def _count(group: Group, event: dict[str, object], in_window: bool) -> None:
    size = event.get("private_bytes")
    measured = isinstance(size, int) and not isinstance(size, bool)
    if event["event"] != "claim" and measured:
        group.sizes.append(int(str(size)))
    if not in_window:
        return
    if event["event"] == "claim":
        group.claims += 0 if event.get("reused") else 1
        return
    group.releases += int(event["event"] == "release")
    group.reaps += int(event["event"] == "reap")
    if measured:
        group.freed_bytes += int(str(size))
    else:
        group.unmeasured += 1


def tally(events: list[dict[str, object]], start: datetime.datetime) -> dict[tuple[str, str], Group]:
    """Per repo x runtime counts; ``held`` from the latest event of each path over the whole log."""
    groups: dict[tuple[str, str], Group] = defaultdict(Group)
    latest: dict[str, dict[str, object]] = {}
    for event in events:
        when = _when(event)
        _count(groups[_key(event)], event, when is not None and when >= start)
        latest[str(event.get("path"))] = event
    for event in latest.values():
        if event["event"] == "claim":
            groups[_key(event)].held += 1
    return groups


def _estimate(group: Group) -> str:
    whose = "this actor's" if group.sizes else "the host's"
    if group.unmeasured:
        return (f"estimated: {group.unmeasured} of {group.releases + group.reaps} freed trees not sized, counted at "
                f"{whose} median tree")
    if group.claims and not group.sizes:
        return "estimated: no tree of this actor was ever sized, its claims are counted at the host's median tree"
    return ""


def _row(key: tuple[str, str], group: Group, host_tree: float | None, hours: float) -> dict[str, object]:
    tree = statistics.median(group.sizes) if group.sizes else host_tree
    row: dict[str, object] = {
        "repo": key[0], "runtime": key[1], "claims": group.claims, "releases": group.releases, "reaps": group.reaps,
        "held": group.held, "unmeasured": group.unmeasured, "tree_source": "group" if group.sizes else "host",
        "estimate": "" if tree is None else _estimate(group),  # no tree size anywhere: no rate, so no estimate
        "tree_gib": None, "gross_gib": None, "freed_gib": None, "net_gib_per_h": None,
    }
    if tree is None:
        return row
    gross = group.claims * tree
    freed = group.freed_bytes + group.unmeasured * tree
    row.update(tree_gib=round(tree / GIB, 3), gross_gib=round(gross / GIB, 2), freed_gib=round(freed / GIB, 2),
               net_gib_per_h=round((gross - freed) / GIB / hours, 2))
    return row


def net_rows(events: list[dict[str, object]], hours: float, now: datetime.datetime) -> list[dict[str, object]]:
    groups = tally(events, now - datetime.timedelta(hours=hours))
    every = [size for group in groups.values() for size in group.sizes]
    host_tree = statistics.median(every) if every else None
    return [_row(key, groups[key], host_tree, hours) for key in sorted(groups)]


def _cell(value: object) -> str:
    return "null" if value is None else str(value)


def render(rows: list[dict[str, object]], window: str, log: Path, unreadable: int) -> str:
    columns = ("repo", "runtime", "claims", "releases", "reaps", "held", "unmeasured", "tree_gib", "tree_source",
               "gross_gib", "freed_gib", "net_gib_per_h")
    lines = [f"worktree events, window {window}, log {log} (unreadable lines: {unreadable})",
             "| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    lines += ["| " + " | ".join(_cell(row[c]) for c in columns) + " |" for row in rows]
    if not rows:
        lines.append("(no events recorded in the log yet)")
    return "\n".join(lines)


def run(log: Path, window: str, as_json: bool, now: datetime.datetime | None = None) -> int:
    hours = window_hours(window)
    try:
        events, unreadable = read_events(log)
        require_intact(events, unreadable, log, window)
    except OSError as exc:  # an unreadable log or an unplaceable event: no rate, the cause on stderr
        print(f"worktree_events net: {exc}", file=sys.stderr)
        return 1
    rows = net_rows(events, hours, now or datetime.datetime.now(datetime.UTC))
    if as_json:
        print(json.dumps({"window": window, "hours": hours, "log": str(log), "unreadable": unreadable, "rows": rows},
                         sort_keys=True))
    else:
        print(render(rows, window, log, unreadable))
    return 0


if __name__ == "__main__":
    sys.exit("run it through worktree_events.py net")
