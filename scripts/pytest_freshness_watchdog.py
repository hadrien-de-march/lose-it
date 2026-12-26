#!/usr/bin/env python3
"""Does ``main`` carry a GREEN full test verdict within the last N hours?

Operator decisions 2026-09-26 and 2026-09-25: full pytest is advisory per
merge, but main needs one green full run inside ``--window-hours`` (the knob
``main_ci.verdict_window_hours``, 192 h by default). This module reads
Main CI evidence and keeps ONE rolling issue with label :data:`LABEL`:
* RED: the newest decided run failed inside the window, outranking an older green in the window.
* UNVERIFIED: no success inside the window. Cancelled runs decide nothing.
* GREEN: a success inside the window and no newer red; close a recovered alert.

``--verdict-job NAME`` reads THAT JOB, since push-light workflow success does
not prove tests ran. An absent/skipped verdict job decides nothing. Plain API
reads retry transient server errors twice; exhausted or malformed input exits
2, never GREEN. Alert states exit 1. The producer is the scheduled full run.
``--supersede-shard-prefix`` (knob ``main_ci.verdict_supersede``, hstack#4308): a
RED run whose every failed shard was re-proven on a descendant commit is GREEN,
naming both (``pytest_freshness_supersede``). GitHub reads: ``pytest_freshness_gh``.
Canonical copy: ``templates/scripts/pytest_freshness_watchdog.py``.
"""

from __future__ import annotations

import argparse
import dataclasses
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_alert_labels  # noqa: E402
import pytest_freshness_supersede as supersede  # noqa: E402
from pytest_freshness_gh import JOBS_PAGE_SIZE as JOBS_PAGE_SIZE  # noqa: E402
from pytest_freshness_gh import (  # noqa: E402
    VERDICT_JOB_NAME,
    GhRunner,
    WatchdogInputError,
    admission_refused,
    all_jobs,
    default_gh,
    each_read_once,
    job_conclusion,
)
from pytest_freshness_gh import read_json as _json  # noqa: E402

WORKFLOW_FILE = "main-ci.yml"
BRANCH = "main"
DEFAULT_WINDOW_HOURS = 192  # Settings' default only (= main_ci.verdict_window_hours's, test-pinned); never the CLI
LABEL = "pytest-freshness"
MARKER = "<!-- pytest-freshness-watchdog -->"
RED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
DECIDED_CONCLUSIONS = RED_CONCLUSIONS | {"success"}
REFILL_HINT = "gh workflow run pytest-cadence.yml --ref main"

#: GitHub's largest page, for the runs listing. A page shorter than this is the end of the listing.
PAGE_SIZE = 100
#: ``main-ci.yml``'s run-name of a quality-only run: one per merge, so a week of them buried the last full run under
#: hundreds of jobs reads and the job hit its wall with the alert still open (2026-12-22).
QUALITY_ONLY_RE = re.compile(r"Main CI — quality on [0-9a-f]{40}")
#: ``main-ci.yml``'s run-name ends ``on <sha>``, the TESTED commit (a dispatch's head_sha is the tip).
TESTED_SHA_RE = re.compile(r"\bon ([0-9a-f]{40})\s*$")


@dataclass(frozen=True)
class Settings:
    """What to read and how to report it; the defaults are hstack's own shape."""
    workflow: str = WORKFLOW_FILE
    branch: str = BRANCH
    window_hours: int = DEFAULT_WINDOW_HOURS
    #: ``None`` reads the run conclusion; a name reads that job's conclusion.
    verdict_job: str | None = None
    refill_hint: str = REFILL_HINT
    #: Shard job-name prefixes and extra proof workflows of the supersede rule; no prefix = rule off.
    supersede_prefixes: tuple[str, ...] = ()
    supersede_workflows: tuple[str, ...] = ()

    @property
    def title(self) -> str:
        return f"pytest freshness: {self.branch} lacks a green full pytest run within {self.window_hours} h"


DEFAULTS = Settings()
TITLE = DEFAULTS.title


class State(Enum):
    GREEN = "green"
    RED = "red"
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class Run:
    run_id: int
    status: str
    conclusion: str
    created_at: datetime
    head_sha: str
    url: str
    tested_sha: str = ""  # the SHA in its run-name, else ``head_sha``
    quality_only: bool = False  # its run-name says it runs no test, so no jobs read is spent on it


@dataclass(frozen=True)
class Verdict:
    state: State
    newest_decided: Run | None
    newest_green: Run | None
    supersession: supersede.Supersession | None = None


