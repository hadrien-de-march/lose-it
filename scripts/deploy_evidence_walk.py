"""What the shard walks (``deploy_evidence_shards``) skip, accept and report, so they end inside their budget (hstack#6569).

On 2026-12-23 the refresher ran out its 480 s on a fresh runner: 458 quality-only Main CI runs each cost a jobs
read although such a run never calls the suite, and after a re-partition no older run could define the shard set, so
the walk read every producer run of the 192 h window. Here are the answer that costs no read
(:func:`quality_only`), the older-partition boundary the red guard names and accepts at, and the log of what WAS
read, which a reader that still runs out reports (:func:`tracking`). The log also holds what a kept verdict rests on
(``deploy_evidence_kept_verdict``): the runs the proof walk went through and the shard jobs it judged.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_ancestor import ShardJob  # noqa: E402
from deploy_evidence_api import field_int, field_text  # noqa: E402
from deploy_evidence_config import EvidenceConfig  # noqa: E402
from deploy_evidence_partition import PartitionFence  # noqa: E402

#: The run-name mark of a targeted producer dispatch (see ``deploy_evidence_shards``).
TARGETED_RUN_MARK = " — shards "
COMPLETE_EVENTS = frozenset({"schedule", "workflow_dispatch"})
#: The run name hstack's own Main CI gives a ``quality_only`` dispatch; its other runs read ``(fan-out)``.
CANONICAL_QUALITY_TITLE = EvidenceConfig.quality_run_title


@dataclass
class ReadLog:
    """The producer and caller runs whose jobs were read so far."""

    runs: set[int] = field(default_factory=set)
    shards: set[str] = field(default_factory=set)
    oldest: datetime | None = None
    #: Every run :func:`note_listed` saw, by workflow, each as :func:`identity` gives it.
    listed: dict[str, list[dict[str, object]]] = field(default_factory=dict)
    #: The jobs the verdict was judged from, and whether nothing but shard jobs decided it (:func:`note_judged`).
    jobs: tuple[ShardJob, ...] = ()
    shards_alone: bool = False
    #: Agent-pytest runs of any age whose name says the target commit (:func:`note_named`).
    named: set[object] = field(default_factory=set)

    def add(self, run_id: int, created: datetime, names: set[str]) -> None:
        self.runs.add(run_id)
        self.shards |= names
        self.oldest = created if self.oldest is None else min(self.oldest, created)

    def summary(self) -> str:
        if self.oldest is None:
            return "no run's jobs were read"
        return (f"read before that: the jobs of {len(self.runs)} run(s), back to one created "
                f"{self.oldest:%Y-%m-%dT%H:%M:%SZ}, naming {len(self.shards)} shard(s)")


_LOG: ContextVar[ReadLog | None] = ContextVar("deploy_evidence_read_log", default=None)


@contextmanager
def tracking() -> Iterator[ReadLog]:
    """Collect what the readers read inside this block (:func:`note_read`)."""
    log = ReadLog()
    token = _LOG.set(log)
    try:
        yield log
    finally:
        _LOG.reset(token)


def note_read(run_id: int, created: datetime, names: set[str]) -> None:
    log = _LOG.get()
    if log is not None:
        log.add(run_id, created, names)


#: What the walk's answer can depend on in a run's listing row; its jobs change only with its attempt or its status.
_IDENTITY = ("id", "run_attempt", "status", "conclusion", "event", "head_sha", "head_branch", "display_title",
             "created_at")


def identity(run: dict[str, object]) -> dict[str, object]:
    return {key: run.get(key) for key in _IDENTITY}


def note_listed(workflow: str, run: dict[str, object]) -> None:
    """The proof walk goes through ``run`` of ``workflow``, whether it then reads its jobs or not."""
    if (log := _LOG.get()) is not None:
        log.listed.setdefault(workflow, []).append(identity(run))


def note_named(run: dict[str, object]) -> None:
    if (log := _LOG.get()) is not None:
        log.named.add(run.get("id"))


def note_judged(jobs: tuple[ShardJob, ...], *others: object) -> None:
    """The verdict was judged from ``jobs``; any truthy ``others`` is evidence of another kind that took part."""
    if (log := _LOG.get()) is not None:
        log.jobs, log.shards_alone = jobs, not any(others)


def whole_matrix(run: dict[str, object]) -> bool:
    """Whether the run's kind and state let it run the WHOLE matrix (not yet whether every job ran)."""
    event = str(field_text(run, "event", "a producer run"))
    title = str(field_text(run, "display_title", "a producer run"))
    finished = field_text(run, "status", "a producer run") == "completed"
    return finished and event in COMPLETE_EVENTS and TARGETED_RUN_MARK not in title


