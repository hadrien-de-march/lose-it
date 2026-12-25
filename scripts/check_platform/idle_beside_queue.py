"""Runner-hours idle beside a queue, summed from each runner's own idle time (hstack#6293). Pure: no clock, no network.

Holding every idle runner a scaler tick counted until the next tick over-counts: a box handed a job seconds after the
reading was charged the whole gap (a consumer measured 18.88 h that way on a day whose runners were idle 4.67 h). The
one reading here serves check-platform's ``ci_pool_idle_beside_queue`` row and the retrospective's ``ci-scaler``
source, so both report the same figure.

Two inputs:

* the ``listing`` of each tick-metrics row (``hcloud_ci_scaler_tick_metrics.idle_listing``): the instant the tick read
  its boxes, the idle ones by cause with their names, and the queued jobs a box of their kind can take, by kind,
  repository and run;
* GitHub's job records of the runs those jobs belong to (``idle_beside_queue_jobs``).

A runner listed idle while a job of its kind waits is idle beside a queue from that reading until the earliest of the
next reading, the start of the last job of its kind listed there, and its own next job start. The time GitHub says it
ran a job is taken out, and its intervals are joined, so no listing and no job counts twice. The class says why it was
idle: ``config`` (awaiting a config), ``pickup`` (listening in a repository with a queued job), ``elsewhere``
(listening in a repository with none) or ``no supply`` (a failed wipe, or a repository that was not read).

A queue listing can be stale: GitHub may still list a job as queued after it started. So every listed job's own record
is read, also when the next reading lists the job again, and the record decides.

Missing data is never zero: it makes the figure a LOWER bound. A listing is UNRESOLVED, named and left out, when a job
record it needs was not read (its runner may have been running that very job) or when nothing ends it within
:data:`MAX_GAP`. The newest listing is measured once the next tick ends it.

Two things the scaler's reading does not say. A job queued and taken between two readings is in no listing: its runner
counts as idle past that start, at most to the next reading, unless another job of the same run was read. A job GitHub
itself holds back (``max-parallel``) is not told apart from a waiting one.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, NamedTuple

#: A silence longer than this between two readings is a stopped scaler: nothing is held across it.
MAX_GAP: Final = timedelta(minutes=10)
#: The scaler's idle causes (``hcloud_ci_scaler_tick_metrics.CAUSES``; a test pins them).
CAUSES: Final = ("waiting_for_config", "no_job", "other")
CONFIG, PICKUP, ELSEWHERE, NO_SUPPLY = "config", "pickup", "elsewhere", "no supply"
CLASSES: Final = (CONFIG, PICKUP, ELSEWHERE, NO_SUPPLY)

Interval = tuple[datetime, datetime]


class Run(NamedTuple):
    """One workflow run of one repository: the unit GitHub's job records are read by."""

    repo: str
    id: int


class Job(NamedTuple):
    run: Run
    id: int


@dataclass(frozen=True)
class Runner:
    """One idle runner of a listing; ``listens`` is the repository it is registered in, when one is known."""

    name: str
    kind: str
    cause: str
    listens: str | None


@dataclass(frozen=True)
class Listing:
    """One tick's reading: its instant, its idle runners, and the queued jobs by kind."""

    at: datetime
    runners: tuple[Runner, ...]
    queued: Mapping[str, frozenset[Job]]


@dataclass(frozen=True)
class JobRecord:
    """GitHub's record of a job: who ran it and when (``started`` is ``None`` for a job no runner took)."""

    runner: str | None
    started: datetime | None
    completed: datetime | None
    #: When GitHub was read, for a job it said was still running: its runner was busy at least until then.
    observed_at: datetime | None = None


#: The job records of each run that was read; an absent run or job was not read.
Records = Mapping[Run, Mapping[int, JobRecord]]


@dataclass(frozen=True)
class Span:
    start: datetime
    end: datetime

    def hours_of(self, intervals: Iterable[Interval]) -> float:
        return sum(max(0.0, (min(end, self.end) - max(start, self.start)).total_seconds())
                   for start, end in intervals) / 3600.0


@dataclass
class Reading:
    """Runner-hours by class over a span, a lower bound while ``unresolved`` or uncovered hours are not empty."""

    hours: dict[str, float] = field(default_factory=lambda: dict.fromkeys(CLASSES, 0.0))
    #: Hours of the span between two readings at most :data:`MAX_GAP` apart, and those that are not.
    covered_h: float = 0.0
    uncovered_h: float = 0.0
    #: The part of ``uncovered_h`` after the newest listing, which the next tick will cover: the only expected one.
    pending_h: float = 0.0
    listings: int = 0
    unresolved: list[str] = field(default_factory=list)
    wanted_jobs: int = 0
    unread_jobs: int = 0

    def total(self) -> float:
        return sum(self.hours.values())


def _text(node: Mapping[str, object], key: str) -> str:
    value = node[key]
    if not isinstance(value, str) or not value:
        raise ValueError(f"listing {key!r} must be a non-empty string, got {value!r}"[:300])
    return value


def _object(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"listing {what} must be an object, got {value!r}"[:300])
    return {str(key): item for key, item in value.items()}


