"""Section ``ci``: why the pool's boxes sit idle, and how often a scaler tick dies (hstack#5753).

A consumer's retro (finding F42, cited in hstack#5753) measured runners idle beside a queue, ~80 % of it boxes up
and waiting for their JIT config, and ~3 fatal scaler ticks an hour where one box's mint error ended the tick for
every box. The scaler now appends one row per tick to ``hcloud-ci-scaler.tick-metrics.jsonl``
(``hcloud_ci_scaler_tick_metrics.py``), next to its served ledger: the tick's outcome and its idle boxes by cause.
The row ``ci_pool_idle_cause`` integrates them:

* idle runner-hours per hour, by cause: each row's idle counts held until the next row (at most ``MAX_GAP``, so a
  stopped scaler is not read as idle boxes), a fatal row carrying the previous reading over. It charges a box handed
  a job seconds after the reading for the whole gap, so it says why boxes idle, never how long (hstack#6293);
* fatal ticks per hour, and the box failures the ticks recorded and survived.

Both over the last hour and the last 24 hours (over the span the file covers, when shorter, said so).

* WARN: a fatal tick in the last hour (the value names its reason);
* PASS: none (the idle split is a measurement with no ruled target: it is reported, not graded);
* NA: no ``check_platform.pool_served_ledger`` is declared, or no metrics file sits beside it;
* UNKNOWN: a file or a row cannot be read (the row names it);
* UNMEASURED: the newest row is over ``STALE_SECONDS`` old, so the scaler is not ticking.

The row ``ci_pool_idle_beside_queue`` says how long: the runner-hours idle beside a queued job of their kind over the
last 24 hours, summed from each runner's own idle time (``idle_beside_queue``, with GitHub's job records), against
``check_platform.pool_idle_beside_queue_warn_hours``. What is left out of the figure can only add to it:

* WARN: over the bound, also when the figure is a lower bound (``at least``);
* PASS: at or under it, every listing resolved and at least half the window covered by named ticks; ``at least`` when a
  shorter part is not covered, and the value then names what is left out;
* UNMEASURED: at or under it with an unresolved listing or under half the window covered; or no tick names its idle
  runners (an older scaler);
* NA and UNKNOWN: as above.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from check_platform.context import Context, GhReader, expand, guarded, parse_instant
from check_platform.idle_beside_queue import CAUSES, Listing, Span, parse_listing
from check_platform.idle_beside_queue_jobs import JOBS_JQ, Ask, Beside, beside, kept_store
from check_platform.owner_reader import owner_asker
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_pool_idle_cause"
BESIDE_ROW = "ci_pool_idle_beside_queue"
#: The scaler's file name, schema version and outcomes (``hcloud_ci_scaler_tick_metrics``; a test pins them).
METRICS_NAME = "hcloud-ci-scaler.tick-metrics.jsonl"
METRICS_VERSION = 1
OUTCOMES = ("clean", "box_failures", "fatal", "blind")
RECENT = timedelta(hours=1)
WINDOW = timedelta(hours=24)
#: A gap between two rows longer than this is the scaler not ticking: its boxes are not counted idle past it.
MAX_GAP = timedelta(minutes=10)
STALE_SECONDS = 1800
TARGET = ("no scaler tick dies for one box's failure (no fatal tick in the last hour); idle runner-hours per hour "
          "measured by cause: waiting for config, no job, other (hstack#5753, a consumer's retro F42)")
# UNVALIDATED: under half the window covered by named ticks, a figure under the bound says little about the day.
MIN_COVERED_SHARE = 0.5
BESIDE_OVER = ("read the largest class: config is a box slow to get its config, pickup a listening runner slow to take "
               "a job, elsewhere a runner listening in a repository with no queued job, no supply a failed wipe or an "
               "unread repository; the scaler's log names the box")
BESIDE_GAP = ("run the board again without --offline: each run reads and keeps more job records; when ticks are "
              "missing, check that the pool scaler's scheduled job still ticks")


@dataclass(frozen=True)
class Tick:
    """One metrics row, as far as this row reads it."""

    at: datetime
    outcome: str
    fatal: str | None
    box_failures: int
    idle: dict[str, int] | None
    #: The runners the tick read idle and the jobs it read queued; ``None``: no reading, or an older scaler's row.
    listing: Listing | None = None


def _tick(node: object) -> Tick:
    if not isinstance(node, dict) or node.get("v") != METRICS_VERSION:
        raise ValueError(f"expected a version-{METRICS_VERSION} row, got {str(node)[:200]}")
    idle = node["idle"]
    if idle is not None and (not isinstance(idle, dict) or set(idle) != set(CAUSES)
                             or not all(isinstance(idle[c], int) and not isinstance(idle[c], bool) for c in CAUSES)):
        raise ValueError(f"idle must be null or carry the integer counts {list(CAUSES)}, got {idle!r}"[:300])
    failures = node["box_failures"]
    if isinstance(failures, bool) or not isinstance(failures, int):
        raise ValueError(f"box_failures must be an integer, got {failures!r}")
    fatal, outcome = node["fatal"], node["outcome"]
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown tick outcome {outcome!r} (known {list(OUTCOMES)})"[:300])
    return Tick(parse_instant(str(node["at"])), str(outcome), None if fatal is None else str(fatal),
                failures, None if idle is None else {cause: int(idle[cause]) for cause in CAUSES},
                parse_listing(node["listing"]) if node.get("listing") is not None else None)


def read_ticks(path: Path) -> list[Tick]:
    """Every row of ``path`` and of its rotated ``.1``, oldest first; an unreadable line raises naming its
    file and line number, whatever is wrong with it."""
    ticks: list[Tick] = []
    for part in (path.with_name(path.name + ".1"), path):
        if not part.exists():
            continue
        try:
            rows = part.read_bytes().splitlines()
        except OSError as exc:
            raise MeasureError(f"read {part}", f"{type(exc).__name__}: {exc}") from exc
        for number, row in enumerate(rows, start=1):
            if not row.strip():
                continue
            try:
                ticks.append(_tick(json.loads(row.decode("utf-8"))))
            except (ValueError, KeyError, TypeError) as exc:
                raise MeasureError(f"read {part}:{number}", f"{type(exc).__name__}: {exc}") from exc
    return sorted(ticks, key=lambda tick: tick.at)


@dataclass(frozen=True)
class Window:
    """One window's integration: hours covered, idle runner-hours by cause, fatal ticks and their last reason."""

    hours: float
    idle: dict[str, float]
    fatal: int
    box_failures: int
    last_fatal: str | None


