#!/usr/bin/env python3
"""``gated-pytest.sh --remote <pytest args>``: test this EXACT commit on a CI runner, never on this host.

OPERATOR ORDER 2026-11-24: CI and test runs belong on the VPS runners, never on the Mac. Ported from the reference
consumer's ``gated-pytest.sh --remote`` route (``pytest_offload.py``, ``pytest_offload_remote.py``,
``pytest_offload_wait.py``; qtp-reference-2026-12/b8a). Unlike ``scripts/remote-tests.sh``-style routes that
dispatch whole shards on a pushed branch, it runs the given argv alone and pushes no branch:

1. the argv is read without running pytest (``agent_pytest_argv``): what only this machine can honour is refused,
   and every test path is made repository-relative. Frontend test files leave the argv for the workflow's own
   ``frontend_tests`` input (``agent_pytest.frontend``); a workflow without that input refuses the dispatch;
2. the tracked tree must equal HEAD and every named path must be committed in it: the run tests a commit;
3. HEAD is pushed as the scratch tag ``agent-pytest/<sha7>-<nonce>``; the request then waits, in this machine's line
   (``agent_pytest_line``) and at its turn there in the repository's queue (``agent_pytest_queue``), for
   one of the repository's ``--max-concurrent`` reservation slots (``agent_pytest_slots``;
   N is ``agent_pytest.max_concurrent`` in ``.hstack.yaml``, rendered into ``gated-pytest.sh``), and the default
   branch's ``.github/workflows/agent-pytest.yml`` is dispatched with the SHA, the nonce and the argv;
   No slot free within SLOT_WAIT_SECONDS of the tag push exits 75, naming who holds them;
   a dispatch or a tag push that got no answer is settled by ``agent_pytest_start``;
4. the run is read until it completes (``agent_pytest_wait``), mostly from the listing this machine's requests share
   (``agent_pytest_shared_runs``): still queued at the start deadline,
   counted from the DISPATCH, or not finished at the finish deadline, counted from its start, it is cancelled (after
   ONE final read) and the command exits 75. A status that cannot be read never cancels the run;
5. the result is read from the run's artifact, which must name this SHA and match the seal the run's trusted
   recorder job printed on its own check run (hstack#6124); the scratch tag is deleted unless the run may still be
   alive, and the slot is given back once the run read ``completed`` (or when nothing was dispatched);
6. a green result is recorded on this host, and any other drops its commit's records (``agent_pytest_green``), so the
   pre-push guard set does not run the same files again at that commit;
7. after the result is printed, the tags leaked by requests that died are swept (``agent_pytest_sweep``), at most once
   an hour per host, unless ``--no-sweep`` (``agent_pytest.sweep_scratch_tags: false``).

PREREQUISITE: the default branch's ``agent-pytest.yml`` must be the synced one, with its separate recorder job
(``agent_pytest_record.RECORDER_JOB``). An older or repository-owned workflow whose tested job is its only job seals
nothing, so every run of it is refused after it ran; a repository with its own workflow keeps its own client.

Exit status: pytest's own status from the runner (0-5); 75 when the route refused or could not prove a result
(nothing to trust: retry later); 78 when the run was stopped at its time limit, which the same request would meet
again (75 in a push, which reads that code alone as "no result"); 76 when the result is GREEN but the scratch tag or
the slot could not be removed (the tests passed: do not retry); 2 for a usage error.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent_pytest_line as waiting
from agent_pytest_argv import ArgvRefused, refuse_namesakes, split_frontend, to_repo_relative
from agent_pytest_github import (
    KNOWN_STATES,
    QUEUED_STATES,
    TAG_PREFIX,
    CommandFailed,
    RemoteRefusal,
    Result,
    Runner,
    cancel,
    checked,
    collect,
    gh_repo,
    run_cmd,
    run_status_of,
    say,
    seal_argv,
    state_argv,
)
from agent_pytest_green import settle
from agent_pytest_queue import Wait, await_slot, give_back, until_deadline
from agent_pytest_record import RECORDER_JOB
from agent_pytest_result_wait import PatientRunner
from agent_pytest_result_wait import Wait as ResultWait
from agent_pytest_shared_runs import shared_runs
from agent_pytest_slots import (
    DEFAULT_MAX_CONCURRENT,
    DISPATCH_CUTOFF_SECONDS,
    CappedRunner,
    Lane,
    NoSlotInTime,
    Owner,
    Reservation,
    delete_tag,
    iso,
    make_owner,
)
from agent_pytest_start import Timing, dispatch, push_tag, start_run
from agent_pytest_sweep import sweep_after_request
from agent_pytest_unstarted import JobWatch, NeverStarted, jobs_argv, until_started
from agent_pytest_wait import RunCancelled, Watch, wait_run

EXIT_REFUSED = 75
EXIT_RESULT_OK_CLEANUP_FAILED = 76
EXIT_CUT = 78
EXIT_USAGE = 2
#: GitHub's own words on a job it stopped at its ``timeout-minutes``: an annotation of that job.
CUT_WORDS = "exceeded the maximum execution time"
#: PROVENANCE (reference consumer, 2026-11-24): a queued job lets a CI scaler buy a box past its free-first grace
#: (~2 min) and boot it (~3 min); 15 min covers grace, create and one slow-box retry.
#: Counted from the dispatch. ``agent_pytest.start_deadline_minutes`` in ``.hstack.yaml`` sets it.
START_DEADLINE_SECONDS = 900
#: How long after its tag push a request may wait for a slot. Never above the dispatch cutoff: an acquirer frees the
#: slot of a request past it.
SLOT_WAIT_SECONDS = DISPATCH_CUTOFF_SECONDS
#: The workflow's default ``timeout-minutes: 30``, plus setup and the artifact upload.
FINISH_DEADLINE_SECONDS = 40 * 60
#: The title of the error annotation the tested job writes when it refuses to run beside its own recorder
#: (templates/ci/workflows/agent-pytest.yml.j2, hstack#6139 section #6157). Only a diagnostic, never a result.
OVERLAP_TITLE = "agent-pytest recorder overlap"
OVERLAP_KNOB = "agent_pytest.recorder_runner_labels"
#: The tested job's name in templates/ci/workflows/agent-pytest.yml.j2: only its annotation is read.
TESTED_JOB = "agent pytest (tested commit)"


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
    slot_wait: float = SLOT_WAIT_SECONDS
    #: Wait in this machine's line (``agent_pytest.waiting_line``), before its ordinary requests when a push waits.
    line: bool = True
    prepush: bool = False


def dispatch_and_collect(run: CappedRunner, root: Path, sha: str, argv: list[str], clock: Clock,
                         frontend: tuple[str, ...] = ()) -> tuple[Result, list[str]]:
    """The tests' result and what the cleanup could not remove: one request (``_request``), and a new one for each run
    that GitHub never started (``agent_pytest_unstarted``). What any of them left behind counts."""
    left: list[str] = []
    return until_started(lambda: _request(run, root, sha, argv, clock, frontend, left)), left


def _request(run: CappedRunner, root: Path, sha: str, argv: list[str], clock: Clock,
             frontend: tuple[str, ...], left: list[str]) -> Result:
    """Push the tag, hold a slot, dispatch, wait and collect. ``left`` gets what the cleanup could not remove. The
    tag stays on GitHub only while a run may still need it (``Reservation.run_needs_tag``); the sweep removes it later.
    Only pytest's ``argv`` is recorded as green, so a push never reuses a run for a ``frontend`` file."""
    repo, ref = gh_repo(run, root)
    request_id = secrets.token_hex(6)
    tag = f"{TAG_PREFIX}/{sha[:7]}-{request_id}"
    held: Reservation | None = None
    tests = {"pytest_args": json.dumps(argv)}
    if frontend:
        tests["frontend_tests"] = json.dumps(frontend)
    try:
        push_tag(run, root, sha, tag)
        # The slot wait starts once the tag is up: a push that queued behind the host's other scratch pushes must not
        # spend it (scratch-push-queue-and-verdict-cache).
        started = clock.monotonic()
        lane = Lane(run, root, repo, clock.wall, clock.max_concurrent)
        files = [*to_repo_relative(argv, root, root)[1], *frontend]
        held = hold_slot(lane, request_id, sha, files, clock, started)
        result = reserved_run(lane, ref, held, tests, clock, started, left)
        require_tested_head(result, sha)
    finally:
        needed = held is not None and held.run_needs_tag
        leftovers = delete_tag(run, root, tag, on_github=not needed)
        if needed:
            say(f"the scratch tag {tag} stays on GitHub: a run that may still be alive needs it "
                "(scripts/agent_pytest_sweep.py deletes it once no run does)")
        for leftover in leftovers:
            say(f"ERROR: scratch tag cleanup failed: {leftover}")
        left.extend(leftovers)
    settle(run, root, repo, argv, result, clock.wall())
    return result


