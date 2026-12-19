"""Per-shard proofs for a deploy: every shard lane green within ``proof_ttl_hours`` on the SHA or an ancestor.

The rule (a slim port of the reference consumer's windowed verifier, as hstack's deploy ruling states it:
"exact-SHA quality plus shards green within" the proof window, 192 h by default since 2026-11-14,
``hstack.pytest_proof_window``):

* the SHARD SET is the jobs whose name starts with one of ``shard_lanes`` in the
  NEWEST COMPLETE producer run whose head the target CONTAINS, created within
  ``proof_ttl_hours``, past the partition fence (``deploy_evidence_partition``:
  identical input blobs, a subtractive input that only gained lines, or by
  default a partition-module edit whose jobs recorded the target's assignment).
  A run is COMPLETE when it ran the whole matrix (a ``schedule`` run, or a ``workflow_dispatch`` whose run
  name does NOT carry :data:`TARGETED_RUN_MARK`: a targeted ``shards=`` dispatch names its selection,
  ``Deploy Candidate — shards 3,7``) and FINISHED with every shard-lane job having actually RUN
  (``success``/``failure``/``timed_out``): a skipped or cancelled job means the matrix never expanded, so the
  run would define a set too small. A targeted run can complete proofs but NEVER defines, so never shrinks,
  the set; no complete run in the window -> MISSING;
* a shard is PROVEN when at least one job of that exact name concluded
  ``success`` within ``proof_ttl_hours`` on a producer run (any event) whose
  head the target contains. Runs are judged per JOB, never by run conclusion,
  and unioned across runs, so a targeted re-proof completes an earlier run.
  A proof is VALID UNTIL EXPIRY (OPERATOR RULING 2026-11-13 "Valid until
  expiry", ported from the reference consumer, #19474 there): test files edited
  after the green job do not void it, only the TTL and the partition fence do;
* no full run in the window -> MISSING with nothing to name; an unreadable
  answer -> UNKNOWN, never MISSING.

A ``shard_callers`` workflow (hstack#2890: Main CI, whose ``Main CI suite`` job CALLS the producer) is read like
the producer, its jobs' ``<caller job> / `` prefix stripped, under two extra conditions: its run name must end
``on <its own head_sha>`` (a caller dispatched on a later tip tested an older commit, so it is skipped), and its
own workflow file joins the partition fence. It has no targeted mode: a finished caller run whose shard jobs all
ran is COMPLETE and may define the set.

A proof from a run on an ANCESTOR of the target counts only when the diff ancestor..target touches nothing the
suite covers (hstack#6236, ``deploy_evidence_ancestor``): v0.15.60 was tagged on a proof 20+ merges old and
shipped red. A rejected run names itself in the MISSING message, and a SATISFIED message names the head it ran on.

``judge`` is pure; the two readers are the only I/O (``deploy_evidence_api``; a finished attempt's jobs come
from ``deploy_evidence_jobs_cache``). "Contains" is GitHub's compare API (``ahead``/``identical``).
"""

from __future__ import annotations

import heapq
import sys
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import IntEnum
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_ancestor import (  # noqa: E402
    AncestorCredit,
    CompareCache,
    apply,
    contains,
    no_eligible_run,
    proof_heads,
    raise_floor,
    rejected_notes,
)
from deploy_evidence_api import (  # noqa: E402
    EvidenceUnavailableError,
    field_int,
    field_text,
    is_on_branch,
    iter_workflow_runs,
    run_jobs,
    workflow_runs,
)
from deploy_evidence_config import EvidenceConfig  # noqa: E402
from deploy_evidence_jobs_cache import CACHE_DIR_NAME, cached_jobs  # noqa: E402
from deploy_evidence_partition import PartitionFence, by_assignment, recorded_assignment  # noqa: E402

#: The run-name mark of a targeted producer dispatch (see the module docstring).
TARGETED_RUN_MARK = " — shards "
COMPLETE_EVENTS = frozenset({"schedule", "workflow_dispatch"})
#: Conclusions of a shard job that actually RAN (a skip or a cancel never did).
RAN_CONCLUSIONS = frozenset({"success", "failure", "timed_out"})
#: Newest runs of a ``shard_callers`` workflow either reader looks at. Main CI runs on every merge (89 runs in
#: 72 h on 2026-10-12), so its history is long; its newest runs carry its current results.
MAX_CALLER_RUNS = 50


