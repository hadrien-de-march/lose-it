"""The DESIGNED sample of ``ci_pool_tier_wait_<tier>``: which runs of the 7-day window have their jobs read.

A member such as hstack runs ~2,600 workflows in 7 days (mostly scheduled janitors and watchdogs), so reading every
run's jobs can never fit the board's GitHub call budget (hstack#5711). The sample is therefore designed, not cut off:

* the window is divided into fixed slices of :data:`SLICE_HOURS` hours, aligned to the epoch (so a slice's runs
  listing has the same request path from one board run to the next and its cached pages keep serving);
* the runs of a slice that can hold an Agent Review (:func:`may_hold_review`) and are no bulk candidate (below) are
  drawn and weighed by themselves.
  They are few among a member's runs: drawn with all the others, 2 to 22 reviews stood for a week's 1,600, and the
  p90 of ``review`` moved between 25 s and 16 min from one board run to the next (28 December 2026);
* of each such :data:`Stratum`, up to :data:`RUNS_PER_SLICE` runs are read, in a random order that never changes
  (:func:`drawn`), so the runs one board run read are the ones the next board run wants;
* the reads go round by round (every stratum's first pick, then every second pick, ...): the first round is planned
  whole, so every stratum is represented, the later ones as far as the pages that GitHub must be ASKED
  for fit the budget (:func:`plan`). A page kept from an earlier board run costs nothing. It was counted as a call until
  2026-12-28: some 2,900 kept bulk candidates held every slice at one run, and ``quality`` was graded on two jobs;
* every BULK CANDIDATE (:func:`is_bulk_candidate`) is read, first: a bulk run is rare, graded on its own row and never
  allowed to hide behind the sampling. Most candidates are no bulk run but a test run of a few named files, whose
  jobs belong on the tier rows. They are a group of their own, read whole, so each counts once. Until 31 December
  2026 one counted only when it was drawn among all runs of its slice: 10 of 1,838 were, a run stood for up to 343,
  and the p90 of ``tests`` went from 8 to 24 min when another one was drawn.

No GitHub call is made here; :func:`recorded_picks` alone touches the board's cache. The check of a listing's entries
(:func:`run_of`) is here too, for ``pool_tier_github``, which reads them.
"""

from __future__ import annotations

import hashlib
import heapq
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction

from check_platform.context import GhReader, parse_instant
from check_platform.rows import MeasureError

#: Hours of one slice of the window. Epoch-aligned: 7 days span 14 or 15 slices (the two ends are partial).
SLICE_HOURS = 12
#: The most runs read per stratum; a board run without room for them reads fewer (:func:`plan`).
RUNS_PER_SLICE = 6
#: Workflow files whose ``workflow_dispatch`` or ``schedule`` runs are bulk candidates: the after-batch full proof
#: queues every shard at once. Matched on the file name of the run's ``path``, whatever the member repository; the
#: files of a member that can start as many jobs are candidates too (``pool_tier_files``).
BULK_WORKFLOW_FILES = ("deploy-candidate.yml",)
BULK_EVENTS = ("workflow_dispatch", "schedule")
#: The workflows that hold an Agent Review job, and the events that start one: the CI of a pull request, and a review
#: started by hand. A push runs ``ci.yml`` without a review.
REVIEW_WORKFLOW_FILES = ("ci.yml", "agent-pr-review.yml")
REVIEW_EVENTS = ("pull_request", "workflow_dispatch")
#: The groups of a slice's runs, each drawn and weighed by itself; the candidates are read whole, never drawn.
REVIEWS, CANDIDATES, OTHERS = "runs that can hold a review", "bulk candidates", ""
#: A part of a member's window: the slice, and the group.
Part = tuple[int, str]
#: What is drawn from and weighed by itself: ``(member, part)``.
Stratum = tuple[str, Part]

_SLICE_SECONDS = SLICE_HOURS * 3600


@dataclass(frozen=True)
class Run:
    id: int
    attempt: int
    event: str
    created: datetime
    #: File name of the run's workflow (``deploy-candidate.yml``); empty when the listing carried no path.
    workflow: str = ""
    #: False while the run is queued or running: it is listed, so it holds its place, and never sampled.
    completed: bool = True
    #: True when the member's own file of that name can start a bulk of jobs (``pool_tier_files.marked``).
    large_file: bool = False


def workflow_file(path: str) -> str:
    """The workflow file name of a run's ``path`` (``.github/workflows/ci.yml@refs/heads/main`` -> ``ci.yml``)."""
    return path.split("@", 1)[0].rsplit("/", 1)[-1]


def run_of(entry: dict[str, object], path: str) -> Run:
    """The listed run; a misshapen entry raises naming the call."""
    run_id, attempt, event = entry.get("id"), entry.get("run_attempt"), entry.get("event")
    status = entry.get("status")
    if type(run_id) is not int or type(attempt) is not int or attempt < 1 or not isinstance(event, str) \
            or not isinstance(status, str):
        raise MeasureError(f"gh api {path}", f"invalid run entry {str(entry)[:200]}")
    try:
        created = parse_instant(str(entry.get("created_at")))
    except ValueError as exc:
        raise MeasureError(f"gh api {path}", f"run {run_id} created_at {entry.get('created_at')!r}: {exc}") from exc
    return Run(run_id, attempt, event, created, workflow_file(str(entry.get("path") or "")), status == "completed")