def _runner(node: object, cause: str) -> Runner:
    entry = _object(node, f"idle runner under {cause!r}")
    return Runner(_text(entry, "box"), _text(entry, "kind"), cause,
                  _text(entry, "listens") if "listens" in entry else None)


def _jobs(by_repo: object) -> frozenset[Job]:
    found: set[Job] = set()
    for repo, runs in _object(by_repo, "queued kind").items():
        for run, ids in _object(runs, f"queued repository {repo!r}").items():
            if not isinstance(ids, list) or not all(isinstance(one, int) and not isinstance(one, bool) for one in ids):
                raise ValueError(f"listing run {run!r} must list integer job ids, got {ids!r}"[:300])
            found.update(Job(Run(repo, int(run)), one) for one in ids)
    return frozenset(found)


def parse_listing(node: object) -> Listing:
    """The ``listing`` of a tick-metrics row; any other shape raises ``ValueError`` or ``KeyError`` naming it."""
    entry = _object(node, "row field")
    at = datetime.fromisoformat(_text(entry, "at"))
    if at.tzinfo is None:
        raise ValueError(f"listing 'at' {entry['at']!r} carries no time zone")
    idle = _object(entry["idle"], "'idle'")
    if set(idle) != set(CAUSES):
        raise ValueError(f"listing 'idle' must carry the causes {list(CAUSES)}, got {sorted(idle)}")
    runners: list[Runner] = []
    for cause in CAUSES:
        named = idle[cause]
        if not isinstance(named, list):
            raise ValueError(f"listing cause {cause!r} must be a list of runners, got {named!r}"[:300])
        runners.extend(_runner(one, cause) for one in named)
    queued = {kind: _jobs(jobs) for kind, jobs in _object(entry["queued"], "'queued'").items()}
    return Listing(at, tuple(runners), queued)


def class_of(runner: Runner, jobs: frozenset[Job]) -> str | None:
    """Why ``runner`` idles beside ``jobs``, the queue of its kind; ``None`` when no job of its kind waits."""
    if not jobs:
        return None
    if runner.cause == "waiting_for_config":
        return CONFIG
    if runner.listens is None:
        return NO_SUPPLY
    here = runner.listens.casefold()
    return PICKUP if any(job.run.repo.casefold() == here for job in jobs) else ELSEWHERE


def _beside(listing: Listing) -> list[tuple[Runner, str]]:
    """The runners of ``listing`` idle beside a queue, each with its class."""
    found = [(runner, class_of(runner, listing.queued.get(runner.kind, frozenset()))) for runner in listing.runners]
    return [(runner, why) for runner, why in found if why is not None]


def _gone(current: Listing, following: Listing | None, kind: str) -> frozenset[Job]:
    """The jobs of ``kind`` that ``following`` no longer lists: they started, or were cancelled, in between."""
    jobs = current.queued.get(kind, frozenset())
    return jobs if following is None else jobs - following.queued.get(kind, frozenset())


def _next(listings: Sequence[Listing], index: int) -> Listing | None:
    return listings[index + 1] if index + 1 < len(listings) else None


def _pending(listings: Sequence[Listing], index: int, span: Span) -> bool:
    """The newest listing, whose end the next tick will give."""
    return index + 1 == len(listings) and span.end - listings[index].at <= MAX_GAP


def _inside(listings: Sequence[Listing], span: Span) -> list[int]:
    """The listings that can hold time of ``span``: the pending one and those ended before it are left out."""
    ends = [*(listing.at for listing in listings[1:]), span.end]
    return [index for index, listing in enumerate(listings)
            if span.start - MAX_GAP <= listing.at < span.end and ends[index] > span.start
            and not _pending(listings, index, span)]


def _departed(listings: Sequence[Listing], index: int, kind: str) -> frozenset[Job]:
    """The jobs of ``kind`` that left the queue after the listing (they end it) or since the one before (a runner still
    listed idle may already run one): their records must say when."""
    jobs = _gone(listings[index], _next(listings, index), kind)
    return jobs | _gone(listings[index - 1], listings[index], kind) if index else jobs


def _needed(listings: Sequence[Listing], index: int, kind: str) -> frozenset[Job]:
    """The jobs whose records a listing's runners of ``kind`` need: every one it lists, and those that just left. One
    that the next reading lists again is read too: it may have started all the same."""
    return listings[index].queued.get(kind, frozenset()) | _departed(listings, index, kind)


def _unread(listings: Sequence[Listing], index: int, kind: str, records: Records) -> frozenset[Job]:
    """The needed jobs with no usable record: not read at all, or one that left the queue and does not say when."""
    departed = _departed(listings, index, kind)
    return frozenset(job for job in _needed(listings, index, kind)
                     if job.id not in records.get(job.run, {})
                     or (job in departed and start_of(records, job) is None))


def _asking(listings: Sequence[Listing], span: Span) -> list[tuple[int, str]]:
    """Each listing of ``span`` with each kind of which a runner idles beside a queue."""
    return [(index, kind) for index in _inside(listings, span)
            for kind in sorted({runner.kind for runner, _why in _beside(listings[index])})]


