"""Revert proof, the runs: the selected tests on the pull request's head, then with its source files put back.

``scripts/revert_proof.py`` drives it; the plan comes from ``scripts/_revert_proof_plan.py``. Each run is one process
of the repository's own pytest command (``agent_pytest.pytest_command``) from its working directory, over the FILES of
the selected tests, never their node ids: the node id of a file that no longer imports on the reverted source is a
usage error that voids every outcome of the run, where a file is a collection error that fails only its own tests.

The source files are put back IN PLACE, in the CI job's disposable checkout. A second working copy would prove
nothing where the setup installed the package in editable mode, or where the command names a virtual environment of
this checkout: both would still import the head's code. The head's files come back when the second run ends, also when
it fails; the workflow has a step of its own for a job that is cancelled in between.

A test's outcome over its parametrized cases: ``not imported`` when its file, or a folder above it, did not import, so
the test never ran; ``failed`` when any phase failed; ``passed`` when a case ran and passed; ``skipped`` when every case
skipped; ``not run`` when nothing was recorded (a marker filter deselected it).
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType

from _revert_proof_plan import Change, Plan, RevertProofError, SelectedTest, git

#: Read when this module loads: the plugin file may be one of the source files the second run takes away.
PLUGIN_NAME = "_revert_proof_pytest_plugin"
PLUGIN_TEXT = Path(__file__).resolve().with_name(PLUGIN_NAME + ".py").read_text(encoding="utf-8")
SELECTED_ENV = "REVERT_PROOF_SELECTED"
OUTCOMES_ENV = "REVERT_PROOF_OUTCOMES"
PASSED, FAILED, SKIPPED, NOT_RUN = "passed", "failed", "skipped", "not run"
NOT_IMPORTED = "not imported"
#: The exit statuses of a pytest session that ran to its end: all passed, some failed, nothing collected. After any
#: other one (2 interrupted, 3 internal error, 4 usage error, a signal) no outcome is judged.
COMPLETED_EXITS = (0, 1, 5)
TAIL_CHARS = 600
#: What a stopped run gets between SIGTERM and SIGKILL.
GRACE_SECONDS = 10.0
#: How long the end of a killed run is waited for: SIGKILL returns before the processes are gone.
KILL_SECONDS = 20.0
#: How often a running pytest is asked whether it ended, and whether a stop signal came.
POLL_SECONDS = 0.05
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


@dataclass
class StopSignals:
    """The stop signals of one proof. The first unwinds it; inside :meth:`held` they are noted, and it unwinds after."""

    told: list[int] = field(default_factory=list)
    holds: int = 0
    unwound: bool = False

    def __call__(self, signum: int, _frame: FrameType | None) -> None:
        self.told.append(signum)
        self._unwind()

    def _unwind(self) -> None:
        if self.told and not self.holds and not self.unwound:
            self.unwound = True
            raise SystemExit(128 + self.told[0])

    @contextlib.contextmanager
    def held(self) -> Iterator[None]:
        """No stop signal interrupts what runs in here, such as the end of the workers or the head's files."""
        self.holds += 1
        try:
            yield
        except RevertProofError as exc:
            if self.told and self.holds == 1:  # why: the exit of the stop signal takes its place
                print(f"revert-proof: {exc}", file=sys.stderr, flush=True)
            raise
        finally:
            self.holds -= 1
            self._unwind()


STOPS = StopSignals()


@dataclass(frozen=True)
class RunResult:
    """One pytest run: each node id's outcome, or ``timed_out`` / ``error`` naming why there is none."""

    outcomes: dict[str, str]
    seconds: float
    timed_out: bool = False
    error: str = ""


@dataclass(frozen=True)
class Runner:
    """How this repository runs pytest: the argv prefix, the arguments after it, and where it starts."""

    command: tuple[str, ...]
    args: tuple[str, ...] = ()
    workdir: str = "."


def _contains(collector: str, nodeid: str) -> bool:
    """Whether the collector (a folder, a file, a class; "" is the session) holds ``nodeid``."""
    return (not collector or nodeid.startswith(collector + "::")
            or nodeid.split("::", 1)[0].startswith(collector + "/"))