def integrate(ticks: Sequence[Tick], *, start: datetime, now: datetime) -> Window:
    """Idle runner-hours by cause between ``start`` and ``now``, each row's counts held until the next row (at most
    ``MAX_GAP``), a row with no reading carrying the previous one only across no gap longer than that; and the fatal
    ticks inside the window."""
    idle = dict.fromkeys(CAUSES, 0.0)
    held: dict[str, int] | None = None
    for index, tick in enumerate(ticks):
        if index and tick.at - ticks[index - 1].at > MAX_GAP:  # the scaler stopped: nothing carries across it
            held = None
        held = tick.idle if tick.idle is not None else held
        until = ticks[index + 1].at if index + 1 < len(ticks) else now
        begin, end = max(tick.at, start), min(until, tick.at + MAX_GAP, now)
        if held is None or end <= begin:
            continue
        for cause in CAUSES:
            idle[cause] += held[cause] * (end - begin).total_seconds() / 3600.0
    inside = [tick for tick in ticks if start <= tick.at <= now]
    fatal = [tick for tick in inside if tick.outcome == "fatal"]
    first = ticks[0].at if ticks else now
    hours = max((now - max(start, first)).total_seconds() / 3600.0, 0.0)
    return Window(hours, idle, len(fatal), sum(tick.box_failures for tick in inside),
                  fatal[-1].fatal if fatal else None)


def beside_of(gh: GhReader, store: GhReader, ticks: Sequence[Tick], span: Span, *, now: datetime,
              offline: bool, ask: Ask | None = None) -> Beside:
    """The runner-hours idle beside a queue in ``span``, from every tick read (one past the span ends its last)."""
    listings = sorted((tick.listing for tick in ticks if tick.listing is not None), key=lambda listing: listing.at)
    unnamed = sum(1 for tick in ticks if span.start <= tick.at < span.end and tick.listing is None
                  and tick.idle is not None and any(tick.idle.values()))
    return beside(gh, store, listings, span, unnamed=unnamed, now=now, offline=offline, ask=ask)


def describe(window: Window, label: str) -> str:
    """``label``: idle runner-hours per hour by cause, fatal ticks per hour, box failures; over the covered span."""
    if window.hours <= 0:
        return f"{label}: no tick recorded"
    rate = {cause: window.idle[cause] / window.hours for cause in CAUSES}
    total = sum(rate.values())
    return (f"{label} ({window.hours:.1f} h covered): idle {total:.2f} runner-h/h (waiting for config "
            f"{rate['waiting_for_config']:.2f}, no job {rate['no_job']:.2f}, other {rate['other']:.2f}), "
            f"{window.fatal / window.hours:.1f} fatal tick(s)/h ({window.fatal}), {window.box_failures} box "
            f"failure(s) survived")


