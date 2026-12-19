#!/usr/bin/env python3
"""``gated-pytest.sh --remote <pytest args>``: test this EXACT commit on a CI runner, never on this host.

OPERATOR ORDER 2026-11-24: "use the bloody VPSs for the CI run", "not the mac". Ported from the reference
consumer's ``gated-pytest.sh --remote`` route (``pytest_offload.py``, ``pytest_offload_remote.py``,
``pytest_offload_wait.py``; loseit-reference-2026-12/b8a). Unlike ``scripts/remote-tests.sh``-style routes that
dispatch whole shards on a pushed branch, it runs the given argv alone and pushes no branch:

1. the argv is read without running pytest (``agent_pytest_argv``): what only this machine can honour is refused,
   and every test path is made repository-relative;
2. the tracked tree must equal HEAD and every named path must be committed in it: the run tests a commit;
3. HEAD is pushed as the scratch tag ``agent-pytest/<sha7>-<nonce>``; the request then waits, in FIFO order, for
   one of the repository's ``--max-concurrent`` reservation slots (``agent_pytest_slots``, ``agent_pytest_queue``;
   N is ``agent_pytest.max_concurrent`` in ``.hstack.yaml``, rendered into ``gated-pytest.sh``), and the default
   branch's ``.github/workflows/agent-pytest.yml`` is dispatched with the SHA, the nonce and the argv;
4. the run is read through GraphQL until it completes: still queued at the start deadline (which the slot wait is
   charged to: no slot free by then exits 75 naming who holds them), or not finished at the finish deadline, it is
   cancelled (after ONE final read) and the command exits 75;
5. the result is read from the run's artifact, which must name this SHA and match the seal the run's trusted
   recorder job printed on its own check run (hstack#6124); the scratch tag is deleted on every path, and the slot
   is given back once the run read ``completed`` (or when nothing was dispatched).

Exit status: pytest's own status from the runner (0-5); 75 when the route refused or could not prove a result
(nothing to trust: retry later); 76 when the result is GREEN but the scratch tag or the slot could not be removed
(the tests passed: do not retry); 2 for a usage error.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_pytest_argv import ArgvRefused, to_repo_relative  # noqa: E402
from agent_pytest_github import (  # noqa: E402
    QUEUED_STATES,
    TAG_PREFIX,
    CommandFailed,
    RemoteRefusal,
    Result,
    Runner,
    cancel,
    checked,
    collect,
    delete_tag,
    dispatch,
    gh_repo,
    push_tag,
    run_cmd,
    run_status_of,
    say,
    state_argv,
)
from agent_pytest_queue import Wait, await_slot, give_back  # noqa: E402
from agent_pytest_slots import (  # noqa: E402
    DEFAULT_MAX_CONCURRENT,
    DISPATCH_CUTOFF_SECONDS,
    Lane,
    Owner,
    iso,
    make_owner,
)

EXIT_REFUSED = 75
EXIT_RESULT_OK_CLEANUP_FAILED = 76
EXIT_USAGE = 2
#: PROVENANCE (reference consumer, 2026-11-24): a queued job lets a CI scaler buy a box past its free-first grace
#: (~2 min) and boot it (~3 min); 15 min covers grace, create and one slow-box retry.
START_DEADLINE_SECONDS = DISPATCH_CUTOFF_SECONDS
#: The workflow's default ``timeout-minutes: 30``, plus setup and the artifact upload.
FINISH_DEADLINE_SECONDS = 40 * 60
#: PROVENANCE (reference consumer, 2026-11-26): eight runs polling every 15 s drew ~2,000 calls/h; a run lasts
#: 3-10 min, so 45 s adds ~22 s mean latency. A queued run is read every 30 s.
RUN_POLL_SECONDS = 45
QUEUED_POLL_SECONDS = 30
#: PROVENANCE (reference consumer, run 45376755244): a fresh run id can read not-found; it is retried after 15 s,
#: and this many consecutive unreadable reads cancel the run.
STATE_RETRY_SECONDS = 15
MAX_STATE_MISSES = 4
#: What a state read may raise and still be retried: an unparsable answer, or the ``gh`` call itself failing (a fresh
#: run id read as not-found, a network error: hstack#6156). An identity refusal (another run, another title) is not.
TRANSIENT_READ_ERRORS = (ValueError, KeyError, CommandFailed)


@dataclass
class Watch:
    """One dispatched run being waited on: how to read and cancel it, and the clock that judges it."""

    read: Callable[[], str]
    cancel: Callable[[], None]
    sleep: Callable[[float], None]
    clock: Callable[[], float]
    started: float
    start_deadline: float
    finish_deadline: float
    dispatch_offset: float = 0.0  # seconds from `started` to the dispatch: the finish window counts from there

    def sleep_limit(self, queued: bool) -> float:
        """The elapsed time no sleep may cross: the finish deadline, and for a queued run the start deadline too."""
        finish_limit = self.dispatch_offset + self.finish_deadline
        return min(self.start_deadline, finish_limit) if queued else finish_limit


def _final(watch: Watch, why: str, still: Callable[[str], bool]) -> str:
    """ONE final read at an expired deadline: a run that moved on proceeds; one that did not is cancelled."""
    try:
        status = watch.read()
    except TRANSIENT_READ_ERRORS as exc:
        status = f"unreadable ({exc})"  # never a state: only a read that succeeded can show the run moved on
    else:
        if status == "completed" or not still(status):
            return status
    try:
        watch.cancel()
    except RemoteRefusal as exc:
        raise RemoteRefusal(f"{why} (last read: {status}); cancellation could not be confirmed, the run may still "
                            f"be live: {exc}; no result") from exc
    raise RemoteRefusal(f"{why} (last read: {status}); cancellation was requested (the run may still be "
                        "finishing), no result")


def wait_run(watch: Watch) -> None:
    """Return once the run reads ``completed``; raise RemoteRefusal (after cancelling) when a deadline passes."""
    misses = 0
    while True:
        elapsed = watch.clock() - watch.started
        try:
            status = watch.read()
            misses = 0
        except TRANSIENT_READ_ERRORS as exc:
            misses += 1
            say(f"WARNING: reading the run's state failed (miss {misses} of {MAX_STATE_MISSES} in a row): {exc}")
            if misses >= MAX_STATE_MISSES:  # _final returns only for a run that completed after all
                _final(watch, f"the run's state was unreadable {misses} times in a row: {exc}", lambda _s: True)
                return
            status, pause = "", STATE_RETRY_SECONDS
        if status == "completed":
            return
        queued = status in QUEUED_STATES
        if queued and elapsed >= watch.start_deadline:
            status = _final(watch, f"no runner started the run within {watch.start_deadline:.0f} s",
                            lambda s: s in QUEUED_STATES)
        elif elapsed - watch.dispatch_offset >= watch.finish_deadline:
            status = _final(watch, f"the run did not finish within {watch.finish_deadline:.0f} s",
                            lambda s: s != "completed")
        if status == "completed":
            return
        if status:
            pause = QUEUED_POLL_SECONDS if queued else RUN_POLL_SECONDS
        limit = watch.sleep_limit(queued)
        watch.sleep(max(1.0, min(pause, limit - elapsed)))


def require_exact_head(run: Runner, root: Path, paths: list[str]) -> str:
    """HEAD's SHA, after proving the tracked tree is HEAD and every named path is committed in it."""
    dirty = checked(run, ["git", "status", "--porcelain", "--untracked-files=no"], root, "reading the tree")
    if dirty.strip():
        first = ", ".join(line[3:] for line in dirty.splitlines()[:5])
        raise RemoteRefusal(f"the tree has uncommitted changes ({first}); the remote run tests a commit: commit them")
    for path in paths:
        if path != ".":
            checked(run, ["git", "cat-file", "-e", f"HEAD:{path}"], root, f"{path} is not in HEAD (untracked?)")
    return checked(run, ["git", "rev-parse", "--verify", "HEAD"], root, "reading HEAD").strip()


