#!/usr/bin/env python3
"""Read the ONE Main CI full-run concurrency slot.

A push-light Main CI puts every NON-PUSH run on a ref into ONE ``-full``
concurrency group, and GitHub keeps at most one pending run per group — a new
entrant CANCELS what is there, executing runs included. Every dispatch decision
READS that slot first; this is the ``gh`` half (bounded by ``main_ci_gh``); git
coverage is ``main_ci_slot_git``, the run model ``main_ci_slot_run``, the wait
``main_ci_slot_wait``, the lock ``main_ci_lock``.

Load-bearing readings, never inferred from something cheaper:

  * the slot is read BY REF and BY STATUS, as every event EXCEPT ``push`` (the
    negation of the group expression). The HOLDER sorts below every newer
    entrant, so liveness is ASKED FOR, one status at a time in lifecycle order,
    each listing read to EXHAUSTION;
  * a run is observed as ``(run id, attempt)``: a rerun reuses the id, so its
    jobs are fetched for the listed attempt, and when two listings disagree the
    FRESHEST observation wins, for every reader (:func:`_reconciled`);
  * a run is EXECUTING iff it has materialised JOBS;
  * a pre-dispatch :class:`Slot` remembers every observation and which were
    executing, so a later check can tell "already finished" or "already
    running" from "started after my look, and my dispatch killed it".

Workflow and branch are :class:`SlotTarget` fields (``main-ci.yml`` on ``main``);
test jobs come from ``main_ci.test_job_prefixes`` (:func:`load_target`). A reading
given NO target uses :func:`default_target` — the donor callers' argument-free
shape; their other names are aliases at the end of this file. Ported by Prompt
13 of ``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.

Guard test: tests/test_main_ci_slot_read.py
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_policy  # noqa: E402
from main_ci_gh import ProbeError, gh  # noqa: E402
from main_ci_job_shape import (  # noqa: E402,F401 — the donor callers import the vocabulary from here
    CODE_CHECKOUT_STEP_NAME,
    CONTROL_JOB_NAMES,
    LANE_FAILED,
    NEVER_STARTED_CONCLUSIONS,
    SKIPPED_CONCLUSIONS,
    YIELD_JOB_NAME,
    failed_before_code,
    is_advisory,
    is_aggregate,
    is_test_job,
    require_finished_job,
)
from main_ci_slot_git import GitProbeError, covers, fetched_tip, git, is_ancestor, object_exists  # noqa: E402,F401
from main_ci_slot_run import (  # noqa: E402,F401 — the pure row and run model
    PUSH_EVENT,
    JobOutcome,
    Observation,
    Run,
    Slot,
    attempt_of,
    in_slot,
    known_at_reading,
    observation_of,
    run_id_of,
)

DEFAULT_WORKFLOW = "main-ci.yml"
DEFAULT_BRANCH = "main"
#: The event every dispatch this program makes carries.
DISPATCH_EVENT = "workflow_dispatch"
#: Every NON-TERMINAL ``gh run list --status`` value, in LIFECYCLE order with
#: ``in_progress`` LAST, so a run advancing mid-sweep meets a later query. The
#: newest-first page backstops a status GitHub adds later.
LIVE_STATUSES = ("requested", "waiting", "pending", "queued", "in_progress")
#: The first page size. A live listing is COMPLETE only when it comes back
#: shorter than asked for; a full page is asked again at twice the size
#: (measured 2026-09-11: ``gh run list --limit`` pages past 100 by itself).
RUN_LIST_LIMIT = 100
#: GitHub's ceiling on a FILTERED workflow-run listing: at most 1,000 results
#: however many are asked for (REST "List workflow runs for a workflow"). A
#: listing that reaches it may be truncated, never exhausted, so it is refused.
GITHUB_RESULT_CAP = 1000
#: The number of non-push completed runs a discharge scan requests.
COMPLETED_RUN_LIMIT = 100
RUN_FIELDS = "databaseId,status,conclusion,headSha,createdAt,event,attempt"


@dataclasses.dataclass(frozen=True)
class SlotTarget:
    """Which slot: the Main CI workflow file, its branch, and the consumer's test jobs."""

    workflow: str = DEFAULT_WORKFLOW
    branch: str = DEFAULT_BRANCH
    test_job_prefixes: tuple[str, ...] = ()