class Verdict(IntEnum):
    SATISFIED = 0
    MISSING = 1
    UNKNOWN = 3


@dataclass(frozen=True)
class ShardJob:
    """One shard-lane job of one producer run whose head the target contains."""

    name: str
    run_id: int
    #: The run ran the WHOLE matrix (see the module docstring).
    complete: bool
    run_created_at: datetime
    conclusion: str | None
    completed_at: datetime | None
    url: str
    #: The digest the job recorded, if any, and False when its run's other partition code assigned it otherwise.
    assignment: str | None = None
    counts: bool = True
    #: The run's head, and why an ancestor's run was rejected (hstack#6236).
    head_sha: str = ""
    stale: str = ""
    covered_diff: bool = False

    def rejected(self, note: str, *, covered: bool) -> ShardJob:
        return replace(self, counts=False, stale=note, covered_diff=covered)


@dataclass(frozen=True)
class _Source:
    """A workflow whose runs carry shard jobs: the producer, or a ``shard_callers`` workflow."""

    workflow: str
    #: ``""`` for the producer; ``"<caller job> / "`` for a caller (stripped from each job name).
    job_prefix: str = ""


@dataclass(frozen=True)
class ShardProof:
    verdict: Verdict
    message: str
    proven: dict[str, str]
    owed: tuple[str, ...]


class HistoryTruncatedError(EvidenceUnavailableError):
    """The red guard's walk would need more than a caller's newest :data:`MAX_CALLER_RUNS` runs."""


def _parse_time(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text.replace("Z", "+00:00"))


def judge(jobs: tuple[ShardJob, ...], now: datetime, ttl_hours: int) -> ShardProof:
    """PURE: per-shard TTL rule over contained, partition-compatible producer jobs."""

    since = now - timedelta(hours=ttl_hours)
    per_run: dict[int, set[str]] = {}
    for job in jobs:
        if job.complete and job.run_created_at >= since:
            per_run.setdefault(job.run_id, set()).add(job.name)
    if not per_run:
        return ShardProof(Verdict.MISSING, f"no COMPLETE producer run on the SHA or an ancestor within {ttl_hours} "
                          "h: nothing defines the shard set (a targeted re-proof never does)", {}, ())
    newest = max(per_run)
    expected = sorted(per_run[newest])
    proven: dict[str, str] = {}
    for job in sorted(jobs, key=lambda item: -item.run_id):
        fresh = job.completed_at is not None and job.completed_at >= since
        if job.name in expected and job.counts and job.conclusion == "success" and fresh:
            proven.setdefault(job.name, job.url)
    owed = tuple(name for name in expected if name not in proven)
    if owed:
        return ShardProof(Verdict.MISSING, f"{len(owed)} of {len(expected)} shards have no green run within "
                          f"{ttl_hours} h: {', '.join(owed)}{rejected_notes(jobs, owed)}", proven, owed)
    if reason := no_eligible_run(jobs, per_run):
        return ShardProof(Verdict.MISSING, reason, proven, ())
    return ShardProof(Verdict.SATISFIED, f"all {len(expected)} shards green within {ttl_hours} h (full run "
                      f"{newest}; proof ran on {proof_heads(jobs, proven)})", proven, ())


def _whole_matrix(run: dict[str, object]) -> bool:
    """Whether the run's kind and state let it run the WHOLE matrix (not yet whether every job ran)."""
    event = str(field_text(run, "event", "a producer run"))
    title = str(field_text(run, "display_title", "a producer run"))
    finished = field_text(run, "status", "a producer run") == "completed"
    return finished and event in COMPLETE_EVENTS and TARGETED_RUN_MARK not in title


def _sources(config: EvidenceConfig) -> tuple[_Source, ...]:
    return (_Source(config.producer_workflow), *(_Source(flow, f"{job} / ") for flow, job in config.shard_callers))


