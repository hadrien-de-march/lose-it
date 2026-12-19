"""Can a QUEUED job be scheduled right now? (the wedge argument's missing half)

Split from ``ci_janitor_zombie_run`` because it answers a different question
about a different subject: that module decides a RUN's verdict, this one reads
the RUNNER POOL. A cancelled sibling is not proof that a queued job depends on
it — the jobs response carries no dependency graph at all — so the wedge
argument needs saturation MEASURED rather than assumed.
"""

from __future__ import annotations

from typing import Any

#: The ONLY non-terminal status a wedge may be built from.
QUEUED_JOB_STATUS = "queued"


def _labels(entry: dict[str, Any]) -> frozenset[str] | None:
    """One job's or runner's label set, LOWERCASED — or ``None`` when the
    ``labels`` field itself, or one of its elements, cannot be read.

    LOWERCASED because GitHub matches self-hosted runner labels
    case-insensitively (agent-review HIGH): a job requesting ``macos``
    against a runner carrying ``macOS`` is a genuine match on GitHub, and
    comparing the raw casing reported this as SATURATED capacity that was
    actually available.

    A malformed element does not shrink the requirement to whatever WAS
    readable — it makes the WHOLE requirement unreadable. Silently dropping
    it (agent-review MEDIUM) turned a job wanting ``["self-hosted", 42]``
    into the strictly WEAKER requirement ``{"self-hosted"}``, so a runner
    satisfying only the readable half looked proven-schedulable when the
    job's real (unreadable) requirement never actually was. ``None`` is
    distinct from an empty ``frozenset`` (a genuinely label-less entry) so a
    caller can tell "no requirement" from "an unreadable one" apart.

    A MISSING ``labels`` key and an EXPLICIT ``"labels": null`` are NOT the
    same thing (agent-review MEDIUM, round 6): the first is an entry that
    genuinely states no labels; the second is a value a well-formed response
    never sends for an array field, and is far more likely corrupt/truncated
    data. Only the missing-key case reads as genuinely empty.
    """
    if "labels" not in entry:
        return frozenset()
    raw = entry["labels"]
    if not isinstance(raw, list):
        return None
    out: set[str] = set()
    for label in raw:
        if isinstance(label, str):
            out.add(label.lower())
        elif isinstance(label, dict) and isinstance(label.get("name"), str):
            out.add(label["name"].lower())
        else:
            return None
    return frozenset(out)


def runner_idle_state(runner: object) -> bool | None:
    """Is this ONE runner free to take a job right now?

    ``True`` = ONLINE and EXPLICITLY not busy; ``False`` = PROVEN offline or
    busy; ``None`` = unreadable (a non-object entry, a ``status`` that is not a
    string, or an online runner whose ``busy`` is not a boolean).

    The single reading of "idle" shared by every capacity question in the
    fleet: the wedge argument's per-job label match below and the heartbeat's
    zombie-cancel pool gate (``ci_heartbeat_queue_zombies.pool_capacity``).
    Two copies of it is how one of them regresses to plain truthiness, which
    reads a MISSING or ``null`` field as a measured value — ``not
    runner.get("busy")`` claims idle capacity that nothing measured.
    """
    if not isinstance(runner, dict):
        return None
    status = runner.get("status")
    if not isinstance(status, str):
        return None
    if status != "online":
        return False
    busy = runner.get("busy")
    if not isinstance(busy, bool):
        return None
    return not busy


