"""Where tests come before the merge, a session verdict without a HIGH decides only beside a green server test run of the
reviewed commit (docs/session-review.md): a PASS merges, and a MEDIUM can be postponed, so both can merge a red test.

Under ``fast_platform`` that is a change of ``review.session_lists.tests_first_paths`` alone (:func:`tests_wait`). The
review decides every other change by itself, and its tests run after the merge.

Some defects show only when a test runs. So the tests the change touches or names must have run, green, in a finished
run of the test workflow on exactly this commit. Only what GitHub proves counts: the run's own head and conclusion, and
the list of files the runner printed when it gave a job its inputs, before any code of the commit ran. A run
whose files cannot be read counts as none, and everything together takes at most ``LIMIT_SECONDS``.

Which workflow counts follows from main: with ``OWN_ROUTE`` it is ``WORKFLOW``; without it, ``REMOTE_WORKFLOW``, which
``gated-pytest.sh --remote`` starts on main with the tested commit as an input.
"""

from __future__ import annotations

import json
import posixpath
import re
import subprocess
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from fast_platform_rule import enabled
from session_review_policy import Settings, waits_for_tests

WORKFLOW = "deploy-candidate.yml"
PLAN_JOB = "plan the shards"
OWN_ROUTE = "scripts/remote-tests.sh"
REMOTE_WORKFLOW = "agent-pytest.yml"
#: The job whose log names the tests: the recorder, which runs main's code only; in a workflow of one job, that job.
RECORDER_JOB, ONE_JOB = "agent pytest (trusted recorder)", "agent pytest"
#: Pages of 100 runs, newest first: that workflow's runs are all on main, so GitHub cannot list one commit's.
PAGES_READ = 5
REASON = "no-green-tests"
#: The number under which a missing test run is recorded, after checks 1 to 18 of the evidence.
ROW = 19
#: For all of GitHub's answers together. ``session_review_step`` of agent-review.sh stops the whole check after 300 s.
LIMIT_SECONDS = 120.0
#: Newest first; a commit with more runs than this is read no further, and what lies beyond proves nothing. A run takes
#: two answers, its jobs and one log, and ``AT_ONCE`` runs are read together: 40 runs are 7 rounds, and each may take
#: 17 s. Six real runs of hstack took 6 s together on 2026-12-25.
RUNS_READ, AT_ONCE = 40, 6
_COLOURS = "--allow-escape-sequences"
#: The runner's own print of the plan step's inputs: a value of several lines has the time on its first line only.
_INPUTS = re.compile(
    r"^\S+Z {3}SHARDS:[ \t]*(?P<shards>[^\n]*)\n\S+Z {3}NAMED_FILES:[ \t]*(?P<files>(?:[^\n]*\n)+?)\S+Z ##\[endgroup\]",
    re.M)
#: The same print in ``REMOTE_WORKFLOW``. AGENT_PYTEST_ROOT is there only where main's workflow declares the folder
#: that its test paths start from; without it they start from the repository.
_ASKED = re.compile(
    r"^\S+Z {3}AGENT_PYTEST_SHA:[ \t]*(?P<sha>[^\n]*)\n\S+Z {3}AGENT_PYTEST_ARGS:[ \t]*(?P<args>[^\n]*)\n"
    r"(?:\S+Z {3}AGENT_PYTEST_ROOT:[ \t]*(?P<root>[^\n]*)\n)?", re.M)
_TITLE = re.compile(r"agent-pytest [0-9A-Za-z._-]+ ([0-9a-f]{40})")
#: Options that choose no test. Any other option, and a test named inside a file, makes the run count for no file.
_PLAIN = frozenset(("-q", "-qq", "-v", "-vv", "-x", "--no-header"))
#: A path to its text, within the seconds given; raises OSError or subprocess.SubprocessError.
Read = Callable[[str, float], str]


def gh_read(path: str, seconds: float) -> str:
    """One GitHub answer as text. A newer `gh` refuses a log with colour codes until it is told to print them, after it
    fetched all of it: for a log it is told at once, and an older one that does not know the word is asked again."""
    until = time.monotonic() + seconds
    ways: tuple[tuple[str, ...], ...] = ((), (_COLOURS,))
    for more in reversed(ways) if path.endswith("/logs") else ways:
        left = max(until - time.monotonic(), 0.1)
        done = subprocess.run(["gh", "api", *more, path], capture_output=True, timeout=left, check=False)
        if done.returncode == 0:
            return done.stdout.decode("utf-8", "replace")
        if _COLOURS.encode() not in done.stderr:
            break
    raise OSError(f"{path}: {done.stderr.decode('utf-8', 'replace').strip()[:200]}")


