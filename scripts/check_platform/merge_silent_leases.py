"""How much of the wait between a verdict and its merge came from writer leases their holder had forgotten.

Part of ``merge_flow_green_to_merge_latency``: words for its value and one evidence line per lease. The merge janitor
writes the record (``merge_sweep_silent``, beside its decision ledger) and that module parses it here too. A checkout
without the janitor has nothing to say. A janitor that wrote no record of the window is "not measured", never "0 min";
an unreadable record makes the row UNKNOWN. No GitHub read.
"""

from __future__ import annotations

import importlib
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Final, Protocol

from check_platform.context import expand
from check_platform.reviews_listing import fail

MODULES: Final = ("merge_sweep_silent", "merge_janitor_settings")
#: The leases the row names; the others are counted.
NAMED: Final = 5
#: A janitor passes every few minutes; one that last wrote longer ago than this has stopped, and the row says so.
QUIET_SECONDS: Final = 3600
#: One merge: its pull request, when it could merge first, and when it merged.
Merge = tuple[object, datetime, datetime]


class Lease(Protocol):
    """What the row reads of a ``merge_sweep_silent.Silence``."""

    pr: int
    holder: str
    heartbeat_at: float
    last_met: float

    def seconds_within(self, start: float, end: float) -> float: ...


def _janitor() -> tuple[ModuleType, ModuleType] | None:
    """The janitor's :data:`MODULES`; ``None`` in a checkout without them. One that cannot be loaded is a failure."""
    try:
        silent, settings = (importlib.import_module(name) for name in MODULES)
    except ModuleNotFoundError as exc:
        if exc.name not in MODULES:
            raise fail(f"the merge janitor's {' and '.join(MODULES)} cannot be loaded: {exc}") from exc
        return None  # why: a checkout without the merge janitor has no lease record to read
    return silent, settings


def _named(leases: Sequence[Lease], start: float, end: float) -> tuple[str, ...]:
    """One line for each lease that was silent between ``start`` and ``end``, the longest first."""
    recent = sorted((lease for lease in leases if lease.seconds_within(start, end) > 0),
                    key=lambda lease: -lease.seconds_within(start, end))
    lines = [f"#{lease.pr}: {lease.holder} had given no sign of life for "
             f"{(lease.last_met - lease.heartbeat_at) / 60:.0f} min when the janitor last met its lease, "
             f"{(end - lease.last_met) / 60:.0f} min ago" for lease in recent[:NAMED]]
    if len(recent) > NAMED:
        lines.append(f"{len(recent) - NAMED} more silent leases in the janitor's record")
    return tuple(lines)


def _held(leases: Sequence[Lease], merge: Merge, until: float) -> float:
    """The seconds before ``until`` in which silent leases held ``merge`` between its verdict and its merge."""
    number, since, merged = merge
    return sum(lease.seconds_within(since.timestamp(), min(merged.timestamp(), until))
               for lease in leases if lease.pr == number)


def read(merges: Sequence[Merge], now: datetime, window: timedelta, home: Path) -> tuple[str, tuple[str, ...]]:
    """``(words for the value, evidence lines)``; both empty in a checkout without the merge janitor."""
    janitor = _janitor()
    if janitor is None:
        return "", ()
    silent, settings = janitor
    try:
        record = silent.load(silent.record_path(expand(settings.DECISION_LOG, home)))
    except ValueError as exc:
        raise fail(str(exc)) from exc
    end, start = now.timestamp(), (now - window).timestamp()
    if record is None or record.checked_at <= start:
        hours = window.total_seconds() / 3600
        return f"; silent leases not measured: no janitor record of the last {hours:.0f} h on this machine", ()
    held = [_held(record.leases, merge, end) / 60 for merge in merges]
    waited = sum((merged - since).total_seconds() for _, since, merged in merges) / 60
    words = (f"; silent leases held {sum(held):.0f} of {waited:.0f} waited min "
             f"({sum(one > 0 for one in held)} of {len(merges)} merges)")
    if record.began_at > start:
        hours = (record.checked_at - record.began_at) / 3600
        earlier = any(_held(record.leases, merge, record.began_at) > 0 for merge in merges)
        words += f", recorded for {hours:.1f} h "
        words += "since a break, minutes from before it counted" if earlier else "only"
    if end - record.checked_at > QUIET_SECONDS:
        words += f", nothing recorded in the last {(end - record.checked_at) / 3600:.1f} h"
    return words, _named(record.leases, start, end)
