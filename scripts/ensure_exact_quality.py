#!/usr/bin/env python3
"""Make sure the exact-SHA ``quality`` job has a verdict on ONE commit, right before a deploy.

The I/O and CLI half of the exact-SHA quality tool; every decision lives in the
pure ``ensure_exact_quality_decide``. This module only READS GitHub (through the
group's ``deploy_evidence_api`` seam), DISPATCHES the canonical Main CI in its
quality-only mode, and loops until the decision is terminal:

    gh workflow run <quality_workflow> --ref <branch> \
        -f <quality_sha_input>=<sha> -f quality_only=true

The run is found by its run name, ``quality_run_title`` with ``{sha}`` filled in
(default ``Main CI — quality on <sha>``), among runs of ``quality_run_events`` created
since the commit (:func:`created_filter`, hstack#3920); no tag is
created, because Main CI takes the SHA as an input and its quality job proves
the checked-out tree IS that SHA and that the branch contains it.

A dispatch answered with HTTP 5xx is retried after 10 s and 30 s (a transient
GitHub error must not cost the deploy). Nothing is ever rerun: a live
quality-only run of the SHA is the very run that will answer, so it is waited
on until ``--wait-seconds``.

``--dispatch-only`` (hstack#4854) is the mode ``main-ci-tip-quality.yml`` runs on every push
to the branch: the same decisions, but a run of the SHA that is visibly queued or running ends
the check with exit 0 instead of being waited on. A red still exits 3 and is never
re-dispatched; a dispatch that never shows up still times out (7). It reports the job that finished
LAST and skips the jobs of a run that ended before it (hstack#4928, :func:`_observe_stable`).
With ``--newest-tip`` it checks the branch's live tip instead of ``--sha`` when that tip contains it.

Exit codes (``ensure_exact_quality_decide.Exit``): 0 green; 2 usage; 3 RED;
7 TIMEOUT; 8 UNREADABLE; 11 UNEXPECTED CONCLUSION; 12 NOT ON BRANCH (no dispatch
for a commit the branch does not contain); 13 DISPATCH REFUSED; 14 DISPATCH NO
VERDICT. ``--json`` prints one result object carrying the check's start, end
and duration, which the deploy attestation records against the budget.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache, partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_ancestor import newest_tip
from deploy_evidence_api import (
    EvidenceUnavailableError,
    as_mapping,
    configure_reads_from,
    field_int,
    field_text,
    gh_api,
    report_retry,
    run_jobs,
    workflow_runs,
)
from deploy_evidence_config import CONFIG_PATH, EvidenceConfig, load
from deploy_evidence_deadline import pause as bounded_pause
from deploy_evidence_gh import gh
from deploy_evidence_unstarted import untouched
from ensure_exact_quality_decide import (
    Action,
    Decision,
    Exit,
    QualityRun,
    decide,
    settle_dispatch_only,
)

POLL_SECONDS = 20.0
#: Pauses before each dispatch retry on HTTP 5xx (reference consumer #13302).
DISPATCH_RETRY_SECONDS: tuple[float, ...] = (10.0, 30.0)
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_HTTP_5XX = re.compile(r"\bHTTP 5\d\d\b")
#: The quality-only run of the CANONICAL ``main-ci.yml`` (its job name, run name and dispatch event).
#: ``--dispatch-only`` is the dispatcher rendered beside it, so it reads exactly that run (hstack#4861).
CANONICAL_QUALITY_WORKFLOW = "main-ci.yml"
CANONICAL_QUALITY_JOB = "Main CI quality"
CANONICAL_QUALITY_RUN_TITLE = "Main CI — quality on {sha}"
CANONICAL_QUALITY_RUN_EVENTS: tuple[str, ...] = ("workflow_dispatch",)
#: ``compare/<branch>...<sha>`` statuses meaning the branch CONTAINS the SHA.
CONTAINED = frozenset({"behind", "identical"})
#: How long before its committer date a commit's quality run may have been created: a commit made on a
#: clock running ahead carries a committer date LATER than its push, and so than its first run.
COMMIT_CLOCK_SKEW = timedelta(days=1)


@dataclass(frozen=True)
class Io:
    """The GitHub layer and the clock, injected so every path runs against fakes."""

    observe: Callable[[EvidenceConfig, str], tuple[QualityRun, ...]]
    contains: Callable[[EvidenceConfig, str], bool]
    dispatch: Callable[[EvidenceConfig, str], str | None]
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


@dataclass
class _Progress:
    dispatched: bool = False
    baseline: frozenset[int] = field(default_factory=frozenset)


def _instant(text: str | None, what: str) -> datetime:
    """``text`` as an ISO 8601 time with a UTC offset; anything else is unreadable evidence."""
    try:
        when = datetime.fromisoformat(str(text))
    except ValueError as exc:
        raise EvidenceUnavailableError(f"{what} {text!r} is not an ISO 8601 time") from exc
    if when.tzinfo is None:
        raise EvidenceUnavailableError(f"{what} {text!r} has no UTC offset")
    return when


def _quality_run(config: EvidenceConfig, run: dict[str, object], *, timed: bool = False) -> QualityRun:
    """One run and its quality job; ``timed`` (dispatch-only) also reads a finished verdict's finish time."""
    run_id = field_int(run, "id", "a quality-only run")
    read = run_jobs(config.repo, run_id, login=config.github_login)
    jobs = [job for job in read if job.get("name") == config.quality_job]
    job = jobs[0] if jobs else None
    what = f"job {config.quality_job!r} of run {run_id}"
    observed = QualityRun(
        run_id=run_id, unstarted=not read and untouched(run, datetime.now(UTC)),
        run_url=str(field_text(run, "html_url", "a quality-only run")),
        run_status=str(field_text(run, "status", "a quality-only run")),
        job_status=None if job is None else field_text(job, "status", what),
        job_conclusion=None if job is None else field_text(job, "conclusion", what, optional=True),
        job_url=None if job is None else field_text(job, "html_url", what, optional=True),
    )
    if job is None or not (timed and observed.has_finished_verdict()):
        return observed
    return replace(observed, job_completed_at=_instant(field_text(job, "completed_at", what), f"{what}: completed_at"))