def load_target(config_path: Path, *, workflow: str = DEFAULT_WORKFLOW, branch: str = DEFAULT_BRANCH) -> SlotTarget:
    """The slot for ``workflow`` on ``branch``, read against ``config_path``'s test jobs."""
    policy = main_ci_policy.load_policy(config_path)
    return SlotTarget(workflow, branch, policy.test_job_prefixes)


_WARNED_NO_CONFIG: set[Path] = set()


def default_target() -> SlotTarget:
    """The slot of ``main_ci_policy.default_config_path()``, for a caller naming none. An explicit
    ``MAIN_CI_HSTACK_CONFIG`` that is missing is refused; a checkout with no ``.hstack.yaml`` gets
    the defaults (no test job, so every verdict is KEPT) and says so once, naming the path."""
    config = main_ci_policy.default_config_path()
    if config.is_file() or os.environ.get(main_ci_policy.CONFIG_ENV):
        return load_target(config)
    if config not in _WARNED_NO_CONFIG:
        _WARNED_NO_CONFIG.add(config)
        log(f"WARNING — no {config}: no test job is declared, so no run is read as having measured nothing.")
    return SlotTarget()


def _target(target: SlotTarget | None) -> SlotTarget:
    return default_target() if target is None else target


def _load_json(raw: str, what: str) -> object:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProbeError(f"{what} returned unparseable JSON: {exc}; got {raw[:300]!r}") from exc


def _fetch_runs(target: SlotTarget, extra: Sequence[str], limit: int) -> list[dict[str, object]]:
    """One ``gh run list`` page for the workflow on the branch, every row validated,
    BEFORE any push row is filtered out."""
    raw = gh(
        ["run", "list", "--workflow", target.workflow, "--branch", target.branch,
         "--limit", str(limit), *extra, "--json", RUN_FIELDS]
    )
    listed = _load_json(raw, "gh run list")
    if not isinstance(listed, list):
        raise ProbeError(f"gh run list did not return a JSON list: {listed!r}")
    rows: list[dict[str, object]] = []
    for row in listed:
        if not isinstance(row, dict):
            raise ProbeError(f"gh run list returned a non-object row: {row!r}")
        run_id_of(row)
        rows.append(row)
    return rows


def _list_runs(target: SlotTarget, extra: Sequence[str], limit: int = RUN_LIST_LIMIT) -> list[dict[str, object]]:
    """One page of THIS slot's runs — the workflow, on the branch, not ``push``."""
    return [row for row in _fetch_runs(target, extra, limit) if in_slot(row)]


def _list_complete(target: SlotTarget, status: str, count: int | None = None) -> list[dict[str, object]]:
    """Every slot run in ``status``, or the requested non-push history depth.

    The limit caps the page BEFORE the push filter, so a full page of newer push
    runs would otherwise hide an older holder behind it. A page is exhaustive
    only when it is short of BOTH the request and GitHub's result ceiling: a
    request above the ceiling comes back short because it was TRUNCATED.
    """
    limit = min(count if count is not None else RUN_LIST_LIMIT, GITHUB_RESULT_CAP)
    while True:
        rows = _fetch_runs(target, ["--status", status], limit)
        kept = [row for row in rows if in_slot(row)]
        if count is not None and len(kept) >= count:
            return kept[:count]
        if len(rows) < limit and len(rows) < GITHUB_RESULT_CAP:
            return kept
        if limit >= GITHUB_RESULT_CAP:
            raise ProbeError(
                f"gh run list --workflow {target.workflow} --branch {target.branch} --status {status}: "
                f"asked for {limit}, got {len(rows)}; at GitHub's {GITHUB_RESULT_CAP}-result ceiling the "
                f"listing cannot be proven complete, so no holder of the slot can be ruled out."
            )
        limit = min(limit * 2, GITHUB_RESULT_CAP)


def recent_rows(target: SlotTarget | None = None) -> list[dict[str, object]]:
    """The newest slot runs, ANY status, newest first. Never read liveness from here."""
    return sorted(_list_runs(_target(target), []), key=run_id_of, reverse=True)


def completed_rows(target: SlotTarget | None = None, limit: int = COMPLETED_RUN_LIMIT) -> list[dict[str, object]]:
    """The newest COMPLETED slot runs, newest first — asked for BY STATUS."""
    rows = _list_complete(_target(target), "completed", count=limit)
    return sorted(rows, key=run_id_of, reverse=True)