def _parse_time(raw: object, run_id: object) -> datetime:
    if not isinstance(raw, str):
        raise WatchdogInputError(f"run {run_id!r}: created_at is {raw!r}, not a timestamp")
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def parse_runs(payload: object, workflow: str = WORKFLOW_FILE) -> list[Run]:
    """Turn the ``/actions/workflows/<file>/runs`` payload into :class:`Run` rows."""
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        raise WatchdogInputError(f"{workflow} runs payload has no workflow_runs list")
    runs: list[Run] = []
    for row in payload["workflow_runs"]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), int):
            raise WatchdogInputError(f"{workflow} runs payload holds a malformed row: {row!r}")
        runs.append(
            Run(
                run_id=row["id"],
                status=str(row.get("status") or ""),
                conclusion=str(row.get("conclusion") or ""),
                created_at=_parse_time(row.get("created_at"), row["id"]),
                head_sha=str(row.get("head_sha") or ""),
                url=str(row.get("html_url") or ""),
                tested_sha=_tested_sha(row),
                quality_only=QUALITY_ONLY_RE.fullmatch(str(row.get("display_title") or "")) is not None,
            )
        )
    return runs


def _tested_sha(row: dict[str, object]) -> str:
    """The SHA named at the end of the run's ``display_title``, else its ``head_sha``."""
    match = TESTED_SHA_RE.search(str(row.get("display_title") or ""))
    return match.group(1) if match else str(row.get("head_sha") or "")


def classify(runs: Sequence[Run], now: datetime, window_hours: int = DEFAULT_WINDOW_HOURS) -> Verdict:
    """Apply the RED > UNVERIFIED > GREEN rules to the runs on the branch. A red older than the window proves nothing
    about today's branch, as a green one does not: it is named, and the state is UNVERIFIED (no green either)."""
    decided = sorted(
        (r for r in runs if r.status == "completed" and r.conclusion in DECIDED_CONCLUSIONS),
        key=lambda r: r.created_at,
        reverse=True,
    )
    newest = decided[0] if decided else None
    window_start = now - timedelta(hours=window_hours)
    greens = [r for r in decided if r.conclusion == "success" and r.created_at >= window_start]
    newest_green = greens[0] if greens else None
    if newest is not None and newest.conclusion in RED_CONCLUSIONS and newest.created_at >= window_start:
        return Verdict(State.RED, newest, newest_green)
    if newest_green is None:
        return Verdict(State.UNVERIFIED, newest, None)
    return Verdict(State.GREEN, newest, newest_green)


def _describe(run: Run | None) -> str:
    if run is None:
        return "none"
    stamp = run.created_at.strftime("%Y-%m-%dT%H:%MZ")
    return f"run {run.run_id} ({run.conclusion}, {stamp}, `{run.head_sha[:12]}`) {run.url}"


def render_body(verdict: Verdict, repo: str, now: datetime, settings: Settings = DEFAULTS) -> str:
    """The rolling issue body for an alert state."""
    branch, hours = settings.branch, settings.window_hours
    cause = {
        State.RED: f"the newest decided full pytest run on `{branch}` FAILED",
        State.UNVERIFIED: f"no full pytest run on `{branch}` concluded success in the last {hours} h",
    }[verdict.state]
    source = f"; verdict job: `{settings.verdict_job}`" if settings.verdict_job else ""
    return "\n".join(
        [
            MARKER,
            f"**State:** `{verdict.state.value.upper()}` -- {cause}.",
            "",
            f"- repository: `{repo}`; workflow: `{settings.workflow}` on `{branch}`{source}",
            f"- newest decided run: {_describe(verdict.newest_decided)}",
            f"- newest green inside the window: {_describe(verdict.newest_green)}",
            *(supersede.body_lines(verdict.supersession) if verdict.supersession else []),
            f"- checked at: {now.strftime('%Y-%m-%dT%H:%MZ')}",
            "",
            f"Pytest is advisory per merge; `{branch}` must still carry a green full run within",
            f"{hours} h. Fix the red, then refill the window with `{settings.refill_hint}`.",
        ]
    )


def fetch_runs(repo: str, gh: GhRunner, settings: Settings = DEFAULTS, page: int = 1) -> list[Run]:
    """One page of the workflow's runs on the branch, newest first."""
    path = f"repos/{repo}/actions/workflows/{settings.workflow}/runs?branch={settings.branch}&per_page={PAGE_SIZE}"
    if page > 1:
        path += f"&page={page}"
    return parse_runs(_json(gh(["api", path]), f"`gh api {path}`"), settings.workflow)


