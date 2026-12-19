"""The Codex and Grok AI meters of ``actor_resources.py measure`` (programme actor-budgets-2026-12, row 7).

Claude, Codex and Grok are three different weekly limits. Each meter keeps its own unit (``UNITS``) and they are
never summed: a row's AI cell is in % of ITS runtime's weekly limit per hour.

One method for both runtimes, from two things their local logs hold (``actor_resources_codex``,
``actor_resources_grok``; nothing here spawns a CLI or asks a server):

* weekly limit READINGS: the server's own used % of the weekly limit and the instant its window resets. A direct
  reading of the whole ACCOUNT, on every host, to the server's whole-point resolution;
* usage EVENTS: what each session spent (its tokens, and a weight proportional to their cost) with the working
  directory it ran in.

The readings convert weight to percent with no fit and no assumed price: over the MOST RECENT stretch of one
weekly window in which the logged readings moved ``TARGET_POINTS`` (the whole logged stretch of a window that
moved less, down to ``MIN_POINTS``), ``points moved / weight this host logged meanwhile`` is what a unit of
weight cost (``recent_conversion``). A session's rate is its weight over the AI window times that cost, per
hour; its repo is the one whose root holds its working directory, else ``other``. While the account burns fast
the stretch is the AI window's own, so the sessions' rates add up to the account's direct movement.

What that number is, and is not:

* each reading is within ``TOLERANCE_PCT`` of the truth, so the cost is known to two points over the points
  moved (``relative_error``, 20 % at ``TARGET_POINTS``); a stretch under ``MIN_POINTS`` gives no conversion;
* the stretch is the most recent one, not the longest: what a unit of weight costs moves with the models and
  the token mix (measured 2026-12-01: the previous weekly window's 99 points priced the last hour 2.4 times
  above the 9 points the account had moved in it), and the weights only split ONE conversion between sessions;
* the account's use on OTHER hosts moves the readings too, and is charged to this host's sessions in
  proportion: the rate is an upper attribution, exact when this host is the account's only user;
* a repo that logged no usage in the AI window reads a measured 0; usage with no conversion reads UNMEASURED,
  with its measured token rate, naming what is missing and what would supply it;
* a newest reading older than ``STALE_HOURS`` is flagged ``stale``: the limit's present state is not in the logs.
"""
from __future__ import annotations

import functools
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from logging import getLogger

from actor_resources_procs import repo_of_path
from ai_usage_common import TOLERANCE_PCT

UNITS = {"claude": "% of the Claude weekly limit per hour", "codex": "% of the Codex weekly limit per hour",
         "grok": "% of the Grok weekly limit per hour"}
NEVER_SUMMED = ("AI %/h is in each runtime's OWN weekly limit (Claude, Codex, Grok): three different limits, "
                "never summed")
#: The movement a conversion looks for: the two points of reading error are then 20 % of the cost.
TARGET_POINTS = 10.0
#: Below this movement the two points of reading error are over 40 % of the cost: no conversion.
MIN_POINTS = 5.0
#: A weekly limit is a 7-day window; 8 days of logs always hold one whole window's readings.
LOOKBACK_DAYS = 8.0
STALE_HOURS = 24.0
SAME_WINDOW_SECONDS = 60.0  # the same tolerance as codex_usage_burn_direct's reset check
Row = dict[str, object]


@dataclass(frozen=True)
class Reading:
    """One logged weekly reading: the server's used % at ``at``, of the window resetting at ``resets_at``."""

    at: float
    used_percent: float
    resets_at: float


@dataclass(frozen=True)
class Event:
    """Usage one session logged at ``at``: its tokens, and a weight proportional to what they cost."""

    at: float
    session: str
    cwd: str
    weight: float
    tokens: int
    kind: str = ""


@dataclass(frozen=True)
class Logs:
    """What one runtime's local logs hold. ``problem`` set: they could not be read, and every cell says why."""

    source: str
    reading_source: str
    weight_unit: str
    missing: str  # what supplies a weekly reading, said when the logs hold none or too little movement
    readings: tuple[Reading, ...] = ()
    events: tuple[Event, ...] = ()
    confirmed_at: float | None = None  # when the newest reading was last SEEN in the logs, if after its ``at``
    problem: str = ""
    readings_problem: str = ""  # why the readings were not used although the usage was: no conversion, said so


@dataclass(frozen=True)
class Conversion:
    """``points`` of the weekly limit moved while this host logged ``weight``, inside one weekly window."""

    points: float
    weight: float
    start: float
    end: float
    resets_at: float

    def cost(self) -> float:
        return self.points / self.weight

    def relative_error(self) -> float:
        return 2 * TOLERANCE_PCT / self.points