@lru_cache(maxsize=16)
def created_filter(repo: str, sha: str, login: str) -> str:
    """The runs-listing filter ``created>=`` the commit's committer date less :data:`COMMIT_CLOCK_SKEW`.

    No run of a commit predates it. GitHub serves at most 1,000 runs to a filtered listing and ``workflow_runs`` reads
    a longer one in slices, so an unbounded lookup would page through the branch's whole history at every check
    (before the slices, it broke every check: hstack#3920). Read once per commit, however often it is polled.
    """
    path = f"repos/{repo}/commits/{sha}"
    commit = as_mapping(as_mapping(gh_api(path, login=login), path).get("commit"), f"{path} .commit")
    when = field_text(as_mapping(commit.get("committer"), f"{path} .commit.committer"), "date", path)
    committed = _instant(when, f"{path}: committer date")
    floor = (committed - COMMIT_CLOCK_SKEW).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"created=>={floor}"


def observe(config: EvidenceConfig, sha: str, *, dispatch_only: bool = False) -> tuple[QualityRun, ...]:
    """The SHA's quality runs: the configured run name, of any configured event, newest first.
    ``dispatch_only`` reads them as :func:`_observe_stable` does; an ordinary read reads every run's job."""
    title = config.quality_run_title.format(sha=sha)
    since = created_filter(config.repo, sha, config.github_login)

    def listing() -> list[dict[str, object]]:
        runs = [run for event in config.quality_run_events
                for run in workflow_runs(config.repo, config.quality_workflow,
                                         f"event={event}&branch={config.branch}&{since}", login=config.github_login)
                if run.get("display_title") == title]
        runs.sort(key=lambda run: field_int(run, "id", "a quality run"), reverse=True)
        return runs

    if dispatch_only:
        return _observe_stable(config, listing)
    return tuple(_quality_run(config, run) for run in listing())