def _fence(config: EvidenceConfig, sha: str, source: _Source, *, subtractive: bool = False) -> PartitionFence:
    """The producer's contract; a caller's adds its own workflow file, which decides what it calls.

    ``subtractive`` (proofs only, hstack#3595) lets a head on a superset partition prove; the red guard
    never passes it (``deploy_evidence_partition``)."""
    extra = (f".github/workflows/{source.workflow}",) if source.job_prefix else ()
    return PartitionFence(config, sha, extra, subtractive=subtractive)


def _tests_its_head(run: dict[str, object], source: _Source, config: EvidenceConfig | None = None) -> bool:
    """A caller run, or a dispatch of a producer that is also the quality workflow (it checks out a SHA input), counts
    only when its name says it tested its own ``head_sha`` (Datasight-Platform/LuminaSpot#390)."""
    head = str(field_text(run, "head_sha", f"a {source.workflow} run"))
    title = str(field_text(run, "display_title", f"a {source.workflow} run", optional=True) or "")
    if source.job_prefix:
        return title.endswith(f" on {head}")
    return (config is None or source.workflow != config.quality_workflow or run.get("event") != "workflow_dispatch"
            or title == config.quality_run_title.format(sha=head))


def _shard_jobs(config: EvidenceConfig, run: dict[str, object], job_prefix: str = "") -> list[ShardJob]:
    run_id = field_int(run, "id", "a producer run")
    created = _parse_time(field_text(run, "created_at", "a producer run"))
    assert created is not None
    rows: list[tuple[str, str | None, datetime | None, str, str | None]] = []
    for job in cached_jobs(config.state_path / CACHE_DIR_NAME, config.repo, run, config.proof_ttl_hours,
                           lambda: run_jobs(config.repo, run_id, login=config.github_login)):
        name = str(field_text(job, "name", f"a job of run {run_id}"))
        if not name.startswith(job_prefix):
            continue
        name = name[len(job_prefix):]
        if any(name.startswith(prefix) for prefix in config.shard_lanes):
            rows.append((name, field_text(job, "conclusion", name, optional=True),
                         _parse_time(field_text(job, "completed_at", name, optional=True)),
                         str(field_text(job, "html_url", name, optional=True) or ""), recorded_assignment(job)))
    # A caller has no targeted mode and may run on any event (a push-triggered Main CI): finishing is enough.
    whole = field_text(run, "status", "a caller run") == "completed" if job_prefix else _whole_matrix(run)
    complete = bool(rows) and whole and all(row[1] in RAN_CONCLUSIONS for row in rows)
    head = str(field_text(run, "head_sha", "a producer run"))
    return [ShardJob(name, run_id, complete, created, end, done, url, sha, head_sha=head)
            for name, end, done, url, sha in rows]


def _truncated(workflow: str) -> str:
    return (f"{workflow}: its newest {MAX_CALLER_RUNS} runs hold no complete shard run and older runs exist; "
            "the newest result of every shard cannot be established from a truncated history")


def _runs(config: EvidenceConfig, source: _Source, query: str) -> Iterator[dict[str, object]]:
    """The runs the TTL proofs look at: every producer run (read up front), and a caller's runs over the WHOLE
    window, paged lazily (hstack#6323 deferral: a cap at the newest :data:`MAX_CALLER_RUNS` hid older proofs);
    a listing cut short raises (UNKNOWN). The red guard walks its own lazy streams (:func:`_walk`)."""
    if source.job_prefix:
        return iter_workflow_runs(config.repo, source.workflow, query, login=config.github_login)
    return iter(workflow_runs(config.repo, source.workflow, query, login=config.github_login))


