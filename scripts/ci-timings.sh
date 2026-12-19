#!/usr/bin/env bash
# ci-timings.sh — per-job median wall-clock timings for a GitHub Actions
# workflow across recent runs. Used by the /accelerate-ci skill to
# establish a measured CI baseline before proposing any optimization.
#
# Usage:
#   ci-timings.sh [--workflow NAME] [--limit N] [--branch BRANCH] [--repo OWNER/REPO]
#
# Defaults: --workflow CI, --limit 10. The repo is auto-detected via gh
# when --repo is omitted. Exit codes: 0 ok, 2 usage error, 3 environment
# error (no gh / repo unresolved).
set -euo pipefail

WORKFLOW="CI"
LIMIT=10
BRANCH=""
REPO=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --workflow) WORKFLOW="${2:-}"; shift 2 ;;
    --limit) LIMIT="${2:-}"; shift 2 ;;
    --branch) BRANCH="${2:-}"; shift 2 ;;
    --repo) REPO="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "ci-timings: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

if ! [[ "$LIMIT" =~ ^[1-9][0-9]*$ ]]; then
  echo "ci-timings: --limit must be a positive integer, got '$LIMIT'" >&2
  exit 2
fi
if [[ -z "$WORKFLOW" ]]; then
  echo "ci-timings: --workflow must not be empty" >&2
  exit 2
fi

if ! command -v gh >/dev/null 2>&1; then
  echo "ci-timings: the 'gh' CLI is not on PATH" >&2
  exit 3
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "ci-timings: python3 is not on PATH" >&2
  exit 3
fi

if [[ -z "$REPO" ]]; then
  # Keep gh's stderr — an auth failure, a network error and a
  # not-a-git-checkout all otherwise collapse into one generic message.
  _repo_view_err="$(mktemp -t ci-timings-repoview.XXXXXX)"
  if ! REPO="$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>"$_repo_view_err")" \
    || [[ -z "$REPO" ]]; then
    echo "ci-timings: could not auto-detect the repo via 'gh repo view'." >&2
    if [[ -s "$_repo_view_err" ]]; then
      echo "ci-timings: gh reported:" >&2
      sed 's/^/  /' "$_repo_view_err" >&2
    fi
    echo "ci-timings: pass --repo OWNER/REPO explicitly." >&2
    rm -f "$_repo_view_err"
    exit 3
  fi
  rm -f "$_repo_view_err"
fi

run_list_args=(run list --repo "$REPO" --workflow "$WORKFLOW" --limit "$LIMIT"
  --json databaseId,status,conclusion,createdAt,updatedAt)
if [[ -n "$BRANCH" ]]; then
  run_list_args+=(--branch "$BRANCH")
fi

if ! runs_json="$(gh "${run_list_args[@]}")"; then
  echo "ci-timings: 'gh run list' failed for workflow '$WORKFLOW' in $REPO" >&2
  exit 3
fi

# Per-run job timings are fetched and aggregated in python: bash has no
# usable median. ``runs_json`` is handed over via a temp file named in
# argv so the heredoc can still supply the program itself on stdin
# (piping the data in would be overridden by the heredoc — SC2259). The
# embedded program shells back out to ``gh api`` for each run's jobs,
# then prints per-job median / min / max wall time.
runs_file="$(mktemp -t ci-timings-runs.XXXXXX)"
trap 'rm -f "$runs_file"' EXIT
printf '%s' "$runs_json" > "$runs_file"
python3 - "$REPO" "$WORKFLOW" "$runs_file" <<'PY'
import json
import statistics
import subprocess
import sys
from datetime import datetime

repo, workflow, runs_path = sys.argv[1], sys.argv[2], sys.argv[3]
with open(runs_path, encoding="utf-8") as _fh:
    runs = json.load(_fh)
completed = [r for r in runs if r.get("status") == "completed"]
# Only SUCCESSFUL runs are aggregated. A failed/cancelled run — e.g. a
# pytest ``-x`` early-abort — has short, unrepresentative job timings
# that skew the median and can mis-identify the slow job for the audit.
successful = [r for r in completed if r.get("conclusion") == "success"]
excluded = len(completed) - len(successful)
if not successful:
    print(f"ci-timings: no successful runs of '{workflow}' found in {repo}")
    if completed:
        print(
            f"  ({len(completed)} completed but non-success run(s) excluded — "
            f"failed/cancelled runs skew timing medians)"
        )
    sys.exit(0)


def parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def fmt(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 60}m{total % 60:02d}s"