def files_of(log: str) -> frozenset[str] | None:
    """The files a plan job was asked to run; None when it was asked for shards, or its inputs are not readable."""
    asked = _INPUTS.search(log.replace("\r\n", "\n"))
    if asked is None or asked["shards"].strip():
        return None
    names = [name.strip() for name in re.split(r"[,\n]", asked["files"]) if name.strip()]
    return frozenset(names) if names else None


def remote_files_of(log: str, head: str, one_job: bool) -> frozenset[str] | None:
    """The whole test files that a run of ``REMOTE_WORKFLOW`` was asked for at *head*; None when that is not readable.

    A workflow of one job may also add the marker that leaves out the tests of the caller's own machine.
    """
    asked = _ASKED.search(log.replace("\r\n", "\n"))
    args = json.loads(asked["args"]) if asked is not None and asked["sha"].strip() == head else None
    if asked is None or not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        return None
    if one_job and args[-2:] == ["-m", "not host_tooling"]:
        args = args[:-2]
    names = [arg for arg in args if arg not in _PLAIN and not arg.startswith("--tb=")]
    if not names or any(name.startswith("-") or "::" in name or not name.endswith(".py") for name in names):
        return None
    return frozenset(posixpath.normpath(posixpath.join((asked["root"] or "").strip(), name)) for name in names)


class _Clock:
    """What is left of the time limit."""

    def __init__(self, seconds: float, now: Callable[[], float]) -> None:
        self._now, self._until = now, now() + seconds

    def left(self) -> float:
        left = self._until - self._now()
        if left <= 0:
            raise TimeoutError("GitHub's answers took too long")
        return left


def _tested_nothing(run: Mapping[str, object], jobs: Sequence[Mapping[str, object]]) -> bool:
    """Whether this run was given up before a machine took one of its jobs: GitHub keeps no log of it. A repeated run is
    never one, because the attempt before it may have been red."""
    return (run.get("conclusion") == "cancelled" and run.get("run_attempt") == 1 and bool(jobs)
            and all(job.get("runner_id") == 0 and job.get("steps") == [] for job in jobs))