class RunCut(RemoteRefusal):
    """GitHub stopped the tested job at its time limit: no result, and the same files in one request get none either."""


def _named_cause(lane: Lane, run_id: int) -> RemoteRefusal | None:
    """Why run ``run_id``'s TESTED job gave no result, where its own annotations say so: it refused to run beside its
    recorder (and no recorder job succeeded), or it was stopped at its time limit. ``None`` otherwise; a lookup that
    fails says why (the run, the lookup, the error) and is ``None`` too, so the first failure stands."""
    try:
        answer = json.loads(checked(lane.run, seal_argv(lane.repo, run_id), lane.root, f"reading run {run_id}"))
        jobs = answer["data"]["resource"]["checkSuite"]["checkRuns"]["nodes"]
        notes = [note for job in jobs if job.get("name") == TESTED_JOB for note in job["annotations"]["nodes"]]
    except (RemoteRefusal, ValueError, KeyError, TypeError, AttributeError) as exc:
        say(f"WARNING: run {run_id}: reading its jobs' annotations to diagnose the missing artifact failed: {exc}")
        return None
    recorded = any(job.get("name") == RECORDER_JOB and job.get("conclusion") == "SUCCESS" for job in jobs)
    if not recorded and any(note.get("title") == OVERLAP_TITLE for note in notes):
        return RemoteRefusal(f"run {run_id} tested nothing: its tested job refused to share a runner class with the "
                             f"recorder job; set `{OVERLAP_KNOB}` in .hstack.yaml to a runner class of the recorder's "
                             "own and sync (a retry before that refuses the same way)")
    cut = [said for note in notes if CUT_WORDS in (said := str(note.get("message") or ""))]
    return RunCut(f"run {run_id} was stopped at its time limit, `agent_pytest.timeout_minutes` in .hstack.yaml "
                  f"({cut[0].strip()})") if cut else None