job_durations: dict[str, list[float]] = {}
run_durations: list[float] = []
jobs_fetch_failures = 0
bad_timestamp_samples = 0

for run in successful:
    run_id = run["databaseId"]
    run_durations.append(
        (parse(run["updatedAt"]) - parse(run["createdAt"])).total_seconds()
    )
    proc = subprocess.run(
        [
            "gh", "api", "--paginate",
            f"repos/{repo}/actions/runs/{run_id}/jobs",
            "--jq",
            ".jobs[] | {name, started_at, completed_at, status, conclusion}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        jobs_fetch_failures += 1
        print(
            f"ci-timings: warning — could not fetch jobs for run {run_id} "
            f"(gh exit {proc.returncode}):",
            file=sys.stderr,
        )
        for err_line in (proc.stderr or "").splitlines():
            print(f"  {err_line}", file=sys.stderr)
        continue
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        job = json.loads(line)
        # Count only jobs that actually ran AND passed. A lane-selector
        # skip reports status=completed conclusion=skipped with
        # degenerate timestamps (often equal, sometimes out of order);
        # a failed job is unrepresentative. Both poison the median —
        # a skipped job reads 0s, quirky timestamps can even go
        # negative. This is the job-level twin of the run-level
        # success filter above.
        if job.get("status") != "completed" or job.get("conclusion") != "success":
            continue
        started, completed_at = job.get("started_at"), job.get("completed_at")
        if not started or not completed_at:
            continue
        secs = (parse(completed_at) - parse(started)).total_seconds()
        if secs <= 0:
            # A successful job with non-positive duration means
            # out-of-order timestamps. Drop the sample — but loudly:
            # if every sample for a job is bad the job vanishes from
            # the table entirely, and a silently-shorter table would
            # mis-identify the slowest job. Name run/job/timestamps so
            # the data-integrity problem is diagnosable.
            bad_timestamp_samples += 1
            print(
                f"ci-timings: warning — run {run_id} job {job['name']!r} has "
                f"non-positive duration ({secs:.0f}s): "
                f"started_at={started} completed_at={completed_at}; "
                f"excluded from the median.",
                file=sys.stderr,
            )
            continue
        job_durations.setdefault(job["name"], []).append(secs)

header = f"CI timings — {repo} :: {workflow}  ({len(successful)} successful run(s)"
if excluded:
    header += f"; {excluded} non-success excluded"
print(header + ")")
print(f"  overall run-wall median: {fmt(statistics.median(run_durations))}")
if not job_durations:
    # An empty table is a hard error whenever it was CAUSED by dropped
    # data — otherwise a fetch failure or all-bad-timestamps run would
    # exit 0 with a generic "no timings" line, hiding the data-integrity
    # failure from callers that trust stdout or the zero exit. Both
    # drop-causes are checked here, before the exit-0 path.
    if jobs_fetch_failures:
        print(
            f"ci-timings: ERROR — every per-job fetch failed "
            f"({jobs_fetch_failures}/{len(successful)} run(s)); see stderr above."
        )
        sys.exit(3)
    if bad_timestamp_samples:
        print(
            f"ci-timings: ERROR — no usable per-job timings: every fetched "
            f"job sample ({bad_timestamp_samples}) had a non-positive "
            f"duration (out-of-order timestamps — see stderr). The baseline "
            f"could not be computed."
        )
        sys.exit(3)
    print("  (no per-job timings available)")
    sys.exit(0)
print()
print(f"  {'job':<36}{'median':>9}{'min':>9}{'max':>9}  samples")
for name, durations in sorted(
    job_durations.items(), key=lambda kv: statistics.median(kv[1]), reverse=True
):
    print(
        f"  {name:<36}{fmt(statistics.median(durations)):>9}"
        f"{fmt(min(durations)):>9}{fmt(max(durations)):>9}  {len(durations)}"
    )
print()
if jobs_fetch_failures:
    print(
        f"WARNING: PARTIAL sample — {jobs_fetch_failures} of {len(successful)} "
        f"run(s) had unfetchable jobs (see stderr). The medians above are NOT a "
        f"complete baseline; re-run when gh is healthy before trusting them."
    )
    print()
if bad_timestamp_samples:
    print(
        f"WARNING: {bad_timestamp_samples} job sample(s) were dropped for "
        f"non-positive duration (out-of-order timestamps — see stderr for "
        f"run/job/timestamps). If a job is missing from the table above, all "
        f"of its samples were bad; the slowest-job ranking may be incomplete."
    )
    print()
print("Slowest job by median is the target. See docs/ci_optimization_audit.md.")
PY