@dataclass(frozen=True)
class SessionRate:
    session: str
    repo: str
    cwd: str
    kind: str
    tokens_per_hour: float
    weight_per_hour: float


def windows(readings: Sequence[Reading]) -> list[list[Reading]]:
    """The readings of each weekly window (one ``resets_at``, within a minute), each oldest first."""
    groups: list[list[Reading]] = []
    for reading in sorted(readings, key=lambda item: (item.resets_at, item.at)):
        if groups and abs(reading.resets_at - groups[-1][0].resets_at) <= SAME_WINDOW_SECONDS:
            groups[-1].append(reading)
        else:
            groups.append([reading])
    return [sorted(group, key=lambda item: item.at) for group in groups]


def recent_stretch(group: Sequence[Reading]) -> tuple[Reading, Reading, float]:
    """(start, end, points moved) of the most recent stretch of one weekly window that moved ``TARGET_POINTS``.

    The end is the FIRST reading at the window's highest %: a limit that sits at 100 % while paid credits are
    spent does not dilute the cost. The start is the last reading AT the running maximum before that maximum
    passed ``TARGET_POINTS`` below the peak: a replayed older snapshot is under the running maximum, so it never
    becomes the start and cannot shorten the stretch. In a window whose logged readings moved less, the start is
    its first reading."""
    peak = max(item.used_percent for item in group)
    end = next(item for item in group if item.used_percent == peak)
    start, level, high = group[0], group[0].used_percent, group[0].used_percent
    for item in group:
        high = max(high, item.used_percent)
        if item.at >= end.at or high > peak - TARGET_POINTS:
            break
        if item.used_percent == high:
            start, level = item, high
    return start, end, peak - level


def recent_conversion(readings: Sequence[Reading], events: Sequence[Event]) -> Conversion | None:
    """The cost of a unit of weight from the newest weekly window whose recent stretch moved ``MIN_POINTS`` or
    more while this host logged usage. ``None``: the logs hold no such window."""
    stretches = sorted((recent_stretch(group) for group in windows(readings)), key=lambda found: -found[1].at)
    for start, end, points in stretches:
        weight = sum(event.weight for event in events if start.at < event.at <= end.at)
        if points >= MIN_POINTS and weight > 0:
            return Conversion(points, weight, start.at, end.at, end.resets_at)
    return None


def session_rates(events: Sequence[Event], now: float, hours: float, roots: Sequence[tuple[str, str]],
                  other: str) -> tuple[SessionRate, ...]:
    """Per session, its tokens and weight per hour over the AI window, with the repo of its working directory."""
    found: dict[str, list[Event]] = {}
    for event in events:
        if now - hours * 3600 < event.at <= now:
            found.setdefault(event.session, []).append(event)
    rates = []
    for session, mine in sorted(found.items()):
        last = mine[-1]
        rates.append(SessionRate(session, repo_of_path(last.cwd, roots) or other, last.cwd, last.kind,
                                 sum(event.tokens for event in mine) / hours,
                                 sum(event.weight for event in mine) / hours))
    return tuple(rates)