def jobs_to_read(listings: Sequence[Listing], span: Span) -> dict[Run, set[int]]:
    """The jobs whose records :func:`measure` needs over ``span``, by run."""
    wanted: dict[Run, set[int]] = {}
    for index, kind in _asking(listings, span):
        for job in _needed(listings, index, kind):
            wanted.setdefault(job.run, set()).add(job.id)
    return wanted


def start_of(records: Records, job: Job) -> datetime | None:
    """When ``job`` left the queue: its start, or the end of one that never started; ``None`` when not read."""
    record = records.get(job.run, {}).get(job.id)
    return None if record is None else record.started or record.completed


def _queue_left(current: Listing, kind: str, records: Records) -> datetime | None:
    """When the last listed job of ``kind`` left the queue, by GitHub's records; ``None`` when one still waits. The
    caller has checked that every record it needs was read."""
    jobs = current.queued[kind]
    starts = [start for job in jobs if (start := start_of(records, job)) is not None]
    return max(starts) if len(starts) == len(jobs) else None


def _busy(records: Records, listings: Sequence[Listing], span: Span) -> dict[str, list[Interval]]:
    """Each runner's busy time by GitHub. A job with no end yet runs to the reading after its start, or to
    the instant GitHub said it was still running when that is later: a listing can be stale, and an old answer read
    mid-job never hides idle time after it."""
    busy: dict[str, list[Interval]] = {}
    for jobs in records.values():
        for record in jobs.values():
            if record.runner and record.started is not None:
                end = record.completed or min((one.at for one in listings if one.at > record.started),
                                              default=span.end)
                if record.completed is None and record.observed_at is not None:
                    end = max(end, record.observed_at)
                busy.setdefault(record.runner, []).append((record.started, max(record.started, end)))
    return busy


def _end(at: datetime, following: Listing | None, left: datetime | None, busy: Sequence[Interval]) -> datetime | None:
    """Where one listing's idle time ends; ``None`` when nothing bounds it within :data:`MAX_GAP`."""
    bounds = [start for start, _ in busy if start >= at]
    if following is not None:
        bounds.append(following.at)
    if left is not None:
        bounds.append(max(at, left))
    end = min(bounds, default=None)
    return end if end is not None and end - at <= MAX_GAP else None


def _union(spans: Iterable[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _minus(spans: Sequence[Interval], cuts: Iterable[Interval]) -> list[Interval]:
    """``spans`` with every interval of ``cuts`` removed."""
    left = list(spans)
    for cut_start, cut_end in _union(cuts):
        kept: list[Interval] = []
        for start, end in left:
            if start < cut_start:
                kept.append((start, min(end, cut_start)))
            if end > cut_end:
                kept.append((max(start, cut_end), end))
        left = kept
    return left


def _covered(listings: Sequence[Listing], span: Span) -> float:
    pairs = zip(listings, listings[1:], strict=False)
    return span.hours_of((one.at, after.at) for one, after in pairs if after.at - one.at <= MAX_GAP)


def _ends(listings: Sequence[Listing], index: int, records: Records,
          busy: Mapping[str, Sequence[Interval]]) -> list[tuple[Runner, str, datetime | None]]:
    """Each runner idle beside a queue at listing ``index``, its class, and where its idle time ends (``None``:
    unresolved)."""
    current, following = listings[index], _next(listings, index)
    found: list[tuple[Runner, str, datetime | None]] = []
    for runner, why in _beside(current):
        if _unread(listings, index, runner.kind, records):
            found.append((runner, why, None))
            continue
        left = _queue_left(current, runner.kind, records)
        found.append((runner, why, _end(current.at, following, left, busy.get(runner.name, []))))
    return found


def measure(listings: Sequence[Listing], records: Records, span: Span) -> Reading:
    """The runner-hours idle beside a queue in ``span``. ``listings`` are in time order and may reach past it, so the
    reading after the span ends the last one inside it."""
    unread = frozenset[Job]().union(*(_unread(listings, index, kind, records)
                                      for index, kind in _asking(listings, span)))
    covered = _covered(listings, span)
    reading = Reading(covered_h=covered, uncovered_h=span.hours_of([(span.start, span.end)]) - covered,
                      wanted_jobs=sum(len(ids) for ids in jobs_to_read(listings, span).values()),
                      unread_jobs=len(unread))
    if listings and _pending(listings, len(listings) - 1, span):
        reading.pending_h = span.hours_of([(listings[-1].at, span.end)])
    busy = _busy(records, listings, span)
    spans: dict[tuple[str, str], list[Interval]] = {}
    for index in _inside(listings, span):
        at = listings[index].at
        for runner, why, end in _ends(listings, index, records, busy):
            reading.listings += 1
            if end is None:
                reading.unresolved.append(f"{runner.name} ({why}) at {at:%Y-%m-%dT%H:%M:%SZ}")
            else:
                spans.setdefault((runner.name, why), []).append((at, end))
    for (name, why), found in spans.items():
        reading.hours[why] += span.hours_of(_minus(_union(found), busy.get(name, [])))
    return reading