def _observe_stable(config: EvidenceConfig, listing: Callable[[], list[dict[str, object]]]) -> tuple[QualityRun, ...]:
    """:func:`_observe_newest`, redone once when it skipped a run and a fresh, checked listing differs (#5148)."""
    runs = listing()
    for _attempt in range(2):
        before, observed = _checked_versions(runs), _observe_newest(config, runs)
        if before.keys() <= {quality_run.run_id for quality_run in observed}:
            return observed
        runs = listing()
        if (after := _checked_versions(runs)) == before:
            return observed
    raise EvidenceUnavailableError("the quality-only listing changed on two refreshes in a row, now differing on "
                                   f"{sorted(set(before.values()) ^ set(after.values()), key=str)}")


def _checked_versions(runs: list[dict[str, object]]) -> dict[int, tuple[int, int | None, str | None, str | None]]:
    versions: dict[int, tuple[int, int | None, str | None, str | None]] = {}
    for run in runs:
        run_id = field_int(run, "id", "a quality-only run")
        what = f"quality-only run {run_id}"
        attempt = None if run.get("run_attempt") is None else field_int(run, "run_attempt", what)
        version = (run_id, attempt, field_text(run, "status", what), field_text(run, "updated_at", what, optional=True))
        if versions.setdefault(run_id, version) != version:
            raise EvidenceUnavailableError(f"{what} is listed twice, as {versions[run_id]} and {version}")
    return versions


def _observe_newest(config: EvidenceConfig, runs: list[dict[str, object]]) -> tuple[QualityRun, ...]:
    """Each run with its finish time, read latest :func:`_finish_bound` first; a run bounded before the newest
    verdict read so far ended every job before it, so its jobs are not read and cannot turn a red UNREADABLE
    (hstack#4928). A live run is unbounded, so always read. Answered in newest-run-first order."""
    observed: list[QualityRun] = []
    newest: datetime | None = None
    for bound, run in sorted(((_finish_bound(run), run) for run in runs), key=lambda entry: entry[0], reverse=True):
        if newest is not None and bound < newest:
            continue
        quality_run = _quality_run(config, run, timed=True)
        observed.append(quality_run)
        finished = quality_run.job_completed_at
        if finished is not None and (newest is None or finished > newest):
            newest = finished
    return tuple(sorted(observed, key=lambda quality_run: quality_run.run_id, reverse=True))


def _finish_bound(run: dict[str, object]) -> datetime:
    """The latest any job of ``run`` can have finished: a completed run's ``updated_at``; unbounded while live."""
    what = f"quality-only run {field_int(run, 'id', 'a quality-only run')}"
    if field_text(run, "status", what) != "completed":
        return datetime.max.replace(tzinfo=UTC)
    return _instant(field_text(run, "updated_at", what), f"{what}: `updated_at`")


def contains(config: EvidenceConfig, sha: str) -> bool:
    """Whether ``branch`` contains ``sha`` (GitHub's compare API, never a local clone)."""
    path = f"repos/{config.repo}/compare/{config.branch}...{sha}"
    status = field_text(as_mapping(gh_api(path, login=config.github_login), path), "status", path)
    return status in CONTAINED


def dispatch(config: EvidenceConfig, sha: str, sleep: Callable[[float], None] = time.sleep) -> str | None:
    """Dispatch the quality-only run; ``None`` when accepted, else the refusal."""

    if not config.quality_sha_input:
        return (f"{config.quality_workflow} has no exact-SHA dispatch input in the rendered config "
                "(`quality_sha_input` is empty: set `focus_review.full_main_ci.sha_input`)")
    args = ["workflow", "run", config.quality_workflow, "--repo", config.repo, "--ref", config.branch,
            "-f", f"{config.quality_sha_input}={sha}", "-f", "quality_only=true"]
    pauses = (*DISPATCH_RETRY_SECONDS, None)
    for attempt, pause in enumerate(pauses, start=1):
        proc = gh(args, login=config.github_login)
        if proc.returncode == 0:
            return None
        if pause is None or not _HTTP_5XX.search(proc.stderr):
            return f"`gh {' '.join(args)}` exited {proc.returncode}: {proc.stderr.strip()}"
        report_retry(f"`gh {' '.join(args)}`", attempt, len(pauses), proc.stderr, pause)
        bounded_pause(pause, sleep)
    raise AssertionError("unreachable")