def _read_run(config: EvidenceConfig, run: dict[str, object], source: _Source, sha: str,
              cache: CompareCache, fence: PartitionFence, base: PartitionFence) -> tuple[list[ShardJob], bool]:
    """``run``'s shard jobs when ``sha`` contains its head under the same partition contract (or by assignment),
    else none; and whether the run is on an OLDER partition: ``sha`` contains its head and an input of ``base`` (the
    producer's fence, which every caller's extends) differs. A caller's own workflow file differing alone
    does not count, since older producer runs may still match the tip.

    A caller run's jobs are read FIRST: most carry none, and then neither the compare nor the tree is read for it.
    """
    head = str(field_text(run, "head_sha", f"a {source.workflow} run"))
    if not _tests_its_head(run, source, config) or not is_on_branch(config.branch, run):
        return [], False
    jobs = _shard_jobs(config, run, source.job_prefix) if source.job_prefix else []
    if source.job_prefix and not jobs:
        return [], False
    if not contains(config, head, sha, cache):
        return [], False
    if fence.compatible(head):
        return (jobs if source.job_prefix else _shard_jobs(config, run)), False
    if (digests := fence.assignment_for(head)) is None:
        return [], not base.compatible(head)
    found = by_assignment(jobs if source.job_prefix else _shard_jobs(config, run), digests, config.shard_lanes, head)
    return found, not base.compatible(head)


def live_caller_banks(config: EvidenceConfig, workflow: str, job: str, run: dict[str, object]) -> bool:
    """Whether a LIVE caller run will bank shard proofs: it tests its own head and already carries shard jobs.

    A quality-only run, a run testing another SHA, or one whose fan-out has not
    been planned yet carries none, and must not stand in for a producer dispatch.
    """
    source = _Source(workflow, f"{job} / ")
    return _tests_its_head(run, source) and bool(_shard_jobs(config, run, source.job_prefix))


def _proof_runs(config: EvidenceConfig, source: _Source, query: str) -> Iterator[tuple[dict[str, object], _Source]]:
    """``source``'s TTL-proof runs (:func:`_runs`), each tagged with its source so the walks can be merged."""
    for run in _runs(config, source, query):
        yield run, source


def read_producer_jobs(config: EvidenceConfig, sha: str, now: datetime, *, satisfied_at: datetime | None = None,
                       credit: AncestorCredit | None = None) -> tuple[ShardJob, ...]:
    """Shard-lane jobs of the producer (and caller) runs within the TTL whose head ``sha`` contains, newest first.

    With ``satisfied_at`` (the instant the caller will :func:`judge` at), the walk STOPS once the jobs read satisfy
    the rule there (hstack#4147); without it, or while a shard is owed, it reads on, but never a run created before
    the newest ancestor rejected for its diff (``deploy_evidence_ancestor.raise_floor``). ``credit`` goes to
    ``apply``: agent-pytest evidence on ``sha`` that may cover an ancestor's diff.
    """
    since = now - timedelta(hours=config.proof_ttl_hours)
    query = f"branch={config.branch}&created=>={since:%Y-%m-%dT%H:%M:%SZ}"
    cache: CompareCache = {}
    sources = _sources(config)
    fences = {source: _fence(config, sha, source, subtractive=True) for source in sources}
    jobs: list[ShardJob] = []
    red: set[str] = set()
    floor = since
    for run, source in heapq.merge(*(_proof_runs(config, source, query) for source in sources), key=_newest_first):
        created = _parse_time(field_text(run, "created_at", "a producer run"))
        if created is None or created < floor:
            continue
        found = _read_run(config, run, source, sha, cache, fences[source], fences[source])[0]
        found = apply(config, found, sha, cache, red, credit)
        floor = raise_floor(floor, found, sha, cache)
        jobs.extend(found)
        if found and satisfied_at is not None and (
                judge(tuple(jobs), satisfied_at, config.proof_ttl_hours).verdict is Verdict.SATISFIED):
            break
    return tuple(jobs)


def _walk(config: EvidenceConfig, source: _Source, query: str) -> Iterator[tuple[dict[str, object], _Source]]:
    """``source``'s runs, lazily, page by page, each tagged with ITS source; :func:`read_newest_per_shard` caps."""
    for run in iter_workflow_runs(config.repo, source.workflow, query, login=config.github_login):
        yield run, source


def _boundary(base: PartitionFence, run: dict[str, object], source: _Source) -> str:
    """The evidence that ``run`` is on an older partition: its id, head and the shared inputs that differ."""
    head = str(field_text(run, "head_sha", f"a {source.workflow} run"))
    theirs = base.cache.get(head)
    differs = ("a partition input is missing there" if theirs is None else
               "differs in " + ", ".join(sorted({path for path, _ in set(theirs) ^ set(base.target)})))
    return f"{source.workflow} run {field_int(run, 'id', 'a run')} (head {head[:12]}; {differs})"


