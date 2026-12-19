"""Section ``ci``: the share of each pool member's jobs that still runs on a Mac (hstack#4715 P4b).

The universal-runner plan moves every member's CI jobs off the developer Macs onto the VPS pool (rows M1-M8). This
row shows how far each member has gone: one row per member, ``ci_pool_mac_share/<owner>/<name>``, the share of the
jobs of one sampled run whose runner labels include ``macOS``.

Members are the ``linux_runners.pool`` members, read from the board config's ``pool_app_coverage`` declaration
(rendered from ``.hstack.yaml`` by the config loader, the same one ``ci_pool_app_coverage`` reads), never a list
written here.

GitHub cost: at most :data:`CALLS_PER_MEMBER` calls per member per :data:`TTL_DAY_SECONDS`, both through the board's
counted and cached reader (a member of another owner as that owner's mapped account, ``owner_reader``), so the run
footer counts them and a second run inside the day costs none:

1. ``repos/<member>/actions/runs?status=completed&per_page=``:data:`RUNS_LISTED`: the member's newest finished runs;
2. ``repos/<member>/actions/runs/<id>/jobs?per_page=100``: the jobs of the sampled run, each with its ``labels`` and
   ``runner_name``. The sample is the newest ``pull_request`` run of the listing (PR CI carries the most jobs), else
   the newest run. A job with no runner (``null`` or empty) never ran (skipped) and is not counted. The answer must
   list every job of the run (``total_count``): a run of more than 100 jobs is refused, never graded from its first
   page, because a Mac job on the omitted page would read PASS.

Grades, per member:

* WARN: a sampled job ran on a ``macOS`` runner; the value carries the share and the sample size. Never FAIL while the
  migration rows M1-M8 are open: the action says so.
* PASS: no sampled job ran on a Mac.
* UNMEASURED: no finished run listed, or the sampled run ran no job on a runner.
* UNKNOWN: a call failed or answered an unexpected shape (a runner name that is no string, a partial job list); the
  value names the call and its error, and the same diagnostic, untruncated, is logged as a warning.
* NA: no pool is declared (one row, ``ci_pool_mac_share``).

Whether a member's own base ``.hstack.yaml`` declares it migrated (``runner_targets``, P2) is not read: it would be a
third call per member. The share itself is what the migration moves.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from check_platform import pool_app_coverage
from check_platform.context import Context, as_list, guarded
from check_platform.owner_reader import owner_json, owner_runner
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_pool_mac_share"
ROW_PREFIX = ROW + "/"
TARGET = "no sampled job of the member runs on a macOS runner (universal-runner plan rows M1-M8)"
#: One day: each member's two answers are reused for this long, so a member costs two calls a day at most.
TTL_DAY_SECONDS = 86400
CALLS_PER_MEMBER = 2
RUNS_LISTED = 20
#: GitHub matches runner labels case-insensitively, so the row does too.
MAC_LABEL = "macos"
RUNS_JQ = "[.workflow_runs[]|{id,event,name}]"
#: ``runner`` keeps GitHub's value as it is (``null`` for a job that never ran), so a malformed one is refused.
JOBS_JQ = '{total:.total_count,jobs:[.jobs[]|{runner:.runner_name,labels}]}'
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Sample:
    """One member's sampled run: its id and workflow name, the jobs that ran, those on a Mac, and the job total."""

    run_id: int
    workflow: str
    ran: int
    on_mac: int
    total: int


def runs_path(member: str) -> str:
    return f"repos/{member}/actions/runs?status=completed&per_page={RUNS_LISTED}"


def jobs_path(member: str, run_id: int) -> str:
    return f"repos/{member}/actions/runs/{run_id}/jobs?per_page=100"


def pick_run(runs: list[dict[str, object]]) -> dict[str, object] | None:
    """The newest ``pull_request`` run, else the newest run; ``None`` for an empty listing."""
    for run in runs:
        if run.get("event") == "pull_request":
            return run
    return runs[0] if runs else None


def on_mac(labels: object) -> bool:
    """Whether a job's runner labels include ``macOS``; a misshapen label list raises naming it."""
    if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
        raise ValueError(f"job labels must be a list of strings, got {labels!r}"[:300])
    return MAC_LABEL in {label.lower() for label in labels}


def _read(ctx: Context, member: str, path: str, jq: str) -> object:
    """One member read: as the member owner's mapped account when another owner holds it (a
    ``Datasight-Platform`` member 404s for the board's own login), else through the board's reader."""
    return owner_json(ctx, path, jq=jq, ttl=TTL_DAY_SECONDS,
                      runner=owner_runner(ctx.repo.split("/", 1)[0], member))