def _dispatch_step(config: EvidenceConfig, sha: str, runs: tuple[QualityRun, ...], progress: _Progress,
                   io: Io) -> Decision | None:
    """Carry out a DISPATCH decision; a terminal FAIL decision when it cannot."""

    if not io.contains(config, sha):
        return Decision(Action.FAIL, f"NOT ON BRANCH: {config.branch} does not contain {sha}; nothing "
                        "was dispatched (a Main CI verdict is only issued for a commit on the branch)",
                        Exit.NOT_ON_BRANCH)
    refused = io.dispatch(config, sha)
    if refused is not None:
        return Decision(Action.FAIL, f"DISPATCH REFUSED for {sha}: {refused}", Exit.DISPATCH_REFUSED)
    progress.dispatched = True
    progress.baseline = frozenset(run.run_id for run in runs)
    return None


def _step(config: EvidenceConfig, sha: str, progress: _Progress, io: Io, *,
          dispatch_only: bool = False) -> Decision:
    """Observe once, decide, and act on a DISPATCH; an unreadable answer is terminal."""

    try:
        runs = io.observe(config, sha)
        decision = decide(sha, runs, dispatched=progress.dispatched, baseline=progress.baseline,
                          dispatch_only=dispatch_only)
        if decision.action is Action.DISPATCH:
            print(f"ensure-exact-quality: {decision.message}", file=sys.stderr)
            return _dispatch_step(config, sha, runs, progress, io) or Decision(Action.WAIT, "dispatched")
    except EvidenceUnavailableError as exc:
        return Decision(Action.FAIL, f"UNREADABLE: {config.quality_workflow} for {sha}: {exc}", Exit.UNREADABLE)
    return decision


def ensure(config: EvidenceConfig, sha: str, *, wait_seconds: float, io: Io,
           poll_seconds: float = POLL_SECONDS, dispatch_only: bool = False) -> Decision:
    """Drive the exact-SHA ``quality`` job on ``sha`` to a terminal decision.

    ``dispatch_only`` also ends once a run of the SHA is visibly live (``settle_dispatch_only``).
    """

    deadline = io.clock() + wait_seconds
    progress, last = _Progress(), ""
    decision = Decision(Action.WAIT, "no completed observation")
    while True:
        if io.clock() >= deadline:
            return _timeout(config, sha, wait_seconds, decision)
        decision = _step(config, sha, progress, io, dispatch_only=dispatch_only)
        if dispatch_only:
            decision = settle_dispatch_only(sha, decision) or decision
        # A red that an observation begun in time confirmed is a verdict, not a timeout (hstack#4861).
        if io.clock() > deadline and not (dispatch_only and decision.exit is Exit.RED):
            return _timeout(config, sha, wait_seconds, decision)
        if decision.action in (Action.DONE, Action.FAIL):
            return decision
        if decision.message != last:
            print(f"ensure-exact-quality: {decision.message}", file=sys.stderr)
            last = decision.message
        if io.clock() >= deadline:
            return _timeout(config, sha, wait_seconds, decision)
        bounded_pause(min(poll_seconds, max(0.0, deadline - io.clock())), io.sleep)


def _timeout(config: EvidenceConfig, sha: str, wait: float, decision: Decision) -> Decision:
    return Decision(Action.FAIL, f"TIMEOUT: no `{config.quality_job}` verdict on {sha} within "
                    f"{wait:.0f}s ({decision.message})", Exit.TIMEOUT, decision.run)