def _reconciled(target: SlotTarget) -> tuple[dict[int, dict[str, object]], list[dict[str, object]]]:
    """Every live run's FRESHEST row, and the newest-first page read after them.

    Each live status is read to exhaustion, then the page LAST, and every row is
    folded in by :func:`_observe`. A run that appeared, started, finished or was
    rerun between the reads is therefore judged on its freshest listing — by
    every reader, since :func:`live_rows` and :func:`survey` both come here.
    """
    rows: dict[int, dict[str, object]] = {}
    for status in LIVE_STATUSES:
        for row in _list_complete(target, status):
            _observe(rows, row)
    page = recent_rows(target)
    for row in page:
        _observe(rows, row)
    return rows, page


def _observe(rows: dict[int, dict[str, object]], row: dict[str, object]) -> None:
    """Fold one listed row in: a later listing wins unless it describes an OLDER
    attempt; an unfinished row joins or refreshes the live set, a finished one
    leaves it."""
    current = rows.get(run_id_of(row))
    if current is not None and attempt_of(row) < attempt_of(current):
        return
    if str(row.get("status") or "") == "completed":
        rows.pop(run_id_of(row), None)
    else:
        rows[run_id_of(row)] = row


def live_rows(target: SlotTarget | None = None) -> list[dict[str, object]]:
    """Every UNFINISHED slot run's freshest row (:func:`_reconciled`), newest first."""
    rows, _page = _reconciled(_target(target))
    return [rows[run_id] for run_id in sorted(rows, reverse=True)]


def job_outcomes(run_id: int, attempt: int | None = None, *, run_completed: bool = False) -> tuple[JobOutcome, ...]:
    """Every job the run's ``attempt`` has materialised — ONE fetch, so names,
    conclusions and steps describe the same moment. A nameless job fails loud,
    and so does a FINISHED job (its own status ``completed``, a conclusion, or a
    completed run) that cannot be read; only an unfinished job's missing
    conclusion reads as ``""``. ``attempt=None`` reads the LATEST attempt (the
    donor's unpinned form) — a verdict reading pins it (:func:`to_run`)."""
    pin = [] if attempt is None else ["--attempt", str(attempt)]
    raw_jobs = gh(["run", "view", str(run_id), *pin, "--json", "jobs"])
    data = _load_json(raw_jobs, f"gh run view {run_id} {' '.join(pin)}".rstrip())
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise ProbeError(f"gh run view {run_id} returned no jobs list: {data!r}")
    outcomes: list[JobOutcome] = []
    for job in data["jobs"]:
        if not isinstance(job, dict) or not isinstance(job.get("name"), str) or not job["name"]:
            raise ProbeError(f"gh run view {run_id} returned a job with no name: {job!r}")
        raw = job.get("conclusion")
        conclusion = raw if isinstance(raw, str) else ""
        if conclusion or run_completed or job.get("status") == "completed":
            require_finished_job(run_id, job, conclusion)
        outcomes.append(JobOutcome(job["name"], conclusion, failed_before_code(job)))
    return tuple(outcomes)


def job_count(run_id: int, attempt: int | None = None) -> int:
    """How many jobs that attempt of the run (default: its latest) has materialised."""
    return len(job_outcomes(run_id, attempt))


def job_names(run_id: int, attempt: int | None = None) -> tuple[str, ...]:
    """The materialised job names of that attempt of the run (default: its latest)."""
    return tuple(outcome.name for outcome in job_outcomes(run_id, attempt))


def to_run(row: dict[str, object], target: SlotTarget | None = None) -> Run:
    """A listed row plus its attempt's jobs, as :class:`Run`. Every job of a
    COMPLETED run is finished, so each must carry a conclusion (:func:`job_outcomes`)."""
    status = str(row.get("status") or "")
    attempt = attempt_of(row)
    outcomes = job_outcomes(run_id_of(row), attempt, run_completed=status == "completed")
    return Run(
        run_id_of(row),
        str(row.get("headSha") or ""),
        status,
        str(row.get("conclusion") or ""),
        len(outcomes),
        outcomes,
        _target(target).test_job_prefixes,
        str(row.get("event") or ""),
        attempt,
    )


def live_runs(target: SlotTarget | None = None) -> list[Run]:
    """Every UNFINISHED slot run, with its jobs."""
    target = _target(target)
    return [to_run(row, target) for row in live_rows(target)]


def survey(target: SlotTarget | None = None) -> Slot:
    """Read the slot BEFORE a dispatch: every listing first (:func:`_reconciled`),
    jobs after them all; ``seen`` and the baseline also take the page."""
    target = _target(target)
    rows, page = _reconciled(target)
    live = tuple(to_run(rows[run_id], target) for run_id in sorted(rows, reverse=True))
    seen = frozenset(observation_of(row) for row in [*page, *rows.values()])
    return Slot(max((run_id for run_id, _attempt in seen), default=0), live, seen)