def _outcome(test: SelectedTest, records: list[dict[str, str]]) -> str:
    """``test``'s outcome over its parametrized cases, or that its file did not import."""
    if any(r["when"] == "collect" and _contains(r["test"], test.nodeid) for r in records):
        return NOT_IMPORTED
    mine = [r for r in records if r["test"] == test.nodeid]
    if any(r["outcome"] == FAILED for r in mine):
        return FAILED
    if any(r["when"] == "call" and r["outcome"] == PASSED for r in mine):
        return PASSED
    return SKIPPED if any(r["outcome"] == SKIPPED for r in mine) else NOT_RUN


def outcomes(tests: tuple[SelectedTest, ...], payload: object, code: int) -> dict[str, str]:
    """Each test's outcome from the plugin's JSON payload and ``code``, the exit status of the pytest command."""
    records = payload.get("records") if isinstance(payload, dict) else None
    if not isinstance(payload, dict) or not isinstance(records, list):
        raise RevertProofError(f"the pytest plugin payload has no record list: {str(payload)[:200]}")
    recorded = payload.get("exitstatus")
    if code not in COMPLETED_EXITS or recorded != code:
        raise RevertProofError(f"pytest exited {code} and its plugin recorded {recorded}; a run is judged only when "
                               "both are the same 0, 1 or 5")
    return {test.nodeid: _outcome(test, records) for test in tests}


def invocation(tests: tuple[SelectedTest, ...], runner: Runner, cwd: Path,
               scratch: Path) -> tuple[list[str], dict[str, str]]:
    """The pytest argv and environment of one run writing its outcomes under ``scratch``.

    ``--maxfail=0`` undoes a ``-x`` of the repository's own options: one failing test must not hide the others. The
    plugin's folder holds only the plugin, so nothing else of ``scripts/`` becomes importable through it.
    """
    (scratch / f"{PLUGIN_NAME}.py").write_text(PLUGIN_TEXT, encoding="utf-8")
    files = dict.fromkeys(test.nodeid.split("::", 1)[0] for test in tests)
    argv = [*runner.command, "-p", PLUGIN_NAME, "--rootdir", str(cwd), "--maxfail=0",
            "--continue-on-collection-errors", *runner.args, *files]
    inherited = os.environ.get("PYTHONPATH", "")
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPATH": os.pathsep.join(part for part in (str(scratch), inherited) if part),
           OUTCOMES_ENV: str(scratch / "outcomes.json"),
           SELECTED_ENV: json.dumps([test.nodeid for test in tests])}
    return argv, env


def _signal_group(group: int, number: int) -> bool:
    """Send ``number`` to a process group (0 only asks); False when nothing of it is left."""
    try:
        os.killpg(group, number)
    except (ProcessLookupError, PermissionError):  # why: it has ended; macOS says "not permitted" then
        return False
    return True


def _group_ends(proc: subprocess.Popen[bytes], seconds: float, told: int | None = None) -> bool:
    """Whether ``proc``'s process group is empty within ``seconds``, or before a stop signal later than ``told``."""
    deadline = time.monotonic() + seconds
    while True:
        proc.poll()  # an ended child that nobody read still counts as one of its group
        if not _signal_group(proc.pid, 0):
            return True
        if time.monotonic() >= deadline or (told is not None and len(STOPS.told) > told):
            return False
        time.sleep(POLL_SECONDS)


def _stop_group(proc: subprocess.Popen[bytes]) -> None:
    """End pytest and all it started: SIGTERM, :data:`GRACE_SECONDS` to end, then SIGKILL.

    Returns once the group is empty: a test worker is not a child of this process, so waiting for pytest alone would
    let one that is still ending meet the source files that the caller puts back next. A second stop signal ends the
    grace at once, never the kill nor the wait after it.
    """
    told = min(1, len(STOPS.told))  # why: the first signal may be what began this
    if _signal_group(proc.pid, signal.SIGTERM) and not _group_ends(proc, GRACE_SECONDS, told):
        _signal_group(proc.pid, signal.SIGKILL)
        if not _group_ends(proc, KILL_SECONDS):
            raise RevertProofError(f"process group {proc.pid} of the pytest run still has a process "
                                   f"{KILL_SECONDS:g} s after SIGKILL")