def _collect(lane: Lane, run_id: int, request_id: str, sha: str, clock: Clock) -> Result:
    """``collect``, waiting for GitHub's call limit except in a push. A download that fails, or an artifact without
    pytest's status, is refused with the cause the tested job's own annotations name, when they name one
    (hstack#6139 section #6157)."""
    patient = PatientRunner(lane.run, run_id, ResultWait(clock.sleep, clock.monotonic, clock.wall, not clock.prepush))
    try:
        return collect(patient, lane.root, lane.repo, run_id, request_id, sha)
    except RemoteRefusal as exc:
        unexplained = isinstance(exc, CommandFailed) or isinstance(exc.__cause__, FileNotFoundError)
        if unexplained and (cause := _named_cause(lane, run_id)):
            raise cause from exc
        raise


def require_tested_head(result: Result, head: str) -> None:
    """A result counts only for the commit its requester asked about: the SHA the run tested must be the
    requester's head, or the route refuses with a line naming both and never reports it (hstack#6722: a shared slot
    once reported another request's 8 failures as this one's)."""
    if result.sha != head:
        raise RemoteRefusal(f"SHA MISMATCH: the run tested {result.sha or '(nothing)'}, but this request's head is "
                            f"{head}; its result ({result.summary}, pytest exit {result.rc}) is NOT this commit's and "
                            "is not reported")