def direct_movement(readings: Sequence[Reading], now: float, hours: float) -> Row | None:
    """The points the newest weekly window moved since its last reading at or before the AI window began (its
    first reading when it is younger): the ACCOUNT's movement on every host, each end within one point."""
    if not readings:
        return None
    newest = max(readings, key=lambda item: item.at)
    group = sorted((item for item in readings if abs(item.resets_at - newest.resets_at) <= SAME_WINDOW_SECONDS),
                   key=lambda item: item.at)
    before = [item for item in group if item.at <= now - hours * 3600]
    # The last reading AT the running maximum, as in recent_stretch: a replayed lower one is never the base.
    base = max(before, key=lambda item: (item.used_percent, item.at), default=group[0])
    peak = max(item.used_percent for item in group if item.at >= base.at)
    return {"points": peak - base.used_percent, "from": _iso(base.at), "to": _iso(newest.at),
            "hours": round((newest.at - base.at) / 3600, 2), "tolerance_points": 2 * TOLERANCE_PCT}


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Meter:
    """One runtime's meter over the AI window. ``note`` is why no percent can be given; empty with a conversion."""

    runtime: str
    hours: float
    now: float
    logs: Logs
    sessions: tuple[SessionRate, ...] = ()
    conversion: Conversion | None = None
    note: str = ""

    def reading(self) -> Reading | None:
        return max(self.logs.readings, key=lambda item: item.at, default=None)

    def age_seconds(self) -> float | None:
        """Since the newest reading was last seen in the logs; ``None`` without one."""
        newest = self.reading()
        if newest is None:
            return None
        return round(max(self.now - max(newest.at, self.logs.confirmed_at or newest.at), 0.0), 1)

    def stale(self) -> bool:
        age = self.age_seconds()
        return age is None or age > STALE_HOURS * 3600

    def repos(self) -> set[str]:
        return {session.repo for session in self.sessions}

    def cell(self, repo: str | None = None) -> Row:
        """The AI cell of ``<repo> x <runtime>`` (every repo for ``None``): measured, or UNMEASURED with why."""
        mine = [session for session in self.sessions if repo is None or session.repo == repo]
        cell: Row = {"status": "unmeasured", "percent_per_hour": None, "note": self.note, "meter": self.runtime,
                     "unit": UNITS[self.runtime], "tokens_per_hour": None, "stale": self.stale(),
                     "reading_age_seconds": self.age_seconds()}
        if self.logs.problem:
            return cell
        weight = sum(session.weight_per_hour for session in mine)
        tokens = sum(session.tokens_per_hour for session in mine)
        cell["tokens_per_hour"] = round(tokens)
        if (weight or tokens) and self.conversion is None:  # tokens with a zero cost are usage too
            return cell
        percent = weight * self.conversion.cost() if self.conversion else 0.0
        old = (f"stale: the newest weekly reading is {(self.age_seconds() or 0.0) / 3600:.1f} h old"
               if self.stale() and percent else "")
        cell.update(status="measured", percent_per_hour=round(percent, 3), note=old)
        return cell

    def document(self) -> Row:
        """The meter as JSON: its unit, sources, newest reading, conversion and one entry per session."""
        cost = self.conversion.cost() if self.conversion else None
        ranked = sorted(self.sessions, key=lambda item: (-item.weight_per_hour, item.session))
        sessions = [{"session": item.session, "repo": item.repo, "cwd": item.cwd, "kind": item.kind,
                     "tokens_per_hour": round(item.tokens_per_hour),
                     "percent_per_hour": None if cost is None else round(item.weight_per_hour * cost, 3)}
                    for item in ranked]
        total = self.cell()
        return {**total, "note": self.note or total["note"], "hours": self.hours, "source": self.logs.source,
                "reading_source": self.logs.reading_source, "reading": _reading_document(self),
                "stale_after_seconds": STALE_HOURS * 3600, "conversion": _conversion_document(self),
                "direct": direct_movement(self.logs.readings, self.now, self.hours), "sessions": sessions}


def _reading_document(meter: Meter) -> Row | None:
    newest = meter.reading()
    if newest is None:
        return None
    return {"used_percent": newest.used_percent, "first_seen_at": _iso(newest.at),
            "last_seen_at": _iso(max(newest.at, meter.logs.confirmed_at or newest.at)),
            "resets_at": _iso(newest.resets_at), "age_seconds": meter.age_seconds()}


def _conversion_document(meter: Meter) -> Row | None:
    found = meter.conversion
    if found is None:
        return None
    return {"points": found.points, "weight": found.weight, "weight_unit": meter.logs.weight_unit,
            "percent_per_weight": found.cost(), "relative_error": round(found.relative_error(), 3),
            "from": _iso(found.start), "to": _iso(found.end), "window_resets_at": _iso(found.resets_at)}


def _no_conversion(logs: Logs) -> str:
    """Why the logs give no conversion, and what would: exactly what is missing."""
    moved = max((recent_stretch(group)[2] for group in windows(logs.readings)), default=None)
    if logs.readings_problem:
        found = logs.readings_problem
    elif moved is None:
        found = f"no weekly limit reading is logged in {logs.reading_source} over the last {LOOKBACK_DAYS:g} days"
    else:
        found = (f"the weekly readings logged in {logs.reading_source} show no weekly window that moved "
                 f"{MIN_POINTS:g} points or more while this host logged usage, over the last {LOOKBACK_DAYS:g} "
                 f"days (most moved: {moved:g})")
    return f"UNMEASURED: {found}; {logs.missing}"


def _bounded(logs: Logs, now: float) -> Logs:
    """The readings of the ``LOOKBACK_DAYS`` ending at ``now``. ``confirmed_at`` describes the newest reading: it
    is kept only while that reading is still the newest and it is not after ``now``, else it would date an older
    reading, or the sample, by a sighting the sample never had."""
    cutoff = now - LOOKBACK_DAYS * 86400
    kept = tuple(item for item in logs.readings if cutoff <= item.at <= now)
    newest_before = max(logs.readings, key=lambda item: item.at, default=None)
    newest_after = max(kept, key=lambda item: item.at, default=None)
    same = newest_after is not None and newest_after is newest_before
    seen = logs.confirmed_at if same and (logs.confirmed_at or 0.0) <= now else None
    return replace(logs, readings=kept, confirmed_at=seen)