@dataclass
class _Walk:
    """What the newest-first walk has established so far."""
    window_start: datetime
    resolved: list[Run] = field(default_factory=list)
    decided: bool = False
    green: bool = False

    def settled_before(self, run: Run) -> bool:
        """Runs older than ``run`` can no longer change the verdict."""
        return self.decided and (self.green or run.created_at < self.window_start)

    def take(self, run: Run) -> None:
        if run.status == "completed":
            self.decided = self.decided or run.conclusion in DECIDED_CONCLUSIONS
            in_window = run.created_at >= self.window_start
            self.green = self.green or (run.conclusion == "success" and in_window)
        self.resolved.append(run)


def resolve_verdict(run: Run, repo: str, gh: GhRunner, settings: Settings) -> Run:
    """``run`` with its verdict read from ``settings.verdict_job`` when one is named."""
    if settings.verdict_job and run.quality_only:
        return dataclasses.replace(run, conclusion="skipped")
    if settings.verdict_job and run.status == "completed":
        conclusion = job_conclusion(repo, run.run_id, settings.verdict_job, gh)
        if conclusion == "failure" and admission_refused(repo, run.run_id, gh):
            conclusion = "skipped"  # a refusal ran no test (hstack#4398): it decides nothing, like a skipped job
        return dataclasses.replace(run, conclusion=conclusion)
    return run


def walk_runs(repo: str, gh: GhRunner, now: datetime, settings: Settings = DEFAULTS) -> list[Run]:
    """The runs that decide the verdict, newest first, reading pages and jobs lazily.

    Pages on until the newest decided run is known AND a green inside the window
    is found or the walk has left the window, or until history is exhausted (a
    short page). A push-light workflow can bury its last real verdict under a
    page of skipped push runs, so the first page is never taken as the whole
    history; every read stops as soon as older runs cannot matter.
    """
    walk = _Walk(now - timedelta(hours=settings.window_hours))
    page = 1
    while True:
        rows = fetch_runs(repo, gh, settings, page)
        for run in sorted(rows, key=lambda r: r.created_at, reverse=True):
            if walk.settled_before(run):
                return walk.resolved
            walk.take(resolve_verdict(run, repo, gh, settings))
        if len(rows) < PAGE_SIZE:
            return walk.resolved
        page += 1


def find_open_alert(repo: str, gh: GhRunner) -> int | None:
    raw = gh(["issue", "list", "--repo", repo, "--label", LABEL, "--state", "open", "--json", "number,body"])
    rows = _json(raw, f"`gh issue list --label {LABEL}`")
    if not isinstance(rows, list):
        raise WatchdogInputError(f"`gh issue list --label {LABEL}` returned {rows!r}, not a list")
    ours = [r["number"] for r in rows if isinstance(r, dict) and MARKER in str(r.get("body", ""))]
    if len(ours) > 1:
        raise WatchdogInputError(f"{len(ours)} open {LABEL} issues carry the marker ({ours}); keep exactly one")
    return int(ours[0]) if ours else None


def publish(verdict: Verdict, repo: str, gh: GhRunner, now: datetime, settings: Settings = DEFAULTS) -> str:
    """Create/refresh the rolling issue on alert; comment + close it on recovery."""
    existing = find_open_alert(repo, gh)
    if verdict.state is State.GREEN:
        if existing is None:
            return "green; no open alert"
        note = f"{MARKER}\nRecovered: {_describe(verdict.newest_green)} is green inside the window."
        if verdict.supersession is not None:
            lines = supersede.body_lines(verdict.supersession)
            note = "\n".join([MARKER, "Recovered: the red run is superseded.", *lines])
        gh(["issue", "comment", str(existing), "--repo", repo, "--body", note])
        gh(["issue", "close", str(existing), "--repo", repo])
        return f"green; closed alert #{existing}"
    body = render_body(verdict, repo, now, settings)
    if existing is not None:
        gh(["issue", "edit", str(existing), "--repo", repo, "--body", body])
        return f"{verdict.state.value}; refreshed alert #{existing}"
    gh(ci_alert_labels.label_create_argv(LABEL, repo))  # the declared colour and description
    gh(["issue", "create", "--repo", repo, "--label", LABEL, "--title", settings.title, "--body", body])
    return f"{verdict.state.value}; opened a new alert"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--repo", required=True, help="owner/name of the repository to check")
    parser.add_argument("--dry-run", action="store_true", help="classify and print; touch no issue")
    parser.add_argument("--workflow", default=WORKFLOW_FILE, help="the Main CI workflow file whose runs are read")
    parser.add_argument("--branch", default=BRANCH, help="the branch whose freshness is checked")
    parser.add_argument("--window-hours", type=window_hours, required=True, help="main_ci.verdict_window_hours")
    parser.add_argument("--verdict-job", default=None, help="read this job's conclusion, not the run's")
    parser.add_argument("--refill-hint", default=REFILL_HINT, help="the command the alert tells a reader to run")
    parser.add_argument("--supersede-shard-prefix", action="append", default=[], metavar="PREFIX",
                        help="a shard job-name prefix (deploy_evidence.shard_lanes); giving any turns the rule on")
    parser.add_argument("--supersede-proof-workflow", action="append", default=[], metavar="FILE",
                        help="an extra workflow whose runs may re-prove a shard (the producer)")
    parser.add_argument("--github-output", default=None, help="append state/red_run_id/red_head_sha here")
    return parser