def result_record(sha: str, decision: Decision, started: datetime, finished: datetime) -> dict[str, object]:
    """The ``--json`` object: the verdict plus the check's start, end and duration."""

    return {
        "sha": sha, "exit": decision.exit.value, "verdict": decision.exit.name, "message": decision.message,
        "run_url": None if decision.run is None else decision.run.run_url,
        "job_url": None if decision.run is None else decision.run.job_url,
        "started_at": started.isoformat(timespec="seconds"), "finished_at": finished.isoformat(timespec="seconds"),
        "duration_seconds": round((finished - started).total_seconds(), 1),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ensure the exact-SHA quality job has a verdict on ONE commit "
                                     "(dispatch Main CI's quality-only mode when none exists; wait; never "
                                     "launder a red). Exit codes: see the module docstring.")
    parser.add_argument("--sha", required=True, help="the full 40-character lowercase commit SHA")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="rendered deploy_evidence_config.json")
    parser.add_argument("--wait-seconds", type=float, default=None,
                        help="verdict deadline (default: the config's phase0_budget_seconds)")
    parser.add_argument("--json", action="store_true", help="print one JSON result object on stdout")
    parser.add_argument("--dispatch-only", action="store_true",
                        help="return 0 once a run of the SHA is live or green instead of waiting for its verdict "
                        "(the push-triggered tip dispatcher, hstack#4854); a red still exits non-zero")
    parser.add_argument("--newest-tip", action="store_true",
                        help="with --dispatch-only: check the branch's live tip instead when it contains --sha")
    return parser


def dispatch_only_config(config: EvidenceConfig) -> EvidenceConfig:
    """The config ``--dispatch-only`` observes with: the canonical Main CI quality run when it dispatches
    ``main-ci.yml`` (hstack#4861), the config unchanged otherwise. Any configured value it replaces is
    named on stderr, never swapped silently."""
    if config.quality_workflow != CANONICAL_QUALITY_WORKFLOW:
        return config
    canonical = replace(config, quality_job=CANONICAL_QUALITY_JOB, quality_run_title=CANONICAL_QUALITY_RUN_TITLE,
                        quality_run_events=CANONICAL_QUALITY_RUN_EVENTS)
    if canonical != config:
        print(f"ensure-exact-quality: --dispatch-only reads the canonical {CANONICAL_QUALITY_WORKFLOW} quality run "
              f"(job {CANONICAL_QUALITY_JOB!r}, run name {CANONICAL_QUALITY_RUN_TITLE!r}, events "
              f"{list(CANONICAL_QUALITY_RUN_EVENTS)}), not the configured job {config.quality_job!r}, run name "
              f"{config.quality_run_title!r}, events {list(config.quality_run_events)}", file=sys.stderr)
    return canonical


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    sha = str(args.sha)
    if not _FULL_SHA.match(sha):
        parser.error(f"--sha must be a full 40-character lowercase hex SHA, got {sha!r}")
    if args.newest_tip and not args.dispatch_only:
        parser.error("--newest-tip needs --dispatch-only: a deploy proves the SHA it names, never another one")
    config = load(args.config)
    if args.dispatch_only:
        config = dispatch_only_config(config)
    configure_reads_from(config)
    try:
        sha = newest_tip(config, sha) if args.newest_tip else sha
    except EvidenceUnavailableError as exc:
        print(f"ensure-exact-quality: UNREADABLE: the live tip of {config.branch}: {exc}", file=sys.stderr)
        return Exit.UNREADABLE.value
    wait = float(config.phase0_budget_seconds if args.wait_seconds is None else args.wait_seconds)
    started = datetime.now(UTC)
    read_runs = partial(observe, dispatch_only=bool(args.dispatch_only))
    decision = ensure(config, sha, wait_seconds=wait, io=Io(observe=read_runs, contains=contains, dispatch=dispatch),
                      dispatch_only=bool(args.dispatch_only))
    record = result_record(sha, decision, started, datetime.now(UTC))
    if args.json:
        print(json.dumps(record, sort_keys=True))
    verdict = "OK" if decision.exit is Exit.OK else f"FAILED (exit {decision.exit.value}, {decision.exit.name})"
    print(f"ensure-exact-quality: {verdict} in {record['duration_seconds']}s: {decision.message}",
          file=sys.stdout if decision.exit is Exit.OK and not args.json else sys.stderr)
    return decision.exit.value


if __name__ == "__main__":
    raise SystemExit(main())