def _newest_first(item: tuple[dict[str, object], _Source]) -> int:
    """Run ids grow with creation across every workflow of a repository, so ``-id`` merges the walks."""
    return -field_int(item[0], "id", f"a {item[1].workflow} run")


def _created(run: dict[str, object], source: _Source) -> datetime:
    created = _parse_time(field_text(run, "created_at", f"a {source.workflow} run"))
    assert created is not None
    return created


def _past_cap(seen: dict[_Source, int], source: _Source) -> bool:
    """Count ``source``'s run; whether it is past a caller's newest :data:`MAX_CALLER_RUNS` (no producer cap)."""
    seen[source] = seen.get(source, 0) + 1
    return bool(source.job_prefix) and seen[source] > MAX_CALLER_RUNS


def _accept_at_ttl(capped: _Source, boundary: str, since: datetime, held: int) -> None:
    print(f"deploy-evidence: red guard: {_truncated(capped.workflow)}. ACCEPTED, not refused: {boundary} is on an "
          f"older partition, and every run created since {since:%Y-%m-%dT%H:%M:%SZ} (the proof TTL) was read, "
          "so no red newer than a job any proof can use is hidden; the guard judges the newest job of the "
          f"{held} shard(s) read", file=sys.stderr)


def read_newest_per_shard(config: EvidenceConfig, sha: str, now: datetime) -> tuple[ShardJob, ...]:
    """Each shard's NEWEST job on a producer (or caller) run ``sha`` contains, at ANY age.

    The red guard must not forget an unresolved red because it aged past the
    TTL. The walk goes newest run first, across the producer and every caller
    (merged by run id), and stops once it has passed a COMPLETE run and holds a
    newest job for every shard that run carried, so it is bounded by the data
    (the shard set), never by a clock. A walk that would need more than a
    caller's newest :data:`MAX_CALLER_RUNS` runs RAISES (UNKNOWN): a truncated
    history is never read as an exhausted one, UNLESS the walk already passed
    a run on an OLDER partition (``sha`` contains its head, a shared partition
    input differs: :func:`_read_run`). Main's partition changes faster than a
    complete run lands (8 changes over 2026-10-23/26), so refusing there left
    the refresher UNKNOWN on every tick until the next full run finished
    (hstack#3548). Past such a boundary the walk keeps going beyond the cap
    while runs are younger than the proof TTL, and accepts at the first older
    one, saying so on stderr (the cap, the boundary run and the inputs that
    differ there, the TTL edge). A revert of every partition input can make a
    run past the boundary compatible again, and its red then outranks an older
    green (hstack#3927); every proof comes from a run created inside the TTL
    (:func:`read_producer_jobs`), so a red newer than any proof is always read.
    """

    cache: CompareCache = {}
    sources = _sources(config)
    fences = {source: _fence(config, sha, source) for source in sources}
    walks = [_walk(config, source, f"branch={config.branch}") for source in sources]
    newest: dict[str, ShardJob] = {}
    base = fences[sources[0]]  # the producer's: the inputs every source's fence shares
    since = now - timedelta(hours=config.proof_ttl_hours)
    seen: dict[_Source, int] = {}
    boundary = ""
    capped: _Source | None = None  # the first caller whose cap the walk passed, past a boundary
    # Lazy on every stream: stopping early reads no further page.
    for run, source in heapq.merge(*walks, key=_newest_first):
        if _past_cap(seen, source) and capped is None:
            if not boundary:
                raise HistoryTruncatedError(_truncated(source.workflow))
            capped = source
        if capped is not None and _created(run, source) < since:
            _accept_at_ttl(capped, boundary, since, len(newest))
            break
        jobs, older = _read_run(config, run, source, sha, cache, fences[source], base)
        if older and not boundary:
            boundary = _boundary(base, run, source)
        for job in (job for job in jobs if job.counts):  # a job assigned otherwise is no evidence either way
            newest.setdefault(job.name, job)
        if jobs and jobs[0].complete and all(job.name in newest for job in jobs):  # a job assigned otherwise reads on
            break
    return tuple(newest.values())
