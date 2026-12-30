#!/usr/bin/env python3
"""The wait of ``gated-pytest.sh --remote`` for a dispatched run: which deadline judges it, and what may cancel it.

Ported from the reference consumer's ``pytest_offload_wait.py`` and ``recover_run`` (qtp-reference-2026-12/n2):

* the start deadline counts from the DISPATCH, never from the request: a request that got its slot late used to keep
  only the rest of one bound, and its run was cancelled as a machine picked it up. The finish deadline counts from the
  first read that found the run out of the queue, so a run picked up late keeps its whole execution time;
* a status that cannot be read never cancels a run: unreadable is not "queued". It is read again until the deadline,
  whatever the number of failures; if the final read fails too, the route gives no result and leaves the run alone;
* no read is sent at or past a deadline except the ONE final read, never retried, that judges the run there; a read
  that RETURNS at or past the deadline is not used;
* a poll may be answered by the listing this machine's requests share (``Watch.within``, qtp-reference-2026-12/n39);
  the final read never is;
* a dispatch GitHub accepted without naming its run has one: it is looked up by request id (``recover_run``) before
  the route gives up, and that dispatch is never sent again. A lost one is ``agent_pytest_start``'s.

Guard tests: tests/test_agent_pytest_wait.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from agent_pytest_github import QUEUED_STATES, CommandFailed, RemoteRefusal, say
from agent_pytest_slots import Lane, Owner, request_runs, runs_in

#: PROVENANCE (reference consumer, 2026-11-26): eight runs polling every 15 s drew ~2,000 calls/h; a run lasts
#: 3-10 min, so 45 s adds ~22 s mean latency. A queued run is read every 30 s.
RUN_POLL_SECONDS = 45
QUEUED_POLL_SECONDS = 30
#: PROVENANCE (reference consumer, run 45376755244): a fresh run id can read not-found; it is retried after 15 s.
STATE_RETRY_SECONDS = 15
#: PROVENANCE (reference consumer, run 51118188302, 2026-12-22): four reads in a row timed out on a loaded host and a
#: RUNNING run was cancelled. No number of misses cancels: this many are retried after STATE_RETRY_SECONDS, the later
#: ones after QUEUED_POLL_SECONDS, so an exhausted quota is not hammered.
QUICK_STATE_RETRIES = 3
#: UNVALIDATED (donor): how long, and how often, the run of a dispatch whose answer named none is looked up.
DISCOVERY_SECONDS = 60
DISCOVERY_POLL_SECONDS = 15
#: What a state read may raise and still be retried: an unparsable answer, a run started before GitHub rendered its
#: title, or the ``gh`` call itself failing (a fresh run id read as not-found, a network error: hstack#6156). An
#: identity refusal (another run, another title) is not.
TRANSIENT_READ_ERRORS = (ValueError, KeyError, CommandFailed)


class RunCancelled(RemoteRefusal):
    """The run passed a deadline and GitHub accepted its cancellation: no result."""


@dataclass(frozen=True)
class Watch:
    """One dispatched run: ``read`` sends ONE status request, ``cancel`` asks GitHub to cancel the run, and ``since`` is
    the clock time the current deadline counts from: the dispatch, then the first read out of the queue. ``within`` is
    a poll given the seconds left: it may answer from the machine's shared listing, and sends nothing past them.
    ``told`` hears each status read, with the clock's time (``agent_pytest_unstarted.JobWatch``)."""

    read: Callable[[], str]
    cancel: Callable[[], None]
    sleep: Callable[[float], None]
    clock: Callable[[], float]
    since: float
    start_deadline: float
    finish_deadline: float
    within: Callable[[float], str] | None = None
    told: Callable[[str, float], None] | None = None

    def left(self, deadline: float) -> float:
        return deadline - (self.clock() - self.since)

    def tell(self, status: str | None) -> str | None:
        if status is not None and self.told is not None:
            self.told(status, self.clock())
        return status

    def pause(self, cadence: float, deadline: float) -> None:
        """Sleep one cadence, never past ``deadline``: the clock is read here, after the status read whose own time is
        spent, and a fractional rest is not rounded up (hstack#5796, #6294). Nothing left: no sleep."""
        left = self.left(deadline)
        if left > 0:
            self.sleep(min(cadence, left))