def _row(ctx: Context, path: Path) -> Row:
    evidence = (str(path),)
    if not path.exists() and not path.with_name(path.name + ".1").exists():
        return Row(ROW, SECTION, Status.NA, f"no scaler tick metrics at {path}: no pool scaler on this host has "
                                            "written them (hstack#5753)", TARGET, evidence)
    ticks = read_ticks(path)
    if not ticks:
        return Row(ROW, SECTION, Status.UNMEASURED, f"{path} holds no tick row", TARGET, evidence)
    recent = integrate(ticks, start=ctx.now - RECENT, now=ctx.now)
    day = integrate(ticks, start=ctx.now - WINDOW, now=ctx.now)
    value = f"{describe(recent, 'last 1 h')}; {describe(day, 'last 24 h')}"[:VALUE_CHARS]
    age = (ctx.now - ticks[-1].at).total_seconds()
    if age > STALE_SECONDS:
        return Row(ROW, SECTION, Status.UNMEASURED, f"newest tick {ctx.when(ticks[-1].at)} ({age / 60.0:.0f} min "
                                                    f"ago); {value}"[:VALUE_CHARS], TARGET, evidence,
                   action="the scaler stopped ticking or stopped writing its metrics: read its launchd log for FATAL")
    if recent.fatal:
        warned = f"{value}; last fatal: {recent.last_fatal}"[:VALUE_CHARS]
        return Row(ROW, SECTION, Status.WARN, warned, TARGET, evidence,
                   action="read the scaler log's FATAL line for that tick: a failure common to every box (credentials, "
                          "quota, GitHub failing every mint) or a state-file failure; one box's failure is a BOX "
                          "FAILURE line and never fatal")
    return Row(ROW, SECTION, Status.PASS, value, TARGET, evidence)


def recorded(path: Path) -> bool:
    """Whether a scaler ever wrote its metrics at ``path``."""
    return path.exists() or path.with_name(path.name + ".1").exists()


def beside_target(warn_hours: int) -> str:
    return (f"at most {warn_hours} runner-hours idle beside a queued job of their kind over the last 24 h, summed from "
            "each runner's own idle time (check_platform.pool_idle_beside_queue_warn_hours)")


def grade_beside(found: Beside, warn_hours: int) -> tuple[Status, str]:
    """The grade and its action. A figure over the bound WARNs with or without gaps, since they only add to it."""
    reading = found.reading
    if reading.total() > warn_hours:
        return Status.WARN, BESIDE_OVER
    if reading.unresolved or reading.covered_h < MIN_COVERED_SHARE * WINDOW.total_seconds() / 3600.0:
        return Status.UNMEASURED, BESIDE_GAP
    return Status.PASS, ""


def _beside_row(ctx: Context, path: Path) -> Row:
    evidence, target = (str(path),), beside_target(ctx.board.pool_idle_beside_queue_warn_hours)
    if not recorded(path):
        return Row(BESIDE_ROW, SECTION, Status.NA, f"no scaler tick metrics at {path}", target, evidence)
    store = kept_store(ctx.board, ctx.home, ctx.now, login=ctx.evidence.github_login, offline=ctx.offline)
    span = Span(ctx.now - WINDOW, ctx.now)
    found = beside_of(ctx.gh, store, read_ticks(path), span, now=ctx.now, offline=ctx.offline,
                      ask=owner_asker(ctx, JOBS_JQ))
    nothing = found.nothing()
    if nothing:
        value = "; ".join([nothing, *found.notes()])
        return Row(BESIDE_ROW, SECTION, Status.UNMEASURED, value[:VALUE_CHARS], target, evidence,
                   action="install the pool scaler's newest snapshot when its ticks name no runner; otherwise run the "
                          "board again: each run reads and keeps more job records")
    value = "; ".join([f"last 24 h: {found.describe()}", *found.notes(), *found.gaps()])
    status, action = grade_beside(found, ctx.board.pool_idle_beside_queue_warn_hours)
    return Row(BESIDE_ROW, SECTION, status, value[:VALUE_CHARS], target, evidence, action)


def collect(ctx: Context) -> list[Row]:
    ledger = ctx.board.pool_served_ledger
    if ledger is None:
        return [Row(row, SECTION, Status.NA, "no pool scaler declared: check_platform.pool_served_ledger is unset",
                    "no target") for row in (ROW, BESIDE_ROW)]
    path = expand(ledger, ctx.home).with_name(METRICS_NAME)
    return [*guarded(ROW, SECTION, TARGET, lambda: _row(ctx, path)),
            *guarded(BESIDE_ROW, SECTION, beside_target(ctx.board.pool_idle_beside_queue_warn_hours),
                     lambda: _beside_row(ctx, path))]