def _watch(lane: Lane, owner: Owner, run_id: int, clock: Clock, since: float) -> Watch:
    """The dispatched run as ``wait_run`` watches it: polled through the machine's shared listing unless that is off,
    judged at a deadline by its own read. Every answer is proven to be this request's run."""
    def ask() -> str:
        return checked(lane.run, state_argv(lane.repo, run_id), lane.root, f"reading run {run_id}")

    def status(answer: str) -> str:
        # A dead run never gets its own title. Once cancelled, no result of it is collected, only its end is heard.
        return run_status_of(answer, run_id, owner.request_id, owner.sha,
                             KNOWN_STATES if jobs.cancelled else QUEUED_STATES)

    def stop() -> None:
        cancel(lane.run, lane.root, lane.repo, run_id)

    shared = shared_runs(lane.run, lane.root, lane.repo, clock.sleep, clock.monotonic)
    jobs = JobWatch(run_id, lambda: checked(lane.run, jobs_argv(lane.repo, run_id), lane.root,
                                            f"reading run {run_id}'s jobs"), stop, since)
    return Watch(read=lambda: status(ask()), cancel=stop, told=jobs,
                 sleep=clock.sleep, clock=clock.monotonic, since=since, start_deadline=clock.start_deadline,
                 finish_deadline=clock.finish_deadline,
                 within=None if shared is None else lambda left: status(shared.state(run_id, left, ask)))


def _timing(lane: Lane, owner: Owner, clock: Clock, started: float) -> Timing:
    """The clocks of a start, and why it may no longer dispatch: past the slot wait counted from ``started``, or past
    the time from which a reclaimer counts this request as silent."""
    def too_late() -> str:
        spent = clock.monotonic() - started >= clock.slot_wait or lane.wall() >= owner.dispatch_cutoff()
        return (f"the {clock.slot_wait:.0f} s slot wait or the slot's dispatch cutoff {iso(owner.dispatch_cutoff())} "
                "passed") if spent else ""

    return Timing(clock.sleep, clock.monotonic, too_late)


def _owner_in_time(lane: Lane, wait: Wait, request_id: str, sha: str) -> Owner:
    """The owner object of a request at its turn, asked for no longer than its slot wait still runs. Cut short by that
    wait it is a request without a slot, which keeps its place; a failure with time left stays that failure."""
    try:
        return make_owner(until_deadline(lane, wait.left), request_id, sha)
    except CommandFailed as exc:
        if wait.left() > 0:
            raise
        raise NoSlotInTime(f"the {wait.deadline:.0f} s slot wait ended at this request's turn in this machine's line "
                           f"({exc}); not dispatched") from exc


def hold_slot(lane: Lane, request_id: str, sha: str, files: Sequence[str], clock: Clock, started: float) -> Reservation:
    """A slot for this request, waited for in the machine's line. Its owner object and its queue entry are created at
    its first turn, never for a request that gets none. The time in the line is part of the slot wait, counted from
    ``started``; so is the time the machine slept, which the wall clock counts and the monotonic one does not."""
    asked = lane.wall()
    wait = Wait(lambda: clock.slot_wait - max(clock.monotonic() - started, lane.wall() - asked), clock.sleep,
                clock.slot_wait)
    request = (request_id, clock.prepush, waiting.work_key(sha, files))
    with waiting.standing(waiting.line_of(lane.repo, clock.line), lane, wait, request) as place:
        if not place.wait_turn():
            raise NoSlotInTime(place.no_turn())
        mine = replace(lane, machine=place.machine)
        owner = _owner_in_time(mine, wait, request_id, sha)
        return await_slot(mine, owner, replace(wait, sleep=place.pause, seen=place.note))


def reserved_run(lane: Lane, ref: str, held: Reservation, tests: dict[str, str], clock: Clock,
                 started: float, left: list[str]) -> Result:
    """Dispatch and watch the run under the slot ``held``, which is given back once the run read
    ``completed`` or when nothing went out. ``left`` gets the slot's release failure, if any. The slot wait
    counts from ``started``, the start deadline from the dispatch. However this ends, ``held`` tells what became of the
    dispatch."""
    owner, timing = held.owner, _timing(lane, held.owner, clock, started)
    sha, request_id = owner.sha, owner.request_id
    inputs = {"sha": sha, "request_id": request_id, **tests}
    try:
        if late := timing.too_late():
            raise RemoteRefusal(f"{late} before the dispatch; not dispatched")
        run_id, sent_at = start_run(lane, held, lambda: dispatch(lane.run, lane.root, lane.repo, ref, inputs), timing)
        say(f"testing {sha} remotely: https://github.com/{lane.repo}/actions/runs/{run_id} ({tests})")
        wait_run(_watch(lane, owner, run_id, clock, sent_at))
        held.terminal = True
    except RunCancelled:
        held.cancelled = True
        raise
    except NeverStarted:
        held.terminal = True
        raise
    finally:
        if unreleased := give_back(lane, held):
            left.append(unreleased)
    # Only now: these reads may wait an hour for GitHub's call limit, and the slot is another run's by then.
    return _collect(lane, run_id, request_id, sha, clock)


