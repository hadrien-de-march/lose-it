"""The DESIGNED sample of ``ci_pool_tier_wait_<tier>``: which runs of the 7-day window have their jobs read.

A member such as hstack runs ~2,600 workflows in 7 days (mostly scheduled janitors and watchdogs), so reading every
run's jobs can never fit the board's GitHub call budget (hstack#5711). The sample is therefore designed, not cut off:

* the window is divided into fixed slices of :data:`SLICE_HOURS` hours, aligned to the epoch (so a slice's runs
  listing has the same request path from one board run to the next and its cached pages keep serving);
* per member and slice, at most K runs are read, picked EVENLY across the slice's runs by creation time, never the
  newest first. K is the largest value up to :data:`RUNS_PER_SLICE` whose reads fit the call budget left after the
  listings (:func:`fit_plan`), so every member and every slice of the window is represented;
* the reads go round by round (every stratum's first pick, then every second pick, ...), so a budget that runs out
  halfway still leaves every slice sampled;
* every BULK CANDIDATE (:func:`is_bulk_candidate`) is read besides, first: a bulk run is rare, graded on its own row
  and never allowed to hide behind the sampling.

No GitHub call is made here; :func:`recorded_picks` alone touches the board's cache. The checks of a listing's entries and pages (:func:`run_of`,
:func:`page_problem`, :func:`first_page_change`) are here too, for ``pool_tier_github``, which reads them.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction

from check_platform.context import GhReader, parse_instant
from check_platform.rows import MeasureError

#: Hours of one slice of the window. Epoch-aligned: 7 days span 14 or 15 slices (the two ends are partial).
SLICE_HOURS = 12
#: The most runs read per member and slice; the budget can lower it (:func:`fit_plan`), never raise it.
RUNS_PER_SLICE = 6
#: Workflow files whose ``workflow_dispatch`` or ``schedule`` runs are bulk candidates: the after-batch full proof
#: queues every shard at once. Matched on the file name of the run's ``path``, whatever the member repository.
BULK_WORKFLOW_FILES = ("deploy-candidate.yml",)
BULK_EVENTS = ("workflow_dispatch", "schedule")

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


def page_problem(total: int, seen: set[int], again: int, runs: list[Run], page: int) -> str | None:
    """Why page ``page`` does not belong to the listing page 1 counted, or ``None``."""
    if again != total:
        return f"page 1 counted {total} runs, page {page} counts {again}"
    repeated = [run.id for run in runs if run.id in seen]
    # a run left the front and another entered: the same total, shifted pages
    return f"run {repeated[0]} repeated on page {page} at total_count {total}" if repeated else None


def first_page_change(total: int, first: list[int], again: int, now: list[int]) -> str:
    """What moved on page 1, as the runs that left and entered (never the 100 entries of each read: the row value is
    cut at a few hundred characters and would hide the change)."""
    gone, new = [run for run in first if run not in now], [run for run in now if run not in first]
    return (f"the first page changed at total_count {total} -> {again}: left {gone[:4]} ({len(gone)}), entered "
            f"{new[:4]} ({len(new)})" + ("" if gone or new else ", same runs in another order"))


def is_bulk_candidate(run: Run) -> bool:
    """A dispatched or scheduled run of a workflow known to queue a bulk of jobs: always read, sampled or not."""
    return run.event in BULK_EVENTS and run.workflow in BULK_WORKFLOW_FILES


def slice_index(instant: datetime) -> int:
    return int(instant.timestamp() // _SLICE_SECONDS)


def slice_start(index: int) -> datetime:
    return datetime.fromtimestamp(index * _SLICE_SECONDS, tz=UTC)


def slice_end(index: int) -> datetime:
    return slice_start(index) + timedelta(seconds=_SLICE_SECONDS)


def window_slices(since: datetime, now: datetime) -> range:
    """The slice indices the window ``since`` .. ``now`` touches, oldest first."""
    return range(slice_index(since), slice_index(now) + 1)


def by_slice(runs: Iterable[Run]) -> dict[int, list[Run]]:
    """The runs grouped by slice, each group in the order given (newest first)."""
    groups: dict[int, list[Run]] = {}
    for run in runs:
        groups.setdefault(slice_index(run.created), []).append(run)
    return groups


def pick_evenly(runs: Sequence[Run], count: int) -> list[Run]:
    """``count`` runs spread evenly over ``runs``: the middle of each of ``count`` equal parts; all when fewer."""
    total = len(runs)
    if count >= total:
        return list(runs)
    return [runs[(2 * part + 1) * total // (2 * count)] for part in range(count)]


def plan(strata: dict[tuple[str, int], list[Run]], count: int) -> list[tuple[str, Run]]:
    """``(member, run)`` in reading order: round by round, each round one pick of every stratum (member, slice)."""
    picks = {key: pick_evenly(runs, count) for key, runs in strata.items()}
    order: list[tuple[str, Run]] = []
    for rank in range(count):
        order.extend((member, picks[(member, index)][rank])
                     for member, index in sorted(picks) if rank < len(picks[(member, index)]))
    return order


def fit_plan(strata: dict[tuple[str, int], list[Run]], known: Collection[tuple[str, Run]],
             budget: int) -> list[tuple[str, Run]]:
    """The :func:`plan` of the largest K up to :data:`RUNS_PER_SLICE` whose DISTINCT reads, the picks together with
    the ``known`` bulk candidates (a candidate the sample also picks is one read, not two), fit ``budget`` calls (one
    page of jobs per run). At least K = 1: a budget too small even for that runs dry and the sample says so."""
    for count in range(RUNS_PER_SLICE, 1, -1):
        order = plan(strata, count)
        if len(set(known).union(order)) <= budget:
            return order
    return plan(strata, 1)


def recorded_picks(gh: GhReader, strata: dict[tuple[str, int], list[Run]], known: Collection[tuple[str, Run]],
                   budget: int, truncated: list[str]) -> list[tuple[str, Run]]:
    """The :func:`fit_plan` of this board run, recorded; an offline replay reads the recorded one instead of planning
    again: runs have left the window since and it has another budget, so its own plan would pick runs whose jobs were
    never read. A pick that left the window is dropped, and a slice left without any is named in ``truncated``."""
    key = "tier-wait:picks"
    saved = gh.remember(key, -1.0, lambda: [[member, run.id] for member, run in fit_plan(strata, known, budget)])
    if not isinstance(saved, list) or not all(
            isinstance(item, list) and [type(part) for part in item] == [str, int] for item in saved):
        raise MeasureError(f"read the cached {key}", f"expected [member, run id] pairs, got {str(saved)[:200]}")
    listed = {(member, run.id): (member, run) for (member, _index), runs in strata.items() for run in runs}
    picks = [listed[(member, run_id)] for member, run_id in saved if (member, run_id) in listed]
    covered = {(member, slice_index(run.created)) for member, run in picks}
    truncated.extend(f"{member}: every sampled run of the {slice_start(index):%Y-%m-%d %H:%M}Z slice has left the window"
                     for member, index in sorted(strata.keys() - covered))
    return picks


#: One sampled job's wait in seconds and its stratum weight (listed runs / read runs of its member and slice).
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
