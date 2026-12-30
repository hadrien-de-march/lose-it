"""``ci_schedule_results``: did the newest scheduled run of each workflow end green?

``ci_schedule_cadence/<workflow>`` grades that a scheduled workflow RAN in time, and a run that failed did run. So a
workflow that fails every day read PASS: hstack's daily audit of dropped review findings ended red on each of its
scheduled runs from 22 to 27 December 2026, and no row said so.

A result is a finished run of a cron, or one that was dispatched: the catch-up tick runs most of its targets that way,
and one green run started by hand after a repair clears the workflow at once. A workflow counts as failing when its
newest result failed. WARN with one failing workflow, FAIL when one failed :data:`IN_A_ROW` times in a row.

Some watchdogs go red to REPORT something. Where another row grades what they report (:func:`_reported_by`), they stay
at WARN and name that row, so one cause never fails two rows. Every other red run counts in full: whether it met an
error or found something, nobody acted on it.
"""

from __future__ import annotations

from collections.abc import Mapping
from itertools import takewhile
from typing import Final, NamedTuple

from check_platform.backlog_runless import ROW_NONE
from check_platform.context import Context, guarded
from check_platform.declared_runners import ONLINE_ROW
from check_platform.main_branch import ISSUE_ROW
from check_platform.rows import Row, Status
from check_platform.schedule_cadence import crons_by_workflow
from check_platform.schedule_runs import Listing, Run, read_listing, with_own_runs

SECTION = "ci"
PLACE: Final = 25
ROW: Final = "ci_schedule_results"
#: UNVALIDATED: one red run can be a passing cause, a third in a row is a workflow nobody repairs.
IN_A_ROW: Final = 3
TARGET: Final = "the newest finished run of every scheduled workflow is green"
#: A run for a push or a pull request is no result: a workflow often has a small green part that runs at every merge.
_EVENTS: Final = frozenset({"schedule", "workflow_dispatch"})
_FAILED: Final = frozenset({"failure", "timed_out", "startup_failure"})
#: A conclusion outside these (cancelled, skipped, none yet) says nothing about the workflow.
_ENDED: Final = _FAILED | {"success", "neutral"}


class Failing(NamedTuple):
    """One workflow whose newest finished runs failed, newest first, and the row that grades its report, if any."""

    file: str
    runs: tuple[Run, ...]
    reported_by: str

    @property
    def status(self) -> Status:
        return Status.FAIL if len(self.runs) >= IN_A_ROW and not self.reported_by else Status.WARN

    def words(self, ctx: Context) -> str:
        newest = self.runs[0]
        times = f"failed {len(self.runs)} times in a row" if len(self.runs) > 1 else "failed"
        report = f" (a red run is its report: see {self.reported_by})" if self.reported_by else ""
        return f"{self.file} {times}, newest run {newest.id} {ctx.when(newest.created_at)}{report}"


def _reported_by(ctx: Context) -> Mapping[str, str]:
    """The watchdogs whose red run is a report, each with the row that grades what it reports."""
    declared = {ctx.board.freshness_workflow: ISSUE_ROW} if ctx.board.freshness_workflow else {}
    return {"runner-health-watchdog.yml": ONLINE_ROW, "pr-ci-observability-watchdog.yml": ROW_NONE, **declared}


def _results(listing: Listing, file: str) -> list[Run]:
    """The runs of ``file`` that ended with an answer, newest first."""
    runs = [run for run in listing.runs
            if run.path.rsplit("/", 1)[-1] == file and run.event in _EVENTS and run.conclusion in _ENDED]
    return sorted(runs, key=lambda run: run.created_at, reverse=True)


def _failed_in_a_row(ctx: Context, file: str, listing: Listing) -> tuple[Run, ...]:
    """Its newest results that all failed, from its own listing too; one more read, only for a failing workflow."""
    return tuple(takewhile(lambda run: run.conclusion in _FAILED, _results(with_own_runs(ctx, file, listing), file)))


def _row(ctx: Context) -> Row:
    table = crons_by_workflow(ctx.repo_root)
    if not table:
        return Row(ROW, SECTION, Status.NA, "no workflow declares a cron", TARGET)
    listing = read_listing(ctx, with_dispatch=True)
    active = [file for file in table if listing.states.get(file, ("", None))[0] == "active"]
    newest = {file: runs[0] for file in active if (runs := _results(listing, file))}
    if not newest:
        return Row(ROW, SECTION, Status.NA, "no run of a scheduled workflow has ended yet", TARGET)
    reports = _reported_by(ctx)
    read = [Failing(file, _failed_in_a_row(ctx, file, listing), reports.get(file, ""))
            for file, run in newest.items() if run.conclusion in _FAILED]
    failing = sorted((one for one in read if one.runs), key=lambda one: (one.status is not Status.FAIL, -len(one.runs)))
    evidence = (f"{len(newest)} of {len(active)} active scheduled workflows have a finished run listed",)
    if not failing:
        return Row(ROW, SECTION, Status.PASS, f"all {len(newest)} green", TARGET, evidence)
    worst = failing[0]
    return Row(ROW, SECTION, worst.status, "; ".join(one.words(ctx) for one in failing), TARGET, evidence,
               f"read why with `gh run view {worst.runs[0].id} --log-failed`; repair {worst.file} or act on what it "
               f"found, then prove it with `gh workflow run {worst.file} --ref {ctx.evidence.branch}`")


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx))