def window_hours(raw: str) -> int:
    """``--window-hours``: whole hours >= 1; anything else is refused naming the knob."""
    if raw.isdigit() and int(raw) >= 1:
        return int(raw)
    raise argparse.ArgumentTypeError(f"must be whole hours >= 1 (main_ci.verdict_window_hours), got {raw!r}")


def _supersession(runs: Sequence[Run], red: Run, repo: str, gh: GhRunner, now: datetime,
                  settings: Settings) -> supersede.Supersession:
    """Judge the red run with this module's own readers (no second GitHub reader)."""
    since = now - timedelta(hours=settings.window_hours)
    rule = supersede.Rule(settings.supersede_prefixes, settings.verdict_job, since, VERDICT_JOB_NAME)

    def page(workflow: str, number: int) -> list[Run]:
        return fetch_runs(repo, gh, dataclasses.replace(settings, workflow=workflow), number)

    def compare(base: str, head: str) -> object:
        return _json(gh(["api", f"repos/{repo}/compare/{base}...{head}?per_page=1"]), "compare")

    reads = supersede.Reads(lambda run_id: all_jobs(repo, run_id, gh), compare)
    known = [run for run in runs if not (settings.verdict_job and run.quality_only)]  # no shard in it to re-prove one
    return supersede.assess(red, supersede.later_runs(known, settings.supersede_workflows, page, rule), rule, reads)


def _verdict(repo: str, gh: GhRunner, now: datetime, settings: Settings) -> Verdict:
    gh = each_read_once(gh)
    runs = walk_runs(repo, gh, now, settings)
    verdict = classify(runs, now, settings.window_hours)
    red = verdict.newest_decided
    if verdict.state is not State.RED or red is None or not settings.supersede_prefixes:
        return verdict
    found = _supersession(runs, red, repo, gh, now, settings)
    return dataclasses.replace(verdict, state=State.GREEN if found.superseded else State.RED, supersession=found)


def github_output_lines(verdict: Verdict) -> list[str]:
    """The verdict as job outputs for the attribution job; the red fields only when RED."""
    red = verdict.newest_decided if verdict.state is State.RED else None
    return [
        f"state={verdict.state.value}",
        f"red_run_id={red.run_id if red else ''}",
        f"red_head_sha={(red.tested_sha or red.head_sha) if red else ''}",
    ]


def write_github_output(path: str, verdict: Verdict) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(github_output_lines(verdict)) + "\n")


def main(argv: Sequence[str] | None = None, gh: GhRunner = default_gh) -> int:
    args = _parser().parse_args(argv)
    settings = Settings(args.workflow, args.branch, args.window_hours, args.verdict_job or None, args.refill_hint,
                        tuple(args.supersede_shard_prefix), tuple(args.supersede_proof_workflow))
    now = datetime.now(UTC)
    try:
        verdict = _verdict(args.repo, gh, now, settings)
        if args.github_output:
            write_github_output(args.github_output, verdict)
        outcome = "dry-run; no issue touched" if args.dry_run else publish(verdict, args.repo, gh, now, settings)
    except WatchdogInputError as exc:
        print(f"pytest-freshness-watchdog: CANNOT DECIDE for {args.repo}: {exc}", file=sys.stderr)
        return 2
    print(f"pytest-freshness-watchdog: {args.repo} state={verdict.state.value.upper()} ({outcome})")
    print(f"  newest decided: {_describe(verdict.newest_decided)}")
    print(f"  newest green in {settings.window_hours} h: {_describe(verdict.newest_green)}")
    if verdict.supersession is not None:
        print("\n".join(supersede.body_lines(verdict.supersession)))
    return 0 if verdict.state is State.GREEN else 1


if __name__ == "__main__":
    sys.exit(main())