@dataclass(frozen=True)
class Clock:
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    start_deadline: float = START_DEADLINE_SECONDS
    finish_deadline: float = FINISH_DEADLINE_SECONDS
    wall: Callable[[], float] = time.time
    max_concurrent: int = DEFAULT_MAX_CONCURRENT


def dispatch_and_collect(run: Runner, root: Path, sha: str, argv: list[str], clock: Clock) -> tuple[Result, list[str]]:
    """Push the tag, hold a slot, dispatch, wait and collect; the result and what the cleanup could not remove."""
    repo, ref = gh_repo(run, root)
    request_id = secrets.token_hex(6)
    tag = f"{TAG_PREFIX}/{sha[:7]}-{request_id}"
    try:
        push_tag(run, root, sha, tag)
        # The deadlines time the RUN, so they start once the tag is up: a push that queued behind the host's other
        # scratch pushes must not spend the run's start deadline (scratch-push-queue-and-verdict-cache).
        started = clock.monotonic()
        lane = Lane(run, root, repo, clock.wall, clock.max_concurrent)
        result, unreleased = reserved_run(lane, ref, make_owner(lane, request_id, sha), argv, clock, started)
        require_tested_head(result, sha)
    finally:
        leftovers = delete_tag(run, root, tag)
        for leftover in leftovers:
            say(f"ERROR: scratch tag cleanup failed: {leftover}")
    return result, leftovers + unreleased


