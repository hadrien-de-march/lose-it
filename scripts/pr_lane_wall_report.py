#!/usr/bin/env python3
"""p50/p90 of the PR lane's wall: how long a PR waits for its merge-gating checks.

For every ``pull_request`` run of the CI workflow(s), this reads the run's FIRST
attempt (what a push waited for) and keeps the REQUIRED rows: every job that ran
and is not advisory under the measured repo's base ``merge_gate`` (a
``never_waived_checks`` row is never advisory). ``lane wall`` = the last required
row's ``completed_at`` minus the run's ``created_at`` (queue included); per row,
``wall`` = ``completed_at - started_at`` and ``queue`` = ``started_at - created_at``.

Runs split INSIDE vs OUTSIDE fast-platform shedding by the run's OWN shape: INSIDE = ``focus-review-gate`` SUCCESS and
``select-lanes`` SKIPPED (skipped under the base fast_platform rule, per its
``if:`` in ci.yml); OUTSIDE = ``select-lanes`` ran. Anything else (a cancelled
or unfinished first attempt, a cancelled required row) is EXCLUDED and counted
by reason, never folded into either side.

An unreadable API answer or config is a loud failure (exit 2), never a 0.
"""

from __future__ import annotations

import argparse
import functools
import importlib.util
import json
import math
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from urllib.parse import quote

GATE_JOB = "focus-review-gate"
SELECTOR_JOB = "select-lanes"
INSIDE, OUTSIDE = "inside", "outside"
TARGET_SECONDS = 180.0
# A walk over hundreds of job pages meets an occasional 502; three bounded
# attempts keep one bad response from voiding the report, and the last still raises.
GH_READ_ATTEMPTS = 3
GH_RETRY_SECONDS = 2.0
TRANSIENT_GH_ERROR = re.compile(r"HTTP (?:500|502|503|504)\b")


class ReportError(RuntimeError):
    """An answer this report cannot read. Never converted into a number."""


@dataclass(frozen=True)
class Job:
    name: str
    status: str
    conclusion: str
    created_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None


@dataclass(frozen=True)
class RunWall:
    run_id: int
    created_at: datetime
    window: str
    lane_seconds: float
    #: ``name -> (wall_s, queue_s)`` for each required row.
    rows: dict[str, tuple[float, float]] = field(default_factory=dict)


@functools.cache
def _sibling(name: str) -> ModuleType:
    """A canonical module beside this file, loaded by path (no package import)."""
    path = Path(__file__).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ReportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_time(value: object, where: str) -> datetime | None:
    """An ISO-8601 API timestamp, ``None`` for null; anything else raises."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ReportError(f"{where}: timestamp {value!r} is not a string")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ReportError(f"{where}: {value!r} is not an ISO timestamp") from exc


def parse_job(raw: dict[str, object], where: str) -> Job:
    """One jobs-API row; a row without a name or status raises."""
    name, status = raw.get("name"), raw.get("status")
    if not isinstance(name, str) or not isinstance(status, str):
        raise ReportError(f"{where}: unreadable job row {raw!r}")
    return Job(
        name=name,
        status=status,
        conclusion=str(raw.get("conclusion") or ""),
        created_at=parse_time(raw.get("created_at"), where),
        started_at=parse_time(raw.get("started_at"), where),
        completed_at=parse_time(raw.get("completed_at"), where),
    )


def classify_window(jobs: Sequence[Job]) -> str | None:
    """INSIDE / OUTSIDE by the run's own shape, ``None`` when it proves neither."""
    by_name = {job.name: job for job in jobs}
    selector, gate = by_name.get(SELECTOR_JOB), by_name.get(GATE_JOB)
    if selector is None or selector.status != "completed":
        return None
    if selector.conclusion == "skipped":
        if gate is not None and gate.status == "completed" and gate.conclusion == "success":
            return INSIDE
        return None
    return OUTSIDE


def is_required(name: str, advisory: Sequence[str], never_waived: Sequence[str]) -> bool:
    """Not advisory, or advisory but listed never-waived (which always wins)."""
    predicate = _sibling("tests_green_predicate")
    if predicate.matches_any_lane(name, never_waived):
        return True
    return not predicate.matches_any_lane(name, advisory)