@contextlib.contextmanager
def stopped_by_signals() -> Iterator[None]:
    """A signal that ends this process unwinds it first, so the running pytest is stopped and the head comes back."""
    before = {signum: signal.signal(signum, STOPS) for signum in STOP_SIGNALS}
    try:
        yield
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)
        STOPS.told, STOPS.unwound = [], False


def _exit_code(argv: list[str], cwd: Path, env: dict[str, str], log: Path, timeout: float) -> int:
    """The exit status of ``argv``, run in a process group of its own of which nothing outlives this call."""
    with log.open("wb") as out, STOPS.held():
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + timeout
        try:
            while proc.poll() is None and not STOPS.told:
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(argv, timeout)
                time.sleep(POLL_SECONDS)
        finally:
            _stop_group(proc)
        return proc.wait()


def run_tests(tree: Path, tests: tuple[SelectedTest, ...], runner: Runner, timeout: float) -> RunResult:
    """Run ``tests`` from ``tree`` within ``timeout`` seconds.

    The output goes to a file, never a pipe: a test worker that leaves pytest's process group would hold the pipe
    open, and the wait for its end would outlast the time cap.
    """
    if timeout <= 0:
        return RunResult({}, 0.0, timed_out=True)
    with tempfile.TemporaryDirectory(prefix="revert-proof-", ignore_cleanup_errors=True) as tmp:
        scratch, cwd = Path(tmp).resolve(), (tree / runner.workdir).resolve()
        argv, env = invocation(tests, runner, cwd, scratch)
        start = time.monotonic()
        try:
            code = _exit_code(argv, cwd, env, scratch / "pytest.log", timeout)
        except subprocess.TimeoutExpired:  # why: the timeout IS the result, reported by name
            return RunResult({}, time.monotonic() - start, timed_out=True)
        except OSError as exc:
            return RunResult({}, 0.0, error=f"cannot start {argv[0]!r}: {exc}")
        return _read(tests, scratch, code, time.monotonic() - start)


def _read(tests: tuple[SelectedTest, ...], scratch: Path, code: int, seconds: float) -> RunResult:
    """The finished run's result; without usable outcomes, an error with the end of pytest's own output."""
    out = scratch / "outcomes.json"
    tail = (scratch / "pytest.log").read_text(encoding="utf-8", errors="replace").strip()[-TAIL_CHARS:]
    if not out.is_file():
        return RunResult({}, seconds, error=f"pytest exited {code} and wrote no outcomes: {tail}")
    try:
        return RunResult(outcomes(tests, json.loads(out.read_text(encoding="utf-8")), code), seconds)
    except (RevertProofError, ValueError) as exc:
        return RunResult({}, seconds, error=f"{exc}: {tail}")


def _remove(tree: Path, path: str) -> None:
    """Delete an added file and the folders it leaves empty: an empty folder still imports as a namespace package."""
    target = tree / path
    target.unlink()
    for folder in target.parents:
        if folder == tree or any(folder.iterdir()):
            return
        folder.rmdir()


def revert_sources(tree: Path, base: str, sources: tuple[Change, ...]) -> None:
    """Put every source file of ``tree`` back to ``base``.

    The added files go first, then the others come back: a file may have become a folder, or the reverse.
    """
    try:
        for change in sources:
            if change.status == "A":
                _remove(tree, change.path)
    except OSError as exc:
        raise RevertProofError(f"cannot remove an added file from {tree}: {exc}") from exc
    restore = [f":(literal){change.path}" for change in sources if change.status != "A"]
    for start in range(0, len(restore), 200):
        git(tree, "checkout", "--quiet", base, "--", *restore[start:start + 200])


def run_reverted(tree: Path, plan: Plan, tests: tuple[SelectedTest, ...], runner: Runner,
                 timeout: float) -> RunResult:
    """``tests`` again, on ``tree`` with the plan's source files put back to the merge base, then back to the head."""
    dirty = git(tree, "status", "--porcelain", "--untracked-files=no").strip()
    if dirty:
        raise RevertProofError("the checkout's tracked files no longer match the head, so the second run would not "
                               f"be the merge base's source: {dirty[:300]}")
    with STOPS.held():
        try:
            revert_sources(tree, plan.base, plan.sources)
            return run_tests(tree, tests, runner, timeout)
        finally:
            git(tree, "checkout", "--force", "--quiet", "HEAD")