def _jobs(repo: str, run: Mapping[str, object], read: Read, clock: _Clock) -> list[Mapping[str, object]]:
    return json.loads(read(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100", clock.left())).get("jobs") or []


def _run_files(repo: str, run: Mapping[str, object], read: Read, clock: _Clock) -> frozenset[str] | None:
    jobs = _jobs(repo, run, read, clock)
    if _tested_nothing(run, jobs):
        return frozenset()
    plan = [job["id"] for job in jobs if job.get("name") == PLAN_JOB]
    return files_of(read(f"repos/{repo}/actions/jobs/{plan[0]}/logs", clock.left())) if len(plan) == 1 else None


def _remote_run_files(repo: str, run: Mapping[str, object], head: str, read: Read,
                      clock: _Clock) -> frozenset[str] | None:
    jobs = _jobs(repo, run, read, clock)
    if _tested_nothing(run, jobs):
        return frozenset()
    for name in (RECORDER_JOB, ONE_JOB):
        found = [job["id"] for job in jobs if job.get("name") == name]
        if found:
            log = read(f"repos/{repo}/actions/jobs/{found[0]}/logs", clock.left()) if len(found) == 1 else ""
            return remote_files_of(log, head, name == ONE_JOB)
    return None


def _is_remote_run(run: Mapping[str, object], head: str) -> bool:
    title = _TITLE.fullmatch(str(run.get("display_title") or ""))
    return (title is not None and title[1] == head and run.get("status") == "completed"
            and run.get("head_branch") == "main"
            and str(run.get("path") or "").split("@")[0] == f".github/workflows/{REMOTE_WORKFLOW}")


def _remote_runs(repo: str, head: str, read: Read, clock: _Clock) -> Iterator[Sequence[Mapping[str, object]]]:
    """The finished runs of ``REMOTE_WORKFLOW`` for *head*, newest first, page by page; a page is read only when the
    one before it did not decide. They run main's workflow: the title, which that workflow writes, names the tested
    commit, and the log must name it again."""
    path = f"repos/{repo}/actions/workflows/{REMOTE_WORKFLOW}/runs?event=workflow_dispatch&branch=main&per_page=100"
    for page in range(1, PAGES_READ + 1):
        found = json.loads(read(f"{path}&page={page}", clock.left())).get("workflow_runs")
        if not isinstance(found, list):
            raise ValueError("the answer lists no runs")
        newest_first = sorted(found, key=lambda run: int(run["id"]), reverse=True)
        yield [run for run in newest_first if _is_remote_run(run, head)]
        if len(found) < 100:
            return


def _has_own_route(repo: str, read: Read, clock: _Clock) -> bool:
    try:
        read(f"repos/{repo}/contents/{OWN_ROUTE}?ref=main", clock.left())
    except OSError as error:
        if "HTTP 404" in str(error):
            return False
        raise
    return True


def _runs_with_files(repo: str, head: str, read: Read,
                     clock: _Clock) -> Iterator[tuple[Mapping[str, object], frozenset[str] | None]]:
    """The newest finished test runs of *head*, each with the files it ran when they can be read. ``AT_ONCE`` are read
    together and handed on newest first; a read that failed is raised only when its own run's turn comes."""
    own = _has_own_route(repo, read, clock)

    def files(run: Mapping[str, object]) -> frozenset[str] | None:
        return _run_files(repo, run, read, clock) if own else _remote_run_files(repo, run, head, read, clock)

    room = RUNS_READ
    with ThreadPoolExecutor(AT_ONCE) as pool:
        for page in _own_runs(repo, head, read, clock) if own else _remote_runs(repo, head, read, clock):
            runs = page[:room]
            for at in range(0, len(runs), AT_ONCE):
                some = runs[at:at + AT_ONCE]
                for one in zip(some, pool.map(files, some)):
                    clock.left()  # an answer that came after the limit proves nothing, also when it is the last one
                    yield one
            room -= len(runs)
            if not room:
                return


def _own_runs(repo: str, head: str, read: Read, clock: _Clock) -> Iterator[Sequence[Mapping[str, object]]]:
    """The newest finished runs of ``WORKFLOW`` for *head*: GitHub lists one commit's, so one page is enough."""
    path = f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?head_sha={head}&event=workflow_dispatch&per_page=50"
    yield _finished(json.loads(read(path, clock.left())), head)


def _finished(answer: Mapping[str, object], head: str) -> list[Mapping[str, object]]:
    found = answer.get("workflow_runs")
    if not isinstance(found, list):
        raise ValueError("the answer lists no runs")
    runs = [run for run in found if run.get("head_sha") == head
            and str(run.get("path") or "").split("@")[0] == f".github/workflows/{WORKFLOW}"
            and run.get("status") == "completed"]
    return sorted(runs, key=lambda run: int(run["id"]), reverse=True)


def _missing(needed: Sequence[str], repo: str, head: str, read: Read, clock: _Clock) -> str | None:
    left = set(needed)
    for run, ran in _runs_with_files(repo, head, read, clock):
        green = run.get("conclusion") == "success"
        # The newest run that holds a file decides it; a red run that does not name its files may hold any.
        if not green and (ran is None or left & ran):
            return f"test run {run['id']} ended {run.get('conclusion')}"
        left -= ran or frozenset()
        if not left:
            return None
    names = ", ".join(sorted(left)[:3])
    return f"{len(left)} of {len(needed)} test file(s) ran in no finished green run of this commit: {names}"


def tests_wait(paths: Iterable[str], config_text: str, settings: Settings) -> bool:
    """Whether a verdict on a change of *paths* waits for a green test run. *config_text* is main's ``.hstack.yaml`` and
    *settings* what it says of session reviews: every change waits while ``fast_platform`` is off, else one that
    touches a path of ``waits_for_tests``. A setting that cannot be read raises, so it never drops the tests."""
    if not enabled(config_text, "main's .hstack.yaml"):
        return True
    return any(waits_for_tests(path, settings) for path in paths)


def missing_tests(needed: Sequence[str], repo: str, head: str, read: Read = gh_read,
                  now: Callable[[], float] = time.monotonic) -> str | None:
    """Why the needed test files are not proven green at *head*, or None. A change no test names needs no run."""
    if not needed:
        return None
    try:
        reason = _missing(needed, repo, head, read, _Clock(LIMIT_SECONDS, now))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as error:
        reason = f"GitHub's answer about the test runs is unreadable ({type(error).__name__}: {error})"
    return f"{REASON}: {reason}" if reason else None