def run_wall(
    run_id: int, created: datetime, jobs: Sequence[Job], advisory: Sequence[str], never_waived: Sequence[str]
) -> tuple[RunWall | None, str]:
    """The run's lane wall, or ``(None, <exclusion reason>)``."""
    window = classify_window(jobs)
    if window is None:
        return None, "window unprovable (cancelled, running, or neither shape)"
    required = [job for job in jobs if job.conclusion != "skipped" and is_required(job.name, advisory, never_waived)]
    if not required:
        return None, "no required row ran"
    pending = [job.name for job in required if job.status != "completed" or job.completed_at is None]
    if pending:
        return None, "a required row is not completed"
    if any(job.conclusion == "cancelled" for job in required):
        return None, "a required row was cancelled (superseded head)"
    rows, missing = row_timings(required)
    if missing:
        return None, f"a required row has no {missing} timestamp (never substituted)"
    last = max(job.completed_at for job in required if job.completed_at is not None)
    return RunWall(run_id, created, window, (last - created).total_seconds(), rows), ""


def row_timings(required: Sequence[Job]) -> tuple[dict[str, tuple[float, float]], str]:
    """``{name: (wall, queue)}`` per row, or ``({}, <missing field>)`` when a timestamp is absent."""
    rows: dict[str, tuple[float, float]] = {}
    for job in required:
        for key, stamp in (("started_at", job.started_at), ("created_at", job.created_at)):
            if stamp is None:
                return {}, f"{key} ({job.name})"
        assert job.completed_at is not None and job.started_at is not None and job.created_at is not None
        rows[job.name] = ((job.completed_at - job.started_at).total_seconds(),
                          (job.started_at - job.created_at).total_seconds())
    return rows, ""


def attempt_exclusion(status: object, conclusion: object) -> str | None:
    """Why attempt 1 cannot be measured, judged on ITS OWN status (a later rerun never rewrites it)."""
    if status != "completed":
        return "first attempt not completed"
    if conclusion == "cancelled":
        return "first attempt cancelled (superseded head)"
    return None


def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile; an empty sample raises (never a silent 0)."""
    if not values:
        raise ReportError("percentile of an empty sample")
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[rank - 1]


def summarize(walls: Sequence[RunWall]) -> dict[str, object]:
    """Per window: n, p50/p90 of the lane wall and of each row's wall and queue."""
    summary: dict[str, object] = {}
    for window in (INSIDE, OUTSIDE):
        sample = [wall for wall in walls if wall.window == window]
        if not sample:
            summary[window] = {"n": 0}
            continue
        lane = [wall.lane_seconds for wall in sample]
        rows: dict[str, dict[str, float]] = {}
        for name in sorted({name for wall in sample for name in wall.rows}):
            walls_s = [wall.rows[name][0] for wall in sample if name in wall.rows]
            queues = [wall.rows[name][1] for wall in sample if name in wall.rows]
            rows[name] = {
                "n": len(walls_s),
                "wall_p50": percentile(walls_s, 50),
                "wall_p90": percentile(walls_s, 90),
                "queue_p50": percentile(queues, 50),
                "queue_p90": percentile(queues, 90),
            }
        summary[window] = {"n": len(sample), "lane_p50": percentile(lane, 50), "lane_p90": percentile(lane, 90),
                           "rows": rows}
    return summary


def _gh_with_retry(args: list[str], *, missing_ok: bool = False) -> subprocess.CompletedProcess[str] | None:
    """One read-only ``gh`` call, retried only on a transient 5xx; the last failure raises.

    ``missing_ok`` returns ``None`` on an HTTP 404 instead of raising.
    """
    for attempt in range(1, GH_READ_ATTEMPTS + 1):
        result = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
        if result.returncode == 0:
            return result
        if missing_ok and "HTTP 404" in result.stderr:
            return None
        if attempt == GH_READ_ATTEMPTS or TRANSIENT_GH_ERROR.search(result.stderr) is None:
            break
        print(f"pr_lane_wall_report: transient gh failure (attempt {attempt}/{GH_READ_ATTEMPTS}), retrying: "
              f"{result.stderr.strip()}", file=sys.stderr)
        time.sleep(GH_RETRY_SECONDS)
    raise ReportError(f"`gh {' '.join(args)}` exited {result.returncode}: {result.stderr.strip()}")