def _jobs(ctx: Context, member: str, run_id: int) -> tuple[list[dict[str, object]], int]:
    path = jobs_path(member, run_id)
    answer = _read(ctx, member, path, JOBS_JQ)
    if not isinstance(answer, dict) or isinstance(answer.get("total"), bool) or not isinstance(answer.get("total"),
                                                                                                int):
        raise MeasureError(f"gh api {path}", f"expected an object with total and jobs, got {answer!r}"[:300])
    jobs, total = as_list(answer.get("jobs"), f"gh api {path} jobs"), int(str(answer["total"]))
    if len(jobs) != total:
        raise MeasureError(f"gh api {path}", f"received {len(jobs)} jobs of the run's {total}; an incomplete job list "
                                             "is never graded (a Mac job may be on the page not read)")
    return jobs, total


def ran(job: dict[str, object]) -> bool:
    """Whether a job ran on a runner: a non-empty runner name; ``null`` or empty never ran, anything else raises."""
    runner = job.get("runner")
    if runner is not None and not isinstance(runner, str):
        raise ValueError(f"job runner must be a string or null, got {runner!r}"[:300])
    return bool(runner)


def sample(ctx: Context, member: str) -> Sample | None:
    """The member's sampled run, or ``None`` when it lists no finished run; a failed call raises naming it."""
    path = runs_path(member)
    runs = as_list(_read(ctx, member, path, RUNS_JQ), f"gh api {path}")
    run = pick_run(runs)
    if run is None:
        return None
    run_id = run.get("id")
    if isinstance(run_id, bool) or not isinstance(run_id, int):
        raise MeasureError(f"gh api {path}", f"run id {run_id!r} is not an integer")
    jobs, total = _jobs(ctx, member, run_id)
    try:
        served = [job for job in jobs if ran(job)]
        mac = sum(1 for job in served if on_mac(job.get("labels")))
    except ValueError as exc:
        raise MeasureError(f"gh api {jobs_path(member, run_id)}", str(exc)) from exc
    return Sample(run_id, str(run.get("name") or "unnamed workflow"), len(served), mac, total)


def _graded(member: str, found: Sample | None, evidence: tuple[str, ...]) -> Row:
    row_id = ROW_PREFIX + member
    if found is None or found.ran == 0:
        why = "no finished run listed" if found is None else f"run {found.run_id} ran no job on a runner"
        return Row(row_id, SECTION, Status.UNMEASURED, why, TARGET, evidence,
                   action="no sample today: the row reads again after its day-long cache expires")
    run = f"run {found.run_id} ({found.workflow}), {found.ran} job(s) ran of {found.total}"
    if found.on_mac == 0:
        return Row(row_id, SECTION, Status.PASS, f"0 of {found.ran} sampled job(s) on a Mac; {run}", TARGET, evidence)
    share = round(100 * found.on_mac / found.ran)
    return Row(row_id, SECTION, Status.WARN, f"{found.on_mac} of {found.ran} sampled job(s) on a Mac ({share}%); {run}",
               TARGET, evidence,
               action="move this member's jobs to the pool through its runner_targets block (universal-runner plan "
                      "rows M1-M8); this row WARNs and never FAILs until those rows land")


def _member_row(ctx: Context, member: str) -> Row:
    """The member's graded row; a failed or misshapen call is its UNKNOWN, naming the call and the error."""
    evidence = (runs_path(member),)
    try:
        return _graded(member, sample(ctx, member), evidence)
    except MeasureError as exc:
        # The row value is truncated; the log keeps the whole diagnostic for whoever reads the board's stderr.
        LOG.warning("ci_pool_mac_share: cannot measure %s: `%s` failed: %s", member, exc.command, exc.detail)
        return Row(ROW_PREFIX + member, SECTION, Status.UNKNOWN, f"`{exc.command}` failed: {exc.detail}"[:VALUE_CHARS],
                   TARGET, evidence, action=f"rerun `{exc.command}` as the board login and fix what it reports (a "
                                            "member outside the login's reach needs access); the row is not graded")


def _member_rows(ctx: Context, raw: object) -> list[Row]:
    return [_member_row(ctx, member) for member in pool_app_coverage.parse(raw).members]


def collect(ctx: Context) -> list[Row]:
    raw = ctx.board.pool_app_coverage
    if raw is None:
        return [Row(ROW, SECTION, Status.NA, "no pool declared: linux_runners.pool is unset", "no target")]
    return guarded(ROW, SECTION, TARGET, lambda: _member_rows(ctx, raw))
