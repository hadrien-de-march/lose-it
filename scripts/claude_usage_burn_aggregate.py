"""Aggregate merged calls into hourly buckets and sessions, and label instants in Paris time (hstack#4565: moved out
of ``claude_usage_burn_scan``, which re-exports every name here)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from claude_usage_burn_model import PARIS, Call, Slice, Weights, bounded_repr


@dataclass
class Aggregate:
    window_start: datetime
    window_end: datetime
    window: Slice
    buckets: list[tuple[datetime, Slice]]
    sessions: dict[tuple[str, str], Slice]


def _floor_hour(moment: datetime) -> datetime:
    # Paris offsets are whole hours, so a UTC hour floor is also a Paris hour floor.
    return moment.replace(minute=0, second=0, microsecond=0)


def aggregate(calls: Sequence[Call], window_start: datetime, window_end: datetime) -> Aggregate:
    buckets: dict[datetime, Slice] = {}
    cursor = _floor_hour(window_start)
    while cursor < window_end:
        buckets[cursor] = Slice()
        cursor += timedelta(hours=1)
    window = Slice()
    sessions: dict[tuple[str, str], Slice] = {}
    for call in calls:
        window.add(call)
        buckets[_floor_hour(call.ts)].add(call)
        sessions.setdefault((call.project, call.session), Slice()).add(call)
    return Aggregate(window_start, window_end, window, sorted(buckets.items()), sessions)


def paris_label(moment: datetime) -> str:
    """THE Paris-time label of an instant. It never raises on file data: an instant Paris time or ``strftime``
    cannot show reads as a marked invalid value."""
    try:
        return moment.astimezone(PARIS).strftime("%Y-%m-%d %H:%M %Z")
    except (OverflowError, ValueError, OSError):
        return f"<invalid instant {bounded_repr(moment)}>"


def top_sessions(agg: Aggregate, weights: Weights, count: int) -> list[tuple[str, str, Slice]]:
    ranked = sorted(agg.sessions.items(), key=lambda kv: (-kv[1].total.effective(weights), kv[0]))
    return [(project, session, sl) for (project, session), sl in ranked[:count]]


def effective(calls: list[Call], weights: Weights) -> float:
    return sum(c.input * weights.input + c.cache_write * weights.cache_write + c.cache_read * weights.cache_read
               + c.output * weights.output for c in calls)


def contributing(calls: list[Call], weights: Weights) -> list[Call]:
    """THE calls the burn rows sum over: non-zero effective tokens. The window totals and the label resolution
    both take it, so a session is relevant to its names exactly when it counts."""
    return [c for c in calls if effective([c], weights) > 0]