def gh_json_lines(args: list[str]) -> list[dict[str, object]]:
    """``gh api --paginate ... -q '... | @json'`` as JSON objects; failure raises."""
    result = _gh_with_retry(args)
    assert result is not None  # only missing_ok=True returns None
    rows: list[dict[str, object]] = []
    for line in result.stdout.splitlines():
        if line.strip():
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ReportError(f"`gh {' '.join(args)}` emitted a non-object row: {line!r}")
            rows.append(row)
    return rows


def fetch_runs(repo: str, workflow: str, since: datetime, limit: int) -> list[tuple[int, datetime]]:
    """``(run id, created_at)`` of the newest ``limit`` PR runs created since ``since``."""
    created = quote(f">={since.strftime('%Y-%m-%dT%H:%M:%SZ')}", safe="")
    path = f"repos/{repo}/actions/workflows/{workflow}/runs?event=pull_request&created={created}&per_page=100"
    runs: list[tuple[int, datetime]] = []
    for raw in gh_json_lines(["api", "--paginate", path, "-q", ".workflow_runs[] | @json"]):
        run_id, stamp = raw.get("id"), parse_time(raw.get("created_at"), f"{workflow} run row")
        if not isinstance(run_id, int) or stamp is None:
            raise ReportError(f"{workflow} run row is unreadable: {raw!r}")
        runs.append((run_id, stamp))
    return sorted(runs, key=lambda run: run[1], reverse=True)[:limit]


def fetch_attempt(repo: str, run_id: int) -> tuple[object, object]:
    """``(status, conclusion)`` of the run's FIRST attempt, read from the attempt itself."""
    rows = gh_json_lines(["api", f"repos/{repo}/actions/runs/{run_id}/attempts/1",
                          "-q", "{status, conclusion} | @json"])
    if len(rows) != 1:
        raise ReportError(f"run {run_id} attempt 1 metadata is unreadable: {rows!r}")
    return rows[0].get("status"), rows[0].get("conclusion")


def fetch_jobs(repo: str, run_id: int) -> list[Job]:
    """Every job of the run's FIRST attempt."""
    path = f"repos/{repo}/actions/runs/{run_id}/attempts/1/jobs?per_page=100"
    where = f"run {run_id} attempt 1"
    return [parse_job(raw, where) for raw in gh_json_lines(["api", "--paginate", path, "-q", ".jobs[] | @json"])]


def repo_from_origin(cwd: Path) -> str:
    """``owner/name`` parsed from ``git remote get-url origin``."""
    result = subprocess.run(["git", "-C", str(cwd), "remote", "get-url", "origin"],
                            capture_output=True, text=True, check=False)
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", result.stdout.strip())
    if result.returncode != 0 or match is None:
        raise ReportError(f"cannot derive --repo from origin ({result.stdout.strip() or result.stderr.strip()!r}); "
                          "pass --repo owner/name")
    return match.group(1)


def base_gate_lists(repo: str, base: str) -> tuple[list[str], list[str]]:
    """(advisory, never_waived) from the MEASURED repo's ``<base>:.hstack.yaml``, read through the API.

    Never from the local checkout: ``--repo`` may name another repository,
    whose own merge gate decides which of its rows are required.
    """
    where = f"{repo}@{base}:.hstack.yaml"
    # Prove the base EXISTS first: a 404 on the file then means "no config", never "no such branch".
    _gh_with_retry(["api", f"repos/{repo}/branches/{base}"])
    result = _gh_with_retry(["api", "-H", "Accept: application/vnd.github.raw",
                             f"repos/{repo}/contents/.hstack.yaml?ref={base}"], missing_ok=True)
    if result is None:
        print(f"pr_lane_wall_report: {where} does not exist; no row is advisory, none never-waived", file=sys.stderr)
        return [], []
    knobs = _sibling("merge_gate_knobs")
    try:
        _, never, advisory, _ = knobs.resolve(result.stdout, where)
    except knobs.KnobError as exc:
        raise ReportError(str(exc)) from exc
    split = lambda csv: [item for item in csv.split(",") if item]  # noqa: E731
    return split(advisory), split(never)