def is_bulk_candidate(run: Run) -> bool:
    """A dispatched or scheduled run of a workflow that can queue a bulk of jobs: always read."""
    return run.event in BULK_EVENTS and (run.large_file or run.workflow in BULK_WORKFLOW_FILES)


def may_hold_review(run: Run) -> bool:
    return run.event in REVIEW_EVENTS and run.workflow in REVIEW_WORKFLOW_FILES


def part_of(run: Run) -> Part:
    group = CANDIDATES if is_bulk_candidate(run) else REVIEWS if may_hold_review(run) else OTHERS
    return slice_index(run.created), group


def slice_index(instant: datetime) -> int:
    return int(instant.timestamp() // _SLICE_SECONDS)


def slice_start(index: int) -> datetime:
    return datetime.fromtimestamp(index * _SLICE_SECONDS, tz=UTC)


def slice_end(index: int) -> datetime:
    return slice_start(index) + timedelta(seconds=_SLICE_SECONDS)


def part_text(part: Part) -> str:
    index, group = part
    return f"{slice_start(index):%Y-%m-%d %H:%M}Z slice{f' ({group})' if group else ''}"


def window_slices(since: datetime, now: datetime) -> range:
    """The slice indices the window ``since`` .. ``now`` touches, oldest first."""
    return range(slice_index(since), slice_index(now) + 1)


def by_part(runs: Iterable[Run]) -> dict[Part, list[Run]]:
    """One member's runs grouped by :data:`Part`, each group in the order given (newest first)."""
    groups: dict[Part, list[Run]] = {}
    for run in runs:
        groups.setdefault(part_of(run), []).append(run)
    return groups


def drawn(runs: Sequence[Run], count: int) -> list[Run]:
    """``count`` runs in the order of their ids' digests, all when fewer: a random draw that every board run repeats.
    The draw of k runs is the start of a longer one, and a run that joins the group displaces at most one. A group read
    whole keeps that order too: the plan can stop after its first run, which may not be the newest by rule."""
    return heapq.nsmallest(count, runs, key=lambda run: hashlib.sha256(str(run.id).encode()).digest())


def plan(strata: dict[Stratum, list[Run]], known: Collection[tuple[str, Run]],
         kept: Callable[[tuple[str, Run]], bool], budget: int) -> list[tuple[str, Run]]:
    """``(member, run)`` in reading order: round by round, each round one more run of every stratum.
    A later round takes a run whose jobs are not ``kept`` only while the runs to ask GitHub for stay within ``budget``;
    the ``known`` bulk candidates, read whatever is drawn, count first. The first round is planned whole: a budget too
    small even for that runs dry and the sample says so."""
    draws = {key: drawn(runs, RUNS_PER_SLICE) for key, runs in sorted(strata.items())}
    asked = {item for item in known if not kept(item)}
    order: list[tuple[str, Run]] = []
    for rank in range(RUNS_PER_SLICE):
        for item in [(member, runs[rank]) for (member, _part), runs in draws.items() if rank < len(runs)]:
            if item not in asked and not kept(item):
                if rank and len(asked) >= budget:
                    continue
                asked.add(item)
            order.append(item)
    return order


def recorded_picks(gh: GhReader, strata: dict[Stratum, list[Run]], known: Collection[tuple[str, Run]],
                   kept: Callable[[tuple[str, Run]], bool], budget: int,
                   truncated: list[str]) -> list[tuple[str, Run]]:
    """The :func:`plan` of this board run, recorded; an offline replay reads the recorded one instead of planning
    again: runs have left the window since and it has another budget, so its own plan would pick runs whose jobs were
    never read. A pick that left the window is dropped, and a stratum left without any is named in ``truncated``."""
    key = "tier-wait:picks"
    saved = gh.remember(key, -1.0, lambda: [[member, run.id] for member, run in plan(strata, known, kept, budget)])
    if not isinstance(saved, list) or not all(
            isinstance(item, list) and [type(part) for part in item] == [str, int] for item in saved):
        raise MeasureError(f"read the cached {key}", f"expected [member, run id] pairs, got {str(saved)[:200]}")
    listed = {(member, run.id): (member, run) for (member, _part), runs in strata.items() for run in runs}
    picks = [listed[(member, run_id)] for member, run_id in saved if (member, run_id) in listed]
    covered = {(member, part_of(run)) for member, run in picks}
    truncated.extend(f"{member}: every sampled run of the {part_text(part)} has left the window"
                     for member, part in sorted(strata.keys() - covered))
    return picks


#: One sampled job's wait in seconds and its stratum weight (listed runs / read runs).
Weighted = tuple[float, Fraction | int]


def weighted_p90(waits: Sequence[Weighted]) -> float:
    """The weighted nearest-rank 90th percentile: the smallest wait at which the cumulative weight reaches 90 % of
    the total. Each stratum is sampled at its own fraction, so a job stands for ``weight`` jobs of the window; equal
    weights give the plain nearest-rank p90. The arithmetic is exact, so a cumulative weight that IS 90 % reaches the
    rank whatever the weights are (181 runs read at 6 a slice weigh 181/6 each)."""
    ordered = sorted(waits)
    rank = Fraction(9, 10) * sum(weight for _wait, weight in ordered)
    cumulative = Fraction(0)
    for wait, weight in ordered:
        cumulative += weight
        if cumulative >= rank:
            return wait
    raise ValueError(f"weighted p90 rank {rank} exceeds the cumulative weight {cumulative}")