def _closing_status(result: Result, leftovers: list[str]) -> int:
    """Say what the request left on the runner or on GitHub; its exit status. What is left never changes a red."""
    behind = ["the scratch tag or the slot was not removed"] if leftovers else []
    if result.teardown:
        behind.append("the tear-down on the runner failed")
    if not behind or result.rc != 0:
        return result.rc
    say(f"ERROR (exit {EXIT_RESULT_OK_CLEANUP_FAILED}): the tests passed, but {' and '.join(behind)}")
    return EXIT_RESULT_OK_CLEANUP_FAILED


def run_remote(args: list[str], cwd: Path, run: CappedRunner = run_cmd, clock: Clock | None = None,
               sweep: bool = False, frontend: tuple[str, tuple[str, ...]] = ("", ())) -> int:
    """The whole route; returns its exit status (module docstring). ``sweep``: remove leaked scratch tags afterwards.
    ``frontend``: the directory and the file patterns of ``agent_pytest.frontend``, empty where it is not set."""
    clock = clock or Clock()
    try:
        root = Path(checked(run, ["git", "rev-parse", "--show-toplevel"], cwd, "finding the repository").strip())
        argv, paths = to_repo_relative(args, cwd, root)
        argv, frontend_files = split_frontend(argv, *frontend)
        sha = require_exact_head(run, root, paths)
        if frontend_files:
            listed = checked(run, ["git", "ls-files", "-z", "--", frontend[0]], root, "listing the frontend files")
            refuse_namesakes(frontend_files, listed.split("\0")[:-1], frontend[0])
        result, leftovers = dispatch_and_collect(run, root, sha, argv, clock, frontend_files)
    except (RemoteRefusal, ArgvRefused) as exc:
        if isinstance(exc, RunCut) and not clock.prepush:
            say(f"REFUSED (exit {EXIT_CUT}): {exc}. NO result; asked again unchanged it is cut again: name fewer files.")
            return EXIT_CUT
        say(f"REFUSED (exit {EXIT_REFUSED}): {exc}. NO result for this run; retry later.")
        return EXIT_REFUSED
    sys.stderr.write(result.tail)
    say(f"RESULT for {result.sha} (the requested head: tested SHA verified equal) on runner {result.runner}: "
        f"{result.summary} ({'exit' if frontend_files else 'pytest exit'} {result.rc})")
    if sweep:
        sweep_after_request(run, root, clock.wall)
    return _closing_status(result, leftovers)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0], allow_abbrev=False)
    parser.add_argument("--start-deadline-seconds", type=float, default=START_DEADLINE_SECONDS)
    parser.add_argument("--finish-deadline-seconds", type=float, default=FINISH_DEADLINE_SECONDS)
    parser.add_argument("--max-concurrent", type=int, default=DEFAULT_MAX_CONCURRENT)
    parser.add_argument("--no-sweep", action="store_true", help="leave the scratch tags leaked by dead requests")
    parser.add_argument("--frontend-directory", default="", help="agent_pytest.frontend.directory")
    parser.add_argument("--frontend-patterns", default="", help="agent_pytest.frontend.patterns, comma-separated")
    parser.add_argument("--no-line", action="store_true", help="poll for a slot without this machine's waiting line")
    known, rest = parser.parse_known_args(argv)
    args = rest[1:] if rest[:1] == ["--"] else rest
    if not args or min(known.start_deadline_seconds, known.finish_deadline_seconds, known.max_concurrent) <= 0:
        say("usage: agent_pytest_remote.py [--start-deadline-seconds S] [--finish-deadline-seconds S] "
            "[--max-concurrent N] [--no-sweep] [--no-line] [--frontend-directory D --frontend-patterns P,...] "
            "-- <test args>")
        return EXIT_USAGE
    clock = Clock(start_deadline=known.start_deadline_seconds, finish_deadline=known.finish_deadline_seconds,
                  max_concurrent=known.max_concurrent, line=not known.no_line)
    return run_remote(args, Path.cwd(), run_cmd, clock, sweep=not known.no_sweep,
                      frontend=(known.frontend_directory, tuple(known.frontend_patterns.split(","))))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