def gate_lists(args: argparse.Namespace) -> tuple[list[str], list[str]]:
    """(advisory, never_waived): the flags when both are given, else the base config overlaid by either flag."""
    csv = lambda raw: [item.strip() for item in raw.split(",") if item.strip()]  # noqa: E731
    if args.advisory is not None and args.never_waived is not None:
        return csv(args.advisory), csv(args.never_waived)
    advisory, never = base_gate_lists(args.repo, args.base)
    if args.advisory is not None:
        advisory = csv(args.advisory)
    if args.never_waived is not None:
        never = csv(args.never_waived)
    return advisory, never


def collect(args: argparse.Namespace, advisory: list[str], never: list[str]) -> tuple[list[RunWall], dict[str, int]]:
    """Every measurable run and the excluded count per reason."""
    since = datetime.now(UTC) - timedelta(days=float(args.days))
    walls: list[RunWall] = []
    excluded: dict[str, int] = {}
    for workflow in args.workflow:
        for run_id, created in fetch_runs(args.repo, workflow, since, args.limit):
            skip = attempt_exclusion(*fetch_attempt(args.repo, run_id))
            wall, reason = (None, skip) if skip else run_wall(
                run_id, created, fetch_jobs(args.repo, run_id), advisory, never)
            if wall is None:
                excluded[reason] = excluded.get(reason, 0) + 1
            else:
                walls.append(wall)
    return walls, excluded


def render_text(summary: dict[str, object], excluded: dict[str, int], target: float) -> str:
    """A plain-text table, one block per window."""
    lines: list[str] = []
    for window in (INSIDE, OUTSIDE):
        block = summary[window]
        assert isinstance(block, dict)
        if not block["n"]:
            lines.append(f"{window.upper()} fast-platform shedding: no measurable run")
            continue
        verdict = "MEETS" if block["lane_p90"] <= target else "MISSES"
        lines.append(f"{window.upper()} fast-platform shedding: n={block['n']} lane p50={block['lane_p50']:.0f}s "
                     f"p90={block['lane_p90']:.0f}s ({verdict} the {target:.0f}s p90 target)")
        for name, row in block["rows"].items():
            lines.append(f"  {name:<28} n={row['n']:<4} wall p50={row['wall_p50']:>5.0f}s p90={row['wall_p90']:>5.0f}s"
                         f"  queue p50={row['queue_p50']:>5.0f}s p90={row['queue_p90']:>5.0f}s")
    for reason, count in sorted(excluded.items()):
        lines.append(f"excluded {count}: {reason}")
    return "\n".join(lines)


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--repo", help="owner/name (default: parsed from origin)")
    parser.add_argument("--workflow", action="append", help="workflow file (repeatable; default ci.yml)")
    parser.add_argument("--days", type=float, default=14.0)
    parser.add_argument("--limit", type=int, default=200, help="newest N runs per workflow")
    parser.add_argument("--base", default="main", help="branch of --repo whose .hstack.yaml merge_gate is read")
    parser.add_argument("--advisory", help="comma-separated advisory patterns (overrides the base config)")
    parser.add_argument("--never-waived", help="comma-separated never-waived checks (overrides the base config)")
    parser.add_argument("--target-seconds", type=float, default=TARGET_SECONDS)
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = parser.parse_args(argv)
    args.workflow = args.workflow or ["ci.yml"]
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    cwd = Path.cwd()
    try:
        args.repo = args.repo or repo_from_origin(cwd)
        advisory, never = gate_lists(args)
        walls, excluded = collect(args, advisory, never)
    except ReportError as exc:
        print(f"pr_lane_wall_report: {exc}", file=sys.stderr)
        return 2
    if not walls:
        print(f"pr_lane_wall_report: no measurable run in {args.repo} {','.join(args.workflow)} over the last "
              f"{args.days:g} days (excluded: {excluded or 'none'}); refusing to report an empty sample",
              file=sys.stderr)
        return 2
    summary = summarize(walls)
    if args.json:
        print(json.dumps({"repo": args.repo, "days": args.days, "summary": summary, "excluded": excluded}, indent=2))
    else:
        print(render_text(summary, excluded, args.target_seconds))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
