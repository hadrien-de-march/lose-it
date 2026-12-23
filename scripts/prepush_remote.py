#!/usr/bin/env python3
"""The pre-push guard set's only way to run a test: the exact-commit route on a CI runner (never this host).

``agent_pytest_remote.dispatch_and_collect`` (loseit-reference-2026-12/b8a) pushes a scratch tag for ``sha``, holds a
reservation slot, dispatches ``agent-pytest.yml`` and reads the sealed result. This adapter turns its outcome into a
``Probe`` that also names the run's URL (read from the dispatch call's own answer, so concurrent guards each name
their own run), and turns every refusal into ``NoResult`` (exit 75: retry later, nothing was judged). Green tests
whose scratch tag or slot could not be removed are a ``NoResult`` naming the leftover; a red keeps its result.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_pytest_argv import ArgvRefused, to_repo_relative  # noqa: E402
from agent_pytest_github import CommandFailed, RemoteRefusal, Runner, run_cmd  # noqa: E402
from agent_pytest_remote import Clock, dispatch_and_collect, require_exact_head  # noqa: E402
from agent_pytest_slots import CappedRunner  # noqa: E402
from prepush_inherited_red import Dispatch, NoResult  # noqa: E402

_DISPATCH_PATH = re.compile(r"repos/([^/]+/[^/]+)/actions/workflows/")


@dataclass(frozen=True)
class Probe:
    """One remote run's outcome: pytest's exit, the commit it tested, the runner, the run URL and the output tail."""

    rc: int
    sha: str
    runner: str
    url: str
    tail: str
    summary: str = ""


class _Recording:
    """A ``CappedRunner`` that remembers the run a dispatch call created (this one call chain only: thread-safe)."""

    def __init__(self, run: CappedRunner) -> None:
        self.run, self.url = run, ""

    def __call__(self, argv: list[str], cwd: Path,
                 timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        # The slot scan caps its commands (``agent_pytest_queue.until_deadline``); an uncapped call passes no timeout.
        proc = self.run(argv, cwd) if timeout is None else self.run(argv, cwd, timeout)
        found = next((m for a in argv if (m := _DISPATCH_PATH.search(a))), None)
        if found and proc.returncode == 0:
            try:
                self.url = f"https://github.com/{found.group(1)}/actions/runs/{json.loads(proc.stdout)['workflow_run_id']}"
            except (ValueError, KeyError, TypeError):
                self.url = ""
        return proc


def make_dispatch(root: Path, run: CappedRunner = run_cmd, clock: Clock | None = None) -> Dispatch:
    """``(sha, pytest argv) -> Probe`` through the exact-commit route; ``NoResult`` when it proves nothing."""
    def dispatch_at(sha: str, argv: list[str]) -> Probe:
        recorder = _Recording(run)
        try:
            args, _ = to_repo_relative(argv, root, root)
            result, leftovers = dispatch_and_collect(recorder, root, sha, args, clock or Clock())
        except (RemoteRefusal, ArgvRefused, CommandFailed) as exc:
            raise NoResult(f"{type(exc).__name__}: {exc}") from exc
        for leftover in leftovers:
            print(f"prepush-guards: WARNING the run's scratch state was not removed: {leftover}", file=sys.stderr)
        if leftovers and result.rc == 0:  # as `agent_pytest_remote.run_remote`: green tests, but not a clean pass
            raise NoResult(f"the tests passed at {sha[:7]} (run {recorder.url or result.runner}), but the run's "
                           f"scratch state was not removed: {'; '.join(leftovers)}")
        return Probe(result.rc, result.sha, result.runner, recorder.url, result.tail, result.summary)
    return dispatch_at


def head_sha(root: Path, argv: list[str], run: Runner = run_cmd) -> str:
    """HEAD's SHA once the tracked tree equals HEAD and every path ``argv`` names is committed; else ``NoResult``."""
    try:
        _, paths = to_repo_relative(argv, root, root)
        return require_exact_head(run, root, paths)
    except (RemoteRefusal, ArgvRefused, CommandFailed) as exc:
        raise NoResult(str(exc)) from exc