def evicted_unseen_runs(
    slot: Slot, our_run_id: int, rows: Sequence[dict[str, object]], target: SlotTarget | None = None
) -> list[Run]:
    """Job-bearing attempts our dispatch appears to have KILLED: now cancelled
    with jobs, and NOT shown by the pre-dispatch reading as finished (not ours to
    kill) or executing (dispatched over knowingly). A cancel cannot be undone, so
    the remedy is visibility: the caller names both runs and exits non-zero."""
    known = known_at_reading(slot)
    victims: list[Run] = []
    for row in rows:
        run_id = run_id_of(row)
        state = (str(row.get("status") or ""), str(row.get("conclusion") or ""))
        if run_id == our_run_id or observation_of(row) in known or not in_slot(row):
            continue
        if state != ("completed", "cancelled"):
            continue
        run = to_run(row, _target(target))
        if run.executing:
            victims.append(run)
    return victims


def newest_above(target: SlotTarget, since_id: int) -> Run | None:
    """The newest DISPATCHED slot run above ``since_id`` — the one our dispatch
    made; a scheduled run that started in the window is not it."""
    newer = [
        row for row in recent_rows(target)
        if run_id_of(row) > since_id and str(row.get("event") or "") == DISPATCH_EVENT
    ]
    return to_run(newer[0], target) if newer else None


def slot_held_by_other(target: SlotTarget, exclude_id: int) -> bool:
    """Is some OTHER live slot run job-bearing — on its freshest attempt — i.e. holding the slot?"""
    return any(
        run_id_of(row) != exclude_id and job_count(run_id_of(row), attempt_of(row)) > 0 for row in live_rows(target)
    )


def resolve_tip(target: SlotTarget) -> str:
    """The current tip of the slot's branch on GitHub — the SHA a full run must cover."""
    what = f"gh api commits/heads/{target.branch}"
    data = _load_json(gh(["api", f"repos/{{owner}}/{{repo}}/commits/heads/{target.branch}"]), what)
    sha = data.get("sha") if isinstance(data, dict) else None
    if not isinstance(sha, str) or not sha:
        raise ProbeError(f"{what} returned no sha: {data!r}")
    return sha


# -- the donor callers' names ----------------------------------------------------
# The porting program's donor callers (batch decider, ledger, report, merge reconciler,
# converger) import these from THIS module: aliases and argument-free forms, never a second implementation.

WORKFLOW, RUN_BRANCH, TERMINAL_FAILURE_CONCLUSIONS = DEFAULT_WORKFLOW, DEFAULT_BRANCH, LANE_FAILED
#: The only run conclusions that are a VERDICT on the code.
VERDICT_CONCLUSIONS: tuple[str, ...] = ("success", "failure")
_failed_before_code = failed_before_code


def is_pytest_lane(name: str) -> bool:
    """Is ``name`` one of :func:`default_target`'s declared test jobs (``main_ci.test_job_prefixes``)?"""
    return is_test_job(name, default_target().test_job_prefixes)


def log(message: str) -> None:
    """One operator-facing line on stderr, prefixed ``main-ci-batch:``."""
    print(f"main-ci-batch: {message}", file=sys.stderr)


def resolve_main_tip() -> str:
    """:func:`resolve_tip` of :func:`default_target`."""
    return resolve_tip(default_target())


def fetched_main_tip(repo_root: Path) -> str:
    """``fetched_tip`` of the default target's branch, as :class:`ProbeError` — the
    exception the donor callers catch for a failed fetch."""
    try:
        return fetched_tip(repo_root, default_target().branch)
    except GitProbeError as exc:
        raise ProbeError(str(exc)) from exc


def wait_for_new_run(since_id: int, timeout: float, poll: float) -> tuple[Run | None, bool]:
    """``main_ci_slot_wait.wait_for_new_run`` on :func:`default_target`."""
    import main_ci_slot_wait  # noqa: PLC0415 — it imports this module, so not at load time

    return main_ci_slot_wait.wait_for_new_run(default_target(), since_id, float(timeout), float(poll))


def slot_state(since_id: int) -> tuple[Run | None, bool]:
    """``main_ci_slot_wait.slot_state`` on :func:`default_target`."""
    import main_ci_slot_wait  # noqa: PLC0415 — as above

    return main_ci_slot_wait.slot_state(default_target(), since_id)