def parse_time(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text.replace("Z", "+00:00"))


def quality_only(config: EvidenceConfig, workflow: str, run: dict[str, object], head: str) -> bool:
    """Whether a caller run's NAME already says it carries no shard job: hstack's Main CI names a ``quality_only``
    dispatch so, and that input skips the job choosing the suite. A repository that sets its own
    ``quality_run_title`` may give a full run the same name, so its runs are still read."""
    return (workflow == config.quality_workflow and config.quality_run_title == CANONICAL_QUALITY_TITLE
            and run.get("event") == "workflow_dispatch"
            and run.get("display_title") == CANONICAL_QUALITY_TITLE.format(sha=head))


def tests_its_head(run: dict[str, object], workflow: str, job_prefix: str,
                   config: EvidenceConfig | None = None) -> bool:
    """A caller run (``job_prefix``), or a dispatch of a producer that is also the quality workflow (it checks out a SHA
    input), counts for its own ``head_sha`` only when its name says it tested it (Datasight-Platform/LuminaSpot#390)."""
    head = str(field_text(run, "head_sha", f"a {workflow} run"))
    title = str(field_text(run, "display_title", f"a {workflow} run", optional=True) or "")
    if job_prefix:
        return title.endswith(f" on {head}") and not (config and quality_only(config, workflow, run, head))
    return (config is None or workflow != config.quality_workflow or run.get("event") != "workflow_dispatch"
            or title == config.quality_run_title.format(sha=head))


def dispatched_for(run: dict[str, object], workflow: str, config: EvidenceConfig, sha: str) -> bool:
    """Whether ``run``, dispatched while the branch was at ANOTHER commit, says it tested ``sha``: a dispatch of a
    producer that is also the quality workflow checks out the SHA it is given and names exactly that one
    (``quality_run_title``). A release proof of X started after main moved to Y is such a run: its ``head_sha`` is Y."""
    return (workflow == config.producer_workflow == config.quality_workflow
            and run.get("event") == "workflow_dispatch"
            and field_text(run, "head_sha", f"a {workflow} run") != sha
            and run.get("display_title") == config.quality_run_title.format(sha=sha))


def live_dispatch_banks(run: dict[str, object], workflow: str, config: EvidenceConfig, sha: str) -> bool:
    """Whether the proof reader will credit a LIVE run that another head started for ``sha`` (:func:`dispatched_for`)
    once it is green: only on the identical partition. An unreadable partition raises, as it does for the reader."""
    return dispatched_for(run, workflow, config, sha) and PartitionFence(config, sha).identical(
        str(field_text(run, "head_sha", f"a {workflow} run")))


def outranks(job: ShardJob, newest: Mapping[str, ShardJob]) -> bool:
    """Whether the red guard keeps ``job`` over the one held for its shard: a run that entered the listing while it was
    paged comes late (``deploy_evidence_listing``), and its red must not lose to an older green. A job assigned
    otherwise (``counts`` false) is no evidence either way."""
    held = newest.get(job.name)
    return job.counts and (held is None or job.run_id >= held.run_id)


def older_partition(base: PartitionFence, run: dict[str, object], workflow: str) -> str:
    """The evidence that ``run`` is on an older partition: its id, head and the shared inputs that differ."""
    head = str(field_text(run, "head_sha", f"a {workflow} run"))
    theirs = base.cache.get(head)
    differs = ("a partition input is missing there" if theirs is None else
               "differs in " + ", ".join(sorted({path for path, _ in set(theirs) ^ set(base.target)})))
    return f"{workflow} run {field_int(run, 'id', 'a run')} (head {head[:12]}; {differs})"


def accept_at_ttl(truncated: str, boundary: str, since: datetime, held: int) -> None:
    """Say on stderr that the red guard ends at the proof TTL past ``boundary``, never silently."""
    print(f"deploy-evidence: red guard: {truncated}. ACCEPTED, not refused: {boundary} is on an "
          f"older partition, and every run created since {since:%Y-%m-%dT%H:%M:%SZ} (the proof TTL) was read, "
          "so no red newer than a job any proof can use is hidden; the guard judges the newest job of the "
          f"{held} shard(s) read", file=sys.stderr)
