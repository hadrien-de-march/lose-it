#!/usr/bin/env python3
"""A remote test run that GitHub took in and never started: stopped after three minutes, and its tests asked for again.

Ported from the reference consumer's ``pytest_offload_unstarted.py`` (qtp-reference-2026-12/n85), where four test runs
of one hour read ``queued`` for good. Such a run holds no job, and GitHub refuses to cancel it ("Cannot cancel a
workflow run that is completed"). Its request waited the whole start deadline for a machine that nobody had been asked
for, and ended without a result.

A run that waits for a machine has its job, queued, so the number of jobs tells the two apart. It is read once a run
still reads ``queued`` NO_JOB_AFTER_SECONDS after its dispatch:

* no job: the run is cancelled. Once it is proven over (GitHub refuses the cancellation because it is, or it reads
  ``completed`` after an accepted one) the request gives its slot back, and a new request asks for the tests;
* a job: it waits for a machine, and the start deadline judges it as before;
* a number that cannot be read, or a cancellation that fails for another reason, proves nothing: the wait goes on.

Guard tests: tests/test_agent_pytest_unstarted.py
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass

from agent_pytest_github import QUEUED_STATES, RemoteRefusal, Result, say
from agent_pytest_wait import TRANSIENT_READ_ERRORS

#: UNVALIDATED (donor): how long a queued run may show no job. One that GitHub starts later had no job when it was
#: cancelled, so no machine worked for nothing.
NO_JOB_AFTER_SECONDS = 180
#: UNVALIDATED (donor): after an answer that proved nothing the run is asked again this much later.
ASK_AGAIN_SECONDS = 120
#: UNVALIDATED: how many requests may ask for the same tests; past it GitHub starts nothing, and the caller hears so.
REQUESTS = 3
#: GitHub's own words when the run that it lists as queued is over.
ALREADY_OVER = "is completed"


class NeverStarted(RemoteRefusal):
    """The run held no job when it was stopped, and is over: a new request may ask for its tests."""


def jobs_argv(repo: str, run_id: int) -> list[str]:
    """The read of how many jobs run ``run_id`` has."""
    return ["gh", "api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=1", "--jq", ".total_count"]


@dataclass
class JobWatch:
    """Told each status read of run ``run_id``, dispatched at ``since`` on the watch's clock (``Watch.told``); raises
    NeverStarted once the run is proven over. ``jobs`` and ``cancel`` send ONE request each. A run that started before
    GitHub took the cancellation is heard to its end too, and a result it still made is not used."""

    run_id: int
    jobs: Callable[[], str]
    cancel: Callable[[], None]
    since: float = 0.0
    ask_at: float = NO_JOB_AFTER_SECONDS
    cancelled: bool = False  # GitHub accepted the cancellation; the run is over once it reads ``completed``

    def __call__(self, status: str, now: float) -> None:
        waited = now - self.since
        if self.cancelled and status == "completed":
            raise self._over(waited)
        if status not in QUEUED_STATES:
            self.ask_at = math.inf  # it started: between two of its jobs it may read ``queued`` again
        if self.cancelled or status != "queued" or waited < self.ask_at:
            return
        self.ask_at = waited + ASK_AGAIN_SECONDS
        jobs = self._number()
        if jobs:
            self.ask_at = math.inf  # it waits for a machine: the start deadline judges it
        elif jobs == 0:
            self._stop(waited)

    def _number(self) -> int | None:
        try:
            jobs = json.loads(self.jobs())
        except TRANSIENT_READ_ERRORS as exc:
            say(f"run {self.run_id}'s jobs could not be read ({exc}); the wait goes on")
            return None
        if type(jobs) is not int or jobs < 0:
            say(f"run {self.run_id}'s number of jobs reads {jobs!r}; the wait goes on")
            return None
        return jobs

    def _stop(self, waited: float) -> None:
        try:
            self.cancel()
        except RemoteRefusal as exc:
            if ALREADY_OVER not in str(exc):
                say(f"run {self.run_id} has no job {waited:.0f} s after its dispatch, but {exc}; the wait goes on")
                return
            raise self._over(waited) from exc
        self.cancelled = True
        say(f"run {self.run_id} has no job {waited:.0f} s after its dispatch: cancelled; waiting until it reads "
            "completed")

    def _over(self, waited: float) -> NeverStarted:
        return NeverStarted(f"GitHub never started run {self.run_id}: no job, and over {waited:.0f} s after its "
                            "dispatch")


def until_started(request: Callable[[], Result]) -> Result:
    """``request``'s answer, asked again for each run that GitHub never started, REQUESTS in all at most. Each is a
    whole request of its own, with its own id, tag and slot: no run of an earlier one can be taken for its run, and
    nobody can take its slot for one whose run is over. The last one's refusal stands."""
    for turn in range(2, REQUESTS + 1):
        try:
            return request()
        except NeverStarted as lost:
            say(f"{lost}; asking again as a new request, {turn} of {REQUESTS}")
    return request()