def read_status(watch: Watch, deadline: float) -> str | None:
    """The run's status, read again after every failure; None once ``deadline`` arrived first, for the caller's ONE
    final read to judge."""
    misses = 0
    while True:
        try:
            status = watch.within(watch.left(deadline)) if watch.within else watch.read()
        except TRANSIENT_READ_ERRORS as exc:
            misses += 1
            say(f"WARNING: reading the run's state failed (miss {misses} in a row; the run is not cancelled, only read "
                f"again until its deadline): {exc}")
            watch.pause(STATE_RETRY_SECONDS if misses <= QUICK_STATE_RETRIES else QUEUED_POLL_SECONDS, deadline)
            if watch.left(deadline) > 0:
                continue
            return None
        return status if watch.left(deadline) > 0 else None


def judge_at_deadline(watch: Watch, why: str, still: Callable[[str], bool]) -> str:
    """ONE final read at an expired deadline, never the shared listing's: a run that moved on proceeds; one that cannot
    be read is left alone and one that did not move is cancelled, both with a refusal."""
    try:
        status = watch.read()
    except TRANSIENT_READ_ERRORS as exc:
        raise RemoteRefusal(f"{why}, as far as could be read: the final status read failed ({exc}). Unreadable is not "
                            "queued, so the run was NOT cancelled: it may be running, and its result is not "
                            "collected") from exc
    if not still(status):
        return status
    try:
        watch.cancel()
    except RemoteRefusal as exc:
        raise RemoteRefusal(f"{why} (last read: {status}); cancellation could not be confirmed, the run may still "
                            f"be live: {exc}; no result") from exc
    raise RunCancelled(f"{why} (last read: {status}); cancellation was requested (the run may still be "
                       "finishing), no result")


def wait_started(watch: Watch) -> str:
    """The run's first status out of the queue, under the start deadline counted from ``watch.since``: the moment before
    the dispatch was sent, so a slow answer and its recovery are charged to it. Nothing left: the final read judges."""
    limit = watch.start_deadline
    status = watch.tell(read_status(watch, limit)) if watch.left(limit) > 0 else None
    while status is None or status in QUEUED_STATES:
        if status is not None:
            watch.pause(QUEUED_POLL_SECONDS, limit)
        if watch.left(limit) <= 0:
            final = judge_at_deadline(watch, f"no runner started the run within {limit:.0f} s of its dispatch",
                                      lambda now: now in QUEUED_STATES)
            watch.tell(final)
            return final
        status = watch.tell(read_status(watch, limit))
    return status


def wait_running(watch: Watch) -> None:
    """Poll a started run until it completes, under the finish deadline counted from ``watch.since``."""
    limit = watch.finish_deadline
    status: str | None = None
    while status != "completed":
        watch.pause(RUN_POLL_SECONDS, limit)
        if watch.left(limit) <= 0:
            watch.tell(judge_at_deadline(watch, f"the run did not finish within {limit:.0f} s of its start",
                                         lambda now: now != "completed"))
            return
        status = watch.tell(read_status(watch, limit))


def wait_run(watch: Watch) -> None:
    """Return once the run reads ``completed``; raise RemoteRefusal when a deadline passes (``judge_at_deadline``) or
    the answer is another run's."""
    if wait_started(watch) != "completed":
        wait_running(replace(watch, since=watch.clock()))


def recover_run(lane: Lane, owner: Owner, missing: RemoteRefusal, sleep: Callable[[float], None],
                clock: Callable[[], float]) -> int:
    """The run of a dispatch whose answer named none (``missing``), looked up by request id for DISCOVERY_SECONDS;
    raises ``missing``, with the lookup's own failure when there is one, when it never shows."""
    began = clock()
    while True:
        failure = "no run of this request showed"
        mine: list[dict[str, object]] = []
        try:
            mine = request_runs(runs_in(lane, *owner.window(), owner.request_id), owner.request_id)
        except (RemoteRefusal, ValueError, KeyError, TypeError) as exc:
            failure = f"its lookup by request id failed too: {exc}"
            say(f"WARNING: looking up the run of request {owner.request_id} in {lane.repo}: {failure}")
        if mine:
            say(f"{missing}; found run {mine[0]['id']} by its request id instead")
            return int(str(mine[0]["id"]))
        left = DISCOVERY_SECONDS - (clock() - began)
        if left <= 0:
            raise RemoteRefusal(f"{missing}; {failure} within {DISCOVERY_SECONDS} s") from missing
        sleep(min(DISCOVERY_POLL_SECONDS, left))