def require_tested_head(result: Result, head: str) -> None:
    """A result counts only for the commit its requester asked about: the SHA the run tested must be the
    requester's head, or the route refuses with a line naming both and never reports it (hstack#6722: a shared slot
    once reported another request's 8 failures as this one's)."""
    if result.sha != head:
        raise RemoteRefusal(f"SHA MISMATCH: the run tested {result.sha or '(nothing)'}, but this request's head is "
                            f"{head}; its result ({result.summary}, pytest exit {result.rc}) is NOT this commit's and "
                            "is not reported")


def reserved_run(lane: Lane, ref: str, owner: Owner, argv: list[str], clock: Clock,
                 started: float) -> tuple[Result, list[str]]:
    """Wait for a slot, then dispatch and watch the run under it; the slot is given back once the run read
    ``completed`` or when nothing went out. Returns the result and the slot's release failure, if any."""
    def left() -> float:
        return clock.start_deadline - (clock.monotonic() - started)

    held = await_slot(lane, owner, Wait(left, clock.sleep, clock.start_deadline))
    try:
        if left() <= 0 or lane.wall() >= owner.dispatch_cutoff():
            raise RemoteRefusal(f"the {clock.start_deadline:.0f} s start deadline or the slot's dispatch cutoff "
                                f"{iso(owner.dispatch_cutoff())} passed before the dispatch; not dispatched")
        # Watch's clock started before the slot wait: add that wait so the finish window counts from the dispatch.
        dispatch_offset = clock.monotonic() - started
        held.sent = True
        sha, request_id = owner.sha, owner.request_id
        run_id = dispatch(lane.run, lane.root, lane.repo, ref,
                          {"sha": sha, "request_id": request_id, "pytest_args": json.dumps(argv)})
        say(f"testing {sha} remotely: https://github.com/{lane.repo}/actions/runs/{run_id} (argv {argv})")
        wait_run(Watch(read=lambda: run_status_of(checked(lane.run, state_argv(lane.repo, run_id), lane.root,
                                                          f"reading run {run_id}"), run_id, request_id, sha),
                       cancel=lambda: cancel(lane.run, lane.root, lane.repo, run_id), sleep=clock.sleep,
                       clock=clock.monotonic, started=started, start_deadline=clock.start_deadline,
                       finish_deadline=clock.finish_deadline, dispatch_offset=dispatch_offset))
        held.terminal = True
        result = collect(lane.run, lane.root, lane.repo, run_id, request_id, sha)
    finally:
        unreleased = give_back(lane, held)
    return result, [unreleased] if unreleased else []


def run_remote(args: list[str], cwd: Path, run: Runner = run_cmd, clock: Clock | None = None) -> int:
    """The whole route; returns its exit status (module docstring)."""
    try:
        root = Path(checked(run, ["git", "rev-parse", "--show-toplevel"], cwd, "finding the repository").strip())
        argv, paths = to_repo_relative(args, cwd, root)
        sha = require_exact_head(run, root, paths)
        result, leftovers = dispatch_and_collect(run, root, sha, argv, clock or Clock())
    except (RemoteRefusal, ArgvRefused) as exc:
        say(f"REFUSED (exit {EXIT_REFUSED}): {exc}. NO result for this run; retry later.")
        return EXIT_REFUSED
    sys.stderr.write(result.tail)
    say(f"RESULT for {result.sha} (the requested head: tested SHA verified equal) on runner {result.runner}: "
        f"{result.summary} (pytest exit {result.rc})")
    if leftovers and result.rc == 0:
        say(f"ERROR (exit {EXIT_RESULT_OK_CLEANUP_FAILED}): the tests passed, but the scratch tag or the slot was not "
            "removed")
        return EXIT_RESULT_OK_CLEANUP_FAILED
    return result.rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0], allow_abbrev=False)
    parser.add_argument("--start-deadline-seconds", type=float, default=START_DEADLINE_SECONDS)
    parser.add_argument("--finish-deadline-seconds", type=float, default=FINISH_DEADLINE_SECONDS)
    parser.add_argument("--max-concurrent", type=int, default=DEFAULT_MAX_CONCURRENT)
    known, rest = parser.parse_known_args(argv)
    args = rest[1:] if rest[:1] == ["--"] else rest
    if not args or min(known.start_deadline_seconds, known.finish_deadline_seconds, known.max_concurrent) <= 0:
        say("usage: agent_pytest_remote.py [--start-deadline-seconds S] [--finish-deadline-seconds S] "
            "[--max-concurrent N] -- <pytest args>")
        return EXIT_USAGE
    clock = Clock(start_deadline=known.start_deadline_seconds, finish_deadline=known.finish_deadline_seconds,
                  max_concurrent=known.max_concurrent)
    return run_remote(args, Path.cwd(), run_cmd, clock)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
