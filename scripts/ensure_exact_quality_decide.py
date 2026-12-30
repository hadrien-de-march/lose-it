"""What to do next for ONE exact SHA's ``quality`` verdict: pure, so every branch is unit-tested.

The verdict lives on the canonical Main CI's quality-only runs (``main_ci.quality_steps``):
a ``workflow_dispatch`` with ``quality_only=true`` whose run name is the configured
``quality_run_title`` (default ``Main CI — quality on <sha>``) and whose job is the
configured ``quality_job``.
Only such a run's job is read. Ported from the reference consumer's
``ensure_exact_quality_decide`` and simplified for a Main CI that dispatches on
an exact SHA input: no tag, and no push-run ``quality`` to rerun.

* a green job on any run of the SHA -> DONE (any green wins: the board and the deploy gate read
  it as deploy evidence for that tree). ``--dispatch-only`` is the push-time detector instead, so
  it reports the newest finished verdict (green, red or unclassifiable; cancelled and skipped are
  none), which surfaces a flaky red on main (hstack#4861). Newest is the job that FINISHED last, not
  the highest run id: a re-run attempt of an older run can finish after a newer run (hstack#4928);
* a run still queued or running -> WAIT (a second dispatch would only evict it:
  the quality-only run's concurrency group keeps one pending run per SHA);
* a RED job -> FAIL. A red is a defect to fix, never re-dispatched to launder a green;
* an unclassifiable conclusion -> FAIL, nothing dispatched;
* after THIS invocation dispatched: only a run it did not see before (not in
  ``baseline``) can end the wait; one that completes without a verdict -> FAIL;
* otherwise (no run, or runs that ended without a verdict) -> DISPATCH.

``--dispatch-only`` (hstack#4854, the push-triggered tip dispatcher) also ends on a WAIT whose
run is visible (:func:`settle_dispatch_only`): a live run is a verdict on its way, but only while
its quality job is unfinished; a finished job is judged like a completed run's (hstack#4861).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum, IntEnum

RED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
NO_VERDICT_CONCLUSIONS = frozenset({"cancelled", "skipped"})


class Exit(IntEnum):
    OK = 0
    RED = 3
    TIMEOUT = 7
    UNREADABLE = 8
    UNEXPECTED_CONCLUSION = 11
    NOT_ON_BRANCH = 12
    DISPATCH_REFUSED = 13
    DISPATCH_NO_VERDICT = 14


class Action(Enum):
    DONE = "done"
    WAIT = "wait"
    DISPATCH = "dispatch"
    FAIL = "fail"


@dataclass(frozen=True)
class QualityRun:
    """One quality-only Main CI run of the SHA and its quality job (``None`` until the job exists)."""

    run_id: int
    run_url: str
    run_status: str
    job_status: str | None
    job_conclusion: str | None
    job_url: str | None
    #: When the quality job of the run's latest attempt finished. Read only for ``--dispatch-only``,
    #: which orders finished verdicts by it (hstack#4928); ``None`` in an ordinary read.
    job_completed_at: datetime | None = None
    #: GitHub took the run in and never started it (``deploy_evidence_unstarted``): it is not live, so nothing waits for
    #: it. It is seen like any run: after a dispatch an ordinary check never reads it again; ``--dispatch-only`` does.
    unstarted: bool = False

    def has_finished_verdict(self) -> bool:
        """The quality job finished with a verdict: green, red or unclassifiable; cancelled/skipped are none."""

        return self.job_status == "completed" and self.job_conclusion not in NO_VERDICT_CONCLUSIONS | {None}

    def label(self) -> str:
        job = "no job for over an hour: GitHub never started it" if self.unstarted else (
            f"job {self.job_conclusion or self.job_status}")
        return f"run {self.run_id} ({self.run_url}, {self.run_status}, {job})"


@dataclass(frozen=True)
class Decision:
    action: Action
    message: str
    exit: Exit = Exit.OK
    run: QualityRun | None = None


def _red(sha: str, run: QualityRun) -> Decision:
    return Decision(Action.FAIL, f"RED: quality concluded {run.job_conclusion} on {sha}: {run.label()}. "
                    "Fix it; it is never re-dispatched to launder a green.", Exit.RED, run)


def _newest_verdict(sha: str, runs: tuple[QualityRun, ...]) -> tuple[QualityRun, ...] | Decision:
    """Dispatch-only reads the NEWEST finished verdict (module docstring): the run whose quality job
    finished LAST with a verdict, alone, the higher run id breaking a tie; cancelled/skipped are no
    verdict. None yet: every run, unchanged. A finished verdict without its finish time cannot be
    ordered, so it is UNREADABLE, never guessed from the run id (hstack#4928)."""

    timed: list[tuple[datetime, int, QualityRun]] = []
    for run in runs:
        if not run.has_finished_verdict():
            continue
        if run.job_completed_at is None:
            return Decision(Action.FAIL, f"UNREADABLE: quality on {sha}: {run.label()} finished with no "
                            "completion time, so the newest verdict cannot be told.", Exit.UNREADABLE, run)
        timed.append((run.job_completed_at, run.run_id, run))
    if not timed:
        return runs
    return (max(timed, key=lambda entry: entry[:2])[2],)


def _verdict(sha: str, runs: tuple[QualityRun, ...], *, dispatch_only: bool) -> Decision | None:
    if dispatch_only:
        newest = _newest_verdict(sha, runs)
        if isinstance(newest, Decision):
            return newest
        runs = newest
    for run in runs:
        if run.job_status == "completed" and run.job_conclusion == "success":
            return Decision(Action.DONE, f"quality is green on {sha}: {run.label()}", run=run)
    # Dispatch-only ends on a live run without waiting, so a run counts as live there only while its
    # quality JOB is unfinished: a finished job is judged by its conclusion like a completed run's
    # (hstack#4861).
    live = [run for run in runs if run.run_status != "completed" and not run.unstarted
            and not (dispatch_only and run.job_status == "completed")]
    if live:
        return Decision(Action.WAIT, f"quality on {sha} is not finished: {live[0].label()}", run=live[0])
    red = [run for run in runs if run.job_conclusion in RED_CONCLUSIONS]
    if red:
        return _red(sha, red[0])
    odd = [run for run in runs if run.job_conclusion not in NO_VERDICT_CONCLUSIONS | {None}]
    if odd:
        return Decision(Action.FAIL, f"UNEXPECTED CONCLUSION {odd[0].job_conclusion!r} on {sha}: {odd[0].label()}; "
                        "no further run was dispatched.", Exit.UNEXPECTED_CONCLUSION, odd[0])
    return None


def decide(sha: str, runs: tuple[QualityRun, ...], *, dispatched: bool, baseline: frozenset[int],
           dispatch_only: bool = False) -> Decision:
    """The next step; ``runs`` are the SHA's quality-only runs, newest first.

    ``dispatch_only``: only the newest finished verdict is read, even while another run is still live,
    and a dispatch changes nothing about which runs are read (hstack#4861).
    """

    # Only a run this invocation's dispatch could have created may answer it, including a GREEN:
    # a baseline run is never re-read after the dispatch. Dispatch-only applies no such filter: after
    # the dispatch it reads every run of the SHA by the same selection as before it (newest finished
    # verdict, else a live run, else none), so a re-run baseline run counts like any other; a still
    # cancelled or skipped one is ignored by that selection anyway. Only the dispatch's own visibility
    # is read from the new runs.
    fresh = tuple(run for run in runs if run.run_id not in baseline)
    if dispatched and not dispatch_only:
        runs = fresh
    verdict = _verdict(sha, runs, dispatch_only=dispatch_only)
    if verdict is not None:
        return verdict
    if not dispatched:
        seen = ", ".join(run.label() for run in runs) or "none"
        return Decision(Action.DISPATCH, f"no quality verdict on {sha} (quality-only runs: {seen}); dispatching one")
    own = list(fresh)
    if not own:
        return Decision(Action.WAIT, f"quality-only run dispatched for {sha}; not visible yet")
    return Decision(Action.FAIL, f"DISPATCH NO VERDICT: the quality-only run for {sha} has no quality "
                    f"verdict: {own[0].label()}", Exit.DISPATCH_NO_VERDICT, own[0])


def settle_dispatch_only(sha: str, decision: Decision) -> Decision | None:
    """In ``--dispatch-only`` mode (hstack#4854), a WAIT on a run the listing SHOWS ends the check, green.

    The push-triggered tip dispatcher only has to make sure a verdict is coming; the board and
    the deploy read it later. A WAIT with no run (dispatched, not visible yet) is not settled:
    an accepted dispatch that never shows up must time out loudly, never pass. DONE and FAIL are
    already terminal, so a red still exits non-zero.

    A live RUN whose quality JOB already concluded red (hstack#4861) is a red, not a verdict on its
    way: the run is still finishing its other jobs, but the quality answer is in. It exits RED now,
    never 0, and nothing is dispatched (a red is never re-dispatched to launder a green).
    """

    if decision.action is not Action.WAIT or decision.run is None:
        return None
    run = decision.run
    if run.job_conclusion in RED_CONCLUSIONS:
        return _red(sha, run)
    return Decision(Action.DONE, f"dispatch-only: quality on {sha} is live, not waited on: {run.label()}", run=run)