def _has_idle_runner_for(
    job: dict[str, Any], runners: list[object]
) -> bool | None:
    """Could this queued job START right now, if nothing were blocking it?
    ``None`` when the job's OWN labels cannot be read at all.

    A runner can take the job when it is ONLINE, not BUSY, and carries every
    label the job asks for. GitHub-hosted labels (`ubuntu-latest`) match no
    self-hosted runner — a PROVEN non-match, ``False`` — which is different
    from an UNREADABLE label list, which proves nothing at all and must
    propagate as ``None`` rather than collapse into the same ``False``
    (agent-review MEDIUM: the caller could not tell "saturated" from
    "unmeasurable" apart).

    THE SAME HOLDS for an unreadable RUNNER (agent-review MEDIUM, round 2): a
    job wanting ``["self-hosted"]`` against the pool's only online, idle
    runner carrying ``["self-hosted", 42]`` returned ``False`` — an
    unreadable runner is not proof that runner does NOT match, only that it
    cannot be checked. ``None`` wins over a plain ``False`` here too, but
    loses to a PROVEN ``True`` from any OTHER runner in the same pool.

    ``busy`` MUST BE AN EXPLICIT BOOLEAN (agent-review HIGH, round 4):
    ``runner.get("status") != "online" or runner.get("busy")`` treats a
    MISSING or ``null`` ``busy`` field as ``False`` (idle) via ordinary
    Python falsiness — an unmeasured field is not a measured negative, the
    exact class of bug already fixed above for labels. A runner whose
    ``busy`` state cannot be read the same way: it neither proves nor
    disproves a match, so it counts as unreadable rather than idle.

    ``status`` gets the SAME treatment (agent-review MEDIUM, round 5): a
    MISSING or ``null`` ``status`` was read as "proven not online" (a
    string compared unequal to ``"online"``), so a runner GitHub simply
    hasn't reported a status for yet was silently counted as definitely
    unavailable rather than unmeasurable. A ``null`` or non-object RUNNER
    entry is unreadable the same way, instead of crashing on ``.get``.
    """
    wanted = _labels(job)
    if wanted is None:
        return None
    if not wanted:
        return False
    saw_unreadable_runner = False
    for runner in runners:
        idle = runner_idle_state(runner)
        if idle is None:
            saw_unreadable_runner = True
            continue
        # ``idle`` True implies a dict; the isinstance only narrows for _labels.
        if not idle or not isinstance(runner, dict):
            continue
        runner_labels = _labels(runner)
        if runner_labels is None:
            saw_unreadable_runner = True
            continue
        if wanted <= runner_labels:
            return True
    return None if saw_unreadable_runner else False


def _queued_jobs(jobs: list[object]) -> tuple[list[dict[str, Any]], bool]:
    """The QUEUED jobs, plus whether any entry was too malformed to classify.

    A ``null`` (or otherwise non-object) entry in the jobs array crashed
    ``job.get`` with an uncaught AttributeError (agent-review MEDIUM, the
    defect already fixed in ``ci_janitor_attempt.live_job_statuses``), and an
    entry whose ``status`` is missing or not a string silently read as "not
    queued". Neither proves the entry is NOT a queued job, so both are
    reported as unreadable and the caller keeps its verdict unprovable
    rather than reading it as measured saturation.
    """
    queued: list[dict[str, Any]] = []
    saw_unreadable = False
    for job in jobs:
        if not isinstance(job, dict):
            saw_unreadable = True
            continue
        status = job.get("status")
        if not isinstance(status, str):
            saw_unreadable = True
        elif status == QUEUED_JOB_STATUS:
            queued.append(job)
    return queued, saw_unreadable


def queued_job_capacity(
    jobs: list[object], runners: list[object]
) -> tuple[list[tuple[dict[str, Any], bool | None]], bool]:
    """Each QUEUED job paired with ``_has_idle_runner_for``'s verdict, plus
    whether any job entry was too malformed to classify.

    The ONE per-job label match in the fleet. The janitor's wedge argument
    asks whether ANY queued job could start (``_capacity_is_available``); the
    heartbeat's zombie cancel asks whether EVERY one could
    (``ci_heartbeat_queue_zombies.run_capacity``). Both read the same pairs, so
    "an idle runner carrying the job's labels" cannot mean two things.
    """
    queued, saw_unreadable_job = _queued_jobs(jobs)
    return [(job, _has_idle_runner_for(job, runners)) for job in queued], saw_unreadable_job


def _capacity_is_available(
    jobs: list[object], runners: list[object] | None
) -> bool | None:
    """Is at least one QUEUED job schedulable right now? None = unprovable.

    THE discriminator the wedge argument was missing (agent-review HIGH). A
    cancelled sibling is not proof that a queued job depends on it — the jobs
    response carries no dependency graph at all — so "cancelled sibling +
    queued job" also describes a run with one cancelled independent lane and
    another lane waiting on a SATURATED pool. Reaping that cancels a healthy
    run whose lane was about to start.

    Saturation is now MEASURED rather than assumed. If no runner can take the
    queued job, it is waiting for capacity and the wedge argument does not
    apply. If a matching runner is sitting IDLE and the job has still not
    started 75 minutes later, capacity is not what is holding it.

    A PROVEN match on any job wins outright. Absent one, an UNREADABLE job
    (agent-review MEDIUM) keeps the whole verdict unprovable rather than
    letting it read as measured saturation — only when every job's labels
    were actually readable, and none matched, is ``False`` (genuine
    saturation) returned. ``None`` also covers no runner listing at all, or
    no queued job to reason about. A job ENTRY that cannot be read (see
    ``_queued_jobs``) counts as one more unprovable job.
    """
    if runners is None:
        return None
    pairs, saw_unreadable_job = queued_job_capacity(jobs, runners)
    if not pairs:
        return None
    results = [verdict for _job, verdict in pairs]
    if saw_unreadable_job:
        results.append(None)
    if any(result is True for result in results):
        return True
    if any(result is None for result in results):
        return None
    return False
