"""Section ``ci``: a runner that takes this repository's jobs is about to be refused by GitHub.

GitHub publishes, per runner version, the instant from which a runner of that version gets no job
(``GET /repos/{repo}/actions/runners/deprecations/{version}``, ``runtime_deprecates_at``; ``null``: none scheduled).
Runners that update themselves move on. A box born from an old image, or one installed with updates off, does not:
on 2026-12-23 every review runner of the fleet was on 2.337.0, two days before its date, and no row said so.

A job record names its runner and not the version, which only the job's log prints (``Current runner version:``). So:

1. ``actions/runs?created=>=<24 h ago>&status=completed&per_page=100``: the newest finished runs, from up to
   :data:`TTL_SECONDS` before that, because the bound is rounded down to serve one cache period;
2. the jobs of at most :data:`RUNS_PER_WORKFLOW` runs of each workflow, :data:`MAX_RUNS` in all;
3. per runner, the log of its newest job that ended in the last 24 h. A throwaway runner's name carries an id or a
   time: those are read as one runner each per name shape, from its :data:`LOGS_PER_SHAPE` newest jobs, because
   the slots of one box can differ;
4. the published date of each version seen.

It is a sample, and the value says of how many runs. GitHub-hosted runners are GitHub's to update and are left out.
The listing is this row's own: the other rows of the section read the gating jobs of merged PRs, and neither a review
box nor a scheduled workflow's runner is among those. Answers are cached :data:`TTL_SECONDS`, job logs for longer, so
the whole sample is read at most once per period.

FAIL: a version seen is refused already or within :data:`WARN_DAYS` days. PASS: none is; the value names each version
and its date. UNMEASURED: no job ran on a self-hosted runner. UNKNOWN: a call failed, or a log names no version.

A board that lists consumers adds ``ci_runner_version/<name>`` for each consumer whose jobs may run on machines this
repository's own jobs never meet: its ``.hstack.yaml`` declares ``linux_runners``, or does not send its jobs to the
shared pool (``runner_targets.profile: universal-pool``). The other consumers use the pool's machines, which the row of
this repository samples. On 2026-12-30 one project's own machine image still held 2.338.0, five days before its date,
and the board said PASS. Such a project may run few jobs, so its row reads :data:`CONSUMER_DAYS` days, and is NA when
none of its jobs met a self-hosted runner in them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial

from check_platform.config import Consumer
from check_platform.consumers import settings_text
from check_platform.context import Context, GhRunner, as_list, guarded, parse_instant
from check_platform.owner_reader import owner_json, owner_lines, owner_runner
from check_platform.rows import MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_runner_version"
WARN_DAYS = 7
CONSUMER_DAYS = 7
SHARED_POOL = "universal-pool"
TTL_SECONDS = 6 * 3600
RUNS_PER_WORKFLOW = 2
MAX_RUNS = 30
LOGS_PER_SHAPE = 3
RUNS_JQ = "[.workflow_runs[]|{id,name}]"
JOBS_JQ = '[.jobs[]|{id,runner:(.runner_name // ""),conclusion,completed_at}]'
DATE_JQ = "{refused:.runtime_deprecates_at}"
NEEDLE = "Current runner version:"
_VERSION = re.compile(r"Current runner version: '(\d+(?:\.\d+)+)'")
#: What makes a throwaway runner's name unique: a stamp, an epoch or a hex id (``-20261223t101210-460dfb35``), and the
#: epoch in hex that a box adds for each further job it takes (``-n6b352487``, ``hcloud_ci_scaler_labels.py``).
_UNIQUE = re.compile(r"\d{8}t\d{6}|\d{9,}|(?<=-)n[0-9a-f]{8}(?![0-9a-z])|"
                     r"(?<![0-9a-z])(?=[a-f]*\d)[0-9a-f]{6,}(?![0-9a-z])", re.IGNORECASE)
#: Conclusions of a job that a runner ran to its end, so that its log has a head.
RAN = frozenset({"success", "failure"})
HOSTED = "GitHub Actions "
ACTION = ("replace the runner of the named machine with the release scripts/actions_runner_release.py pins (move that "
          "pin first if it is the refused one): a guest or review box by rerunning install-ci-pool-guest.sh, a pool "
          "image by hstack_pool_mirror_image.py build, a provisioned box by provision-linux-ci-runner.sh, a project's "
          "own image by a new snapshot of a machine whose runner was replaced, given the label its scaler looks for")


@dataclass(frozen=True)
class Asked:
    """Whose jobs one row reads, how far back, and the login that reads them (``None``: the board's own)."""

    repo: str
    row: str = ROW
    days: int = 1
    runner: GhRunner | None = None

    @property
    def target(self) -> str:
        return (f"no runner that took a job in the last {24 * self.days} h is within {WARN_DAYS} days of being refused "
                "by GitHub")


def runs_path(ctx: Context, asked: Asked) -> str:
    # The path is the cache key: it moves with the cache's own period, so one listing serves every run of that period.
    bound = int((ctx.now - timedelta(days=asked.days)).timestamp())
    since = datetime.fromtimestamp(bound - bound % TTL_SECONDS, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"repos/{asked.repo}/actions/runs?created=>={since}&status=completed&per_page=100"


def picked_runs(runs: Iterable[dict[str, object]]) -> list[int]:
    """The newest runs of each workflow, so a rare workflow's own runner is not crowded out by the PR runs."""
    taken: dict[str, int] = {}
    ids: list[int] = []
    for run in runs:
        name, run_id = str(run.get("name")), run.get("id")
        if isinstance(run_id, int) and taken.get(name, 0) < RUNS_PER_WORKFLOW and len(ids) < MAX_RUNS:
            taken[name] = taken.get(name, 0) + 1
            ids.append(run_id)
    return ids


def shape(runner: str) -> str:
    """The runner's name with each unique part replaced by ``*``: one permanent box keeps its own name."""
    return _UNIQUE.sub("*", runner)


def newest_jobs(jobs: Iterable[dict[str, object]], since: datetime) -> dict[str, list[int]]:
    """Per runner shape, the ids of the jobs ended from ``since`` on whose logs are read, newest first."""
    ran = [job for job in jobs if job.get("conclusion") in RAN and job.get("runner")
           and not str(job["runner"]).startswith(HOSTED) and parse_instant(str(job.get("completed_at"))) >= since]
    found: dict[str, list[int]] = {}
    for job in sorted(ran, key=lambda each: str(each.get("completed_at")), reverse=True):
        name = shape(str(job["runner"]))
        ids = found.setdefault(name, [])
        if len(ids) < (LOGS_PER_SHAPE if "*" in name else 1):
            ids.append(int(str(job["id"])))
    return found


def _version(ctx: Context, asked: Asked, runner: str, job_id: int) -> str:
    path = f"repos/{asked.repo}/actions/jobs/{job_id}/logs"
    for line in owner_lines(ctx, path, NEEDLE, runner=asked.runner):
        if (match := _VERSION.search(line)) is not None:
            return match.group(1)
    raise MeasureError(f"gh api {path}", f"the log of a job of {runner} has no `{NEEDLE}` line")


def _refused_at(ctx: Context, version: str) -> datetime | None:
    """GitHub's date for ``version``. It is the same for every repository, so this one's answer serves every row."""
    path = f"repos/{ctx.repo}/actions/runners/deprecations/{version}"
    answer = ctx.gh.json(path, jq=DATE_JQ, ttl=TTL_SECONDS)
    if not isinstance(answer, dict) or "refused" not in answer:
        raise MeasureError(f"gh api {path}", f"expected runtime_deprecates_at, got {answer!r}"[:300])
    return None if answer["refused"] is None else parse_instant(str(answer["refused"]))


def _said(ctx: Context, version: str, date: datetime | None, runners: Iterable[str]) -> str:
    when = "no date" if date is None else f"refused from {ctx.when(date)}"
    return f"{version} ({when}): {', '.join(sorted(runners))}"


def _seen(ctx: Context, asked: Asked, listing: str) -> tuple[dict[str, set[str]], str]:
    """The runner shapes that ran each version, and how large the sample was."""
    runs = as_list(owner_json(ctx, listing, jq=RUNS_JQ, ttl=TTL_SECONDS, runner=asked.runner), f"gh api {listing}")
    ids = picked_runs(runs)
    jobs = [job for run_id in ids for job in as_list(
        owner_json(ctx, f"repos/{asked.repo}/actions/runs/{run_id}/jobs?per_page=100", jq=JOBS_JQ, ttl=TTL_SECONDS,
                   runner=asked.runner), f"the jobs of run {run_id}")]
    seen: dict[str, set[str]] = {}
    for runner, job_ids in newest_jobs(jobs, ctx.now - timedelta(days=asked.days)).items():
        for job_id in job_ids:
            seen.setdefault(_version(ctx, asked, runner, job_id), set()).add(runner)
    return seen, f"{len(ids)} of the {len(runs)} newest finished run(s) read"


def _row(ctx: Context, asked: Asked) -> Row:
    listing = runs_path(ctx, asked)
    seen, sample = _seen(ctx, asked, listing)
    if not seen:
        none = f"no job on a self-hosted runner in the last {24 * asked.days} h; {sample}"
        if asked.repo != ctx.repo:
            return Row(asked.row, SECTION, Status.NA, none, asked.target, (listing,))
        return Row(asked.row, SECTION, Status.UNMEASURED, none, asked.target, (listing,),
                   action="nothing to do: the row reads again once a job has run")
    dates = {version: _refused_at(ctx, version) for version in seen}
    late = {version for version, date in dates.items()
            if date is not None and date <= ctx.now + timedelta(days=WARN_DAYS)}
    ordered = sorted(seen, key=lambda version: (version not in late, version))
    value = "; ".join(_said(ctx, version, dates[version], seen[version]) for version in ordered)
    return Row(asked.row, SECTION, Status.FAIL if late else Status.PASS, f"{value}; {sample}", asked.target, (listing,),
               action=ACTION if late else "")


def own_machines(settings: str, where: str) -> bool:
    """Whether a consumer's ``.hstack.yaml`` lets its jobs run on machines that are not the shared pool's."""
    import yaml

    try:
        doc = yaml.safe_load(settings)
    except yaml.YAMLError as exc:
        raise MeasureError(f"read {where}", f"not readable YAML ({type(exc).__name__})") from None
    if not isinstance(doc, dict):
        raise MeasureError(f"read {where}", f"expected a mapping, got {type(doc).__name__}")
    targets = doc.get("runner_targets")
    pooled = isinstance(targets, dict) and targets.get("profile") == SHARED_POOL
    return bool(doc.get("linux_runners")) or not pooled


def _consumer(ctx: Context, consumer: Consumer, asked: Asked) -> list[Row]:
    if not own_machines(settings_text(ctx, consumer.repo), f"{consumer.repo}:.hstack.yaml"):
        return []
    return [_row(ctx, asked)]


def collect(ctx: Context) -> list[Row]:
    own = Asked(ctx.repo)
    rows = guarded(own.row, SECTION, own.target, lambda: _row(ctx, own))
    for consumer in ctx.board.consumers:
        if consumer.adopted:
            asked = Asked(consumer.repo, f"{ROW}/{consumer.repo.rsplit('/', 1)[-1]}", CONSUMER_DAYS,
                          owner_runner(ctx.repo.split("/", 1)[0], consumer.repo))
            rows += guarded(asked.row, SECTION, asked.target, partial(_consumer, ctx, consumer, asked))
    return rows