def build(runtime: str, logs: Logs, now: float, hours: float, roots: Sequence[tuple[str, str]],
          other: str) -> Meter:
    """The meter of one runtime from what its logs hold. The readings are those of the ``LOOKBACK_DAYS`` before
    ``now`` whatever the AI window: a longer ``--ai-hours`` widens the usage, never the conversion history."""
    if logs.problem:
        return Meter(runtime, hours, now, logs, note=f"UNMEASURED: {logs.problem}")
    logs = _bounded(logs, now)
    conversion = recent_conversion(logs.readings, logs.events)
    sessions = session_rates(logs.events, now, hours, roots, other)
    return Meter(runtime, hours, now, logs, sessions, conversion, "" if conversion else _no_conversion(logs))


def absent_cell(runtime: str) -> Row:
    """The cell of a table built WITHOUT this runtime's meter: UNMEASURED, saying so, never a guessed 0."""
    return {"status": "unmeasured", "percent_per_hour": None, "meter": runtime, "unit": UNITS[runtime],
            "note": f"UNMEASURED: this table was built without the {runtime} meter "
                    f"(actor_resources_meters.Scan, plan row 7)"}


Reader = Callable[[float], Logs]


def default_readers(now: float | None = None) -> dict[str, Reader]:
    """The Codex and Grok log readers. Imported here: both import this module's shapes. ``now`` is the sample
    time: Grok checks the accounts of the readings of the ``LOOKBACK_DAYS`` before it only, so a longer AI window
    never brings an older account into the conversion history."""
    import actor_resources_codex
    import actor_resources_grok

    return {"codex": actor_resources_codex.read, "grok": functools.partial(actor_resources_grok.read, now=now)}


class Scan:
    """Each meter on its own thread BESIDE the other readings, under one deadline: ``phase_end`` (absolute, read with
    ``flag``), else ``seconds`` from now. Kept if done in time, else UNMEASURED naming ``flag``, the option that set
    the deadline (#5760, #5768); one raising in time stops it."""

    def __init__(self, hours: float, seconds: float, roots: Sequence[tuple[str, str]], other: str,
                 readers: Mapping[str, Reader] | None = None, now: float | None = None, *,
                 flag: str = "--ai-seconds", phase_end: float | None = None) -> None:  # hstack#5768
        self._deadline = time.monotonic() + seconds if phase_end is None else phase_end  # never re-granted on handoff
        self.flag = flag
        self._now, self._hours = (time.time() if now is None else now), hours
        self._roots, self._other = tuple(roots), other
        self._found: dict[str, Meter] = {}
        self._errors: dict[str, Exception] = {}
        self._result: dict[str, Meter] | None = None
        chosen = default_readers(self._now) if readers is None else readers
        self._threads = {name: threading.Thread(target=self._read, args=(name, reader), daemon=True)
                         for name, reader in chosen.items()}
        for thread in self._threads.values() if self._deadline > time.monotonic() else ():  # no time: no thread
            thread.start()

    def _read(self, name: str, reader: Reader) -> None:
        if time.monotonic() >= self._deadline:  # reached past the deadline: no log is read (hstack#5760)
            return
        since = self._now - max(LOOKBACK_DAYS * 86400, self._hours * 3600)
        try:
            meter = build(name, reader(since), self._now, self._hours, self._roots, self._other)
        except Exception as exc:  # noqa: BLE001  handed to result(), which raises it naming the meter
            if time.monotonic() <= self._deadline:
                self._errors[name] = exc
            else:  # timed out all the same; the cause is still logged, never lost
                getLogger(__name__).exception("the %s meter reader failed after the %s deadline", name, self.flag)
            return
        if time.monotonic() <= self._deadline:  # a late meter stays unpublished: result() reads it as timed out
            self._found[name] = meter

    def _late(self, name: str) -> Meter:
        logs = Logs("", "", "", "", problem=f"the log scan did not finish before the {self.flag} deadline; "
                                            f"rerun with a larger {self.flag}")  # names the flag that cut it
        return build(name, logs, self._now, self._hours, self._roots, self._other)

    def result(self) -> dict[str, Meter]:
        """The meters by runtime, waiting no longer than the deadline; the first answer is the answer."""
        if self._result is None:
            for thread in (thread for thread in self._threads.values() if thread.ident is not None):
                thread.join(max(self._deadline - time.monotonic(), 0.0))
            for name, error in sorted(self._errors.items()):
                raise RuntimeError(f"actor_resources_meters: the {name} meter failed: {error!r}") from error
            self._result = {name: self._found[name] if name in self._found else self._late(name)
                            for name in self._threads}
        return self._result

    def late(self) -> list[str]:  # the meters ``result`` read UNMEASURED: not finished before the deadline
        return sorted(name for name in self.result() if name not in self._found)

    def document(self) -> Row:
        return {name: meter.document() for name, meter in self.result().items()}
