#!/usr/bin/env python3
"""The TESTED job of ``gated-pytest.sh --remote`` (``.github/workflows/agent-pytest.yml``): setup, then the tests.

The workflow starts this launcher from its own TRUSTED revision, before anything of the tested commit has run in
the job. It is the one step that runs the tested commit's code, and it runs it as CHILD processes only:

* the consumer's ``agent_pytest.setup`` script (``AGENT_PYTEST_SETUP``), from the repository root;
* ``AGENT_PYTEST_COMMAND`` (``agent_pytest.pytest_command``) with the dispatched argv, from
  ``AGENT_PYTEST_WORKDIR`` (``agent_pytest.working_directory``). The caller sends its test paths relative to the
  repository root; they are made relative to the working directory here (``agent_pytest_argv.from_repo_relative``);
* for the dispatched frontend test files (``AGENT_PYTEST_FRONTEND_TESTS``), the setup and the command of
  ``AGENT_PYTEST_FRONTEND`` (``agent_pytest.frontend``), from its directory, ONE FILE PER RUN: a runner given several
  files passes when it finds only some of them. Its command is found on the PATH the workflow's Node step set;
* last, however the above ended, the consumer's ``agent_pytest.teardown`` script (``AGENT_PYTEST_TEARDOWN``), from the
  repository root and for at most ``TEARDOWN_SECONDS``. It never changes the result.

With both kinds, both run, and one red makes the whole red. Without a pytest argv, pytest and its setup do not run. A
frontend file in the pytest argv is refused: pytest collects nothing in it and would pass beside a Python file.

This process's program, interpreter and environment were fixed before either child started, so what the children
write to the runner's command files (GITHUB_ENV, GITHUB_PATH) never reaches it, and the children are not given the
paths of those files. git and a bare command name are looked up on a fixed search path.

Nothing this job writes is published as it stands (hstack#6124). A separate RECORDER job, which runs no code of the
tested commit (``scripts/agent_pytest_record.py``), decides the result from:

* this process's exit status, which the runner itself reports as the step's outcome: 0 only when the pytest process
  started here exited 0 and HEAD is still the requested commit;
* the step outputs written here: ``rc`` (pytest's exit status; absent when there is no result), ``tail`` (the end of the
  output) and ``teardown`` (only when the tear-down failed: what happened and the end of its own output). The children
  share this job's account, so the recorder reads them as the tested commit's own claims: they can turn a result into
  a failure or into no result, never into a pass the exit status does not carry.

It refuses, before running anything, a checkout whose HEAD is not the requested SHA and an argv or command that is
not a JSON list of strings. No result (setup failed, pytest could not start, HEAD moved, a refusal) writes no ``rc``.

Exit status: pytest's own; 2 for a refused input; 70 when there is no result.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_pytest_argv import FRONTEND_SETTING, from_repo_relative, frontend_sources
from agent_pytest_teardown import run_limited

EXIT_USAGE = 2
EXIT_NO_RESULT = 70
#: The end of the output handed to the recorder job as a step output (the whole output is this step's log). The
#: caller shows 24,000 characters; a job output may hold 1 MB and one environment string 128 KiB on Linux.
TAIL_BYTES = 60_000
#: UNVALIDATED: how long the tear-down may take. The job's own ``timeout-minutes`` (30 by default) runs meanwhile, and a
#: job cut by it publishes nothing, so this stays far below it.
TEARDOWN_SECONDS = 120.0
#: The end of a failed tear-down's output, handed to the recorder job beside ``tail``.
TEARDOWN_BYTES = 4_000
#: The variables the workflow sets for this launcher only, and the runner's command files: no child sees them.
LANE_ONLY_ENV = frozenset({"AGENT_PYTEST_SHA", "AGENT_PYTEST_ARGS", "AGENT_PYTEST_COMMAND", "AGENT_PYTEST_WORKDIR",
                           "AGENT_PYTEST_SETUP", "AGENT_PYTEST_FRONTEND", "AGENT_PYTEST_FRONTEND_TESTS",
                           "AGENT_PYTEST_TEARDOWN", "GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE",
                           "GITHUB_STEP_SUMMARY"})
#: Where git, bash and a bare pytest command are looked up, never on the inherited PATH: a persistent runner's PATH
#: can hold directories the tested commit's code may write to.
TRUSTED_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


class Tail:
    """The last ``limit`` bytes of everything echoed."""

    def __init__(self, limit: int = TAIL_BYTES) -> None:
        self._limit = limit
        self._kept = bytearray()

    def add(self, chunk: bytes) -> None:
        self._kept += chunk
        if len(self._kept) > 2 * self._limit:
            del self._kept[:-self._limit]

    def text(self) -> str:
        """The kept end as text a step output can hold: undecodable bytes replaced, one line ending, no NUL, and
        still at most ``limit`` bytes once encoded (a replaced byte takes three)."""
        raw = bytes(self._kept[-self._limit:]).decode("utf-8", errors="replace")
        clean = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "\N{REPLACEMENT CHARACTER}")
        return clean.encode("utf-8")[-self._limit:].decode("utf-8", errors="ignore")


def echo(chunk: bytes, tail: Tail) -> None:
    """Show ``chunk`` in the step's log and keep it in ``tail``."""
    binary = getattr(sys.stdout, "buffer", None)
    if binary is None:
        sys.stdout.write(chunk.decode("utf-8", errors="replace"))
    else:
        binary.write(chunk)
    sys.stdout.flush()
    tail.add(chunk)


def say(text: str, tail: Tail) -> None:
    echo(f"{text}\n".encode(), tail)


def trusted_which(name: str, environ: Mapping[str, str]) -> str:
    """``name`` as an absolute path found on the trusted search path; ValueError when it is not there."""
    found = shutil.which(name, path=environ.get("TRUSTED_PATH") or TRUSTED_PATH)
    if found is None:
        raise ValueError(f"{name!r} is not on the trusted search path {environ.get('TRUSTED_PATH') or TRUSTED_PATH}")
    return found


def string_list(raw: str, name: str) -> list[str]:
    """``raw`` as a non-empty JSON list of strings; anything else raises ValueError naming ``name``."""
    try:
        found: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{name} is not JSON ({exc}): {raw[:200]!r}") from exc
    if not isinstance(found, list) or not found or not all(isinstance(item, str) for item in found):
        raise ValueError(f"{name} must be a non-empty JSON list of strings, got {raw[:200]!r}")
    return [str(item) for item in found]


def head_sha(repo: Path, git: str = "git") -> str:
    proc = subprocess.run([git, "-C", str(repo), "rev-parse", "--verify", "HEAD"],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise ValueError(f"git rev-parse HEAD failed in {repo}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def workdir(repo: Path, relative: str) -> Path:
    """``repo``/``relative``, refused unless it is an existing directory inside the checkout."""
    target = (repo / relative).resolve()
    if (target != repo and repo not in target.parents) or not target.is_dir():
        raise ValueError(f"AGENT_PYTEST_WORKDIR {relative!r} is not a directory inside the checkout {repo}")
    return target


def stream(argv: list[str], cwd: Path, env: Mapping[str, str], tail: Tail) -> int:
    """Run ``argv``, echoing its merged output and keeping its end; its exit status. OSError when it cannot start."""
    proc = subprocess.Popen(argv, cwd=str(cwd), env=dict(env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if proc.stdout is None:
        proc.kill()
        proc.wait()
        raise ValueError(f"the output pipe of {argv[0]} was not opened")
    for line in proc.stdout:
        echo(line, tail)
    return proc.wait()


def pinned_command(command: list[str], environ: Mapping[str, str]) -> list[str]:
    """``command`` with a bare executable name resolved on the trusted search path (a path is left as given)."""
    return command if "/" in command[0] else [trusted_which(command[0], environ), *command[1:]]


def run_setup(script: str, cwd: Path, env: Mapping[str, str], environ: Mapping[str, str], tail: Tail) -> bool:
    """Run one of the consumer's setup scripts from ``cwd``; False, said, when it fails or cannot start."""
    if not script.strip():
        return True
    try:
        status = stream([trusted_which("bash", environ), "-e", "-c", script], cwd, env, tail)
    except OSError as exc:
        say(f"agent-pytest: could not start setup: {exc}; no result", tail)
        return False
    if status != 0:
        say(f"agent-pytest: setup exited {status}; its tests were not started, no result", tail)
    return status == 0


@dataclass(frozen=True)
class Frontend:
    """``agent_pytest.frontend`` as the workflow hands it over, and the dispatched files (repository-relative)."""

    directory: str
    setup: str
    command: tuple[str, ...]
    files: tuple[str, ...]


def requested(repo: Path, environ: Mapping[str, str]) -> tuple[list[str], Frontend | None]:
    """The dispatched pytest argv and frontend files; ValueError unless there is something each runner can run."""
    raw = environ.get("AGENT_PYTEST_FRONTEND_TESTS", "")
    pytest_args = environ["AGENT_PYTEST_ARGS"]
    argv = [] if raw and pytest_args == "[]" else string_list(pytest_args, "AGENT_PYTEST_ARGS")
    stray = frontend_sources(argv)
    if stray:
        raise ValueError(f"pytest cannot run {', '.join(stray)}: a frontend file is run by `{FRONTEND_SETTING}`, "
                         "and this request sent it to pytest")
    if not raw:
        return argv, None
    files = tuple(string_list(raw, "AGENT_PYTEST_FRONTEND_TESTS"))
    missing = [path for path in files if not (repo / path).is_file()]
    if missing:
        raise ValueError(f"no such file in the tested commit: {', '.join(missing)}")
    knob = json.loads(environ["AGENT_PYTEST_FRONTEND"])
    return argv, Frontend(knob["directory"], knob["setup"], tuple(knob["command"]), files)


def run_pytest(argv: list[str], repo: Path, env: Mapping[str, str], environ: Mapping[str, str],
               tail: Tail) -> int | None:
    """pytest's exit status, or None when there is no result (setup failed, pytest did not start)."""
    command = pinned_command(string_list(environ["AGENT_PYTEST_COMMAND"], "AGENT_PYTEST_COMMAND"), environ)
    if not run_setup(environ.get("AGENT_PYTEST_SETUP", ""), repo, env, environ, tail):
        return None
    cwd = workdir(repo, environ.get("AGENT_PYTEST_WORKDIR", "."))
    argv = from_repo_relative(argv, repo, cwd)  # the caller sends repository-relative paths
    say(f"agent-pytest: in {cwd}: {' '.join([*command, *argv])}", tail)
    try:
        return stream([*command, *argv], cwd, env, tail)
    except OSError as exc:
        say(f"agent-pytest: could not start {command[0]}: {exc}; no result", tail)
        return None


def run_frontend(front: Frontend, repo: Path, env: Mapping[str, str], environ: Mapping[str, str],
                 tail: Tail) -> tuple[int, str] | None:
    """``(0, counts)`` when every frontend file passed on its own, ``(1, counts)`` when one failed; None when one has
    no result."""
    cwd = workdir(repo, front.directory)
    if not run_setup(front.setup, cwd, env, environ, tail):
        return None
    name, failed = " ".join(front.command), 0
    for path in front.files:
        argv = [*front.command, os.path.relpath(repo / path, cwd)]
        say(f"agent-pytest: in {cwd}: {' '.join(argv)}", tail)
        try:
            status = stream(argv, cwd, {**env, "NO_COLOR": "1"}, tail)
        except OSError as exc:
            say(f"agent-pytest: could not start {front.command[0]}: {exc}; no result", tail)
            return None
        if status not in (0, 1):  # 1 is a failing test, or no test found; anything else did not run to its end
            say(f"agent-pytest: {name} exited {status} on {path}: it did not run to its end, no result", tail)
            return None
        failed += status
        say(f"agent-pytest: {path} {'FAILED' if status else 'passed'} with {name}", tail)
    counts = [f"{count} {word}" for count, word in ((failed, "failed"), (len(front.files) - failed, "passed")) if count]
    return min(failed, 1), f"frontend files with {name}: {', '.join(counts)}"


def run_tests(argv: list[str], front: Frontend | None, repo: Path, env: Mapping[str, str], environ: Mapping[str, str],
              tail: Tail) -> int | None:
    """The status of pytest and the frontend files together, or None when one of them has no result. pytest's own status
    comes first; a red frontend file makes a green pytest 1."""
    rc = run_pytest(argv, repo, env, environ, tail) if argv else 0
    if rc is None or front is None:
        return rc
    outcome = run_frontend(front, repo, env, environ, tail)
    if outcome is None:
        return None
    # The last line with counts is the summary the recorder publishes: it names each runner that ran.
    say(outcome[1] + (f"; pytest exit {rc} on its own files" if argv else "; pytest did not run"), tail)
    return rc or outcome[0]


def run_teardown(repo: Path, env: Mapping[str, str], environ: Mapping[str, str], tail: Tail) -> str:
    """Run the consumer's tear-down script, if there is one. "" when it succeeded, else what happened and the end of its
    output, which is kept out of ``tail``: a count it prints must not read as the summary of the tests."""
    script = environ.get("AGENT_PYTEST_TEARDOWN", "")
    if not script.strip():
        return ""
    own = Tail(TEARDOWN_BYTES)
    try:
        status = run_limited([trusted_which("bash", environ), "-e", "-c", script], repo, env,
                             lambda chunk: echo(chunk, own), TEARDOWN_SECONDS)
    except (OSError, ValueError) as exc:
        happened = f"did not run to its end: {exc}"
    else:
        if status == 0:
            return ""
        happened = f"exited {status}" if status is not None else f"was ended after {TEARDOWN_SECONDS:g} s"
    say(f"agent-pytest: the tear-down {happened}", tail)
    return f"the tear-down {happened}\n{own.text()}".strip()


def run(repo: Path, runner: str, environ: Mapping[str, str], tail: Tail, left: list[str] | None = None) -> int | None:
    """The exit status of the whole request, or None when there is no result (a setup failed, a runner did not start,
    HEAD moved). Once the request is accepted, the tear-down runs however the tests end, and before HEAD is read again;
    what a failed one reports is added to ``left``."""
    git = trusted_which("git", environ)
    tested = head_sha(repo, git)
    want = environ["AGENT_PYTEST_SHA"]
    if tested != want:
        raise ValueError(f"HEAD is {tested}, the caller asked for {want}")
    argv, front = requested(repo, environ)
    env = {key: value for key, value in environ.items() if key not in LANE_ONLY_ENV}
    say(f"agent-pytest: {tested} on {runner}", tail)
    try:
        rc = run_tests(argv, front, repo, env, environ, tail)
    finally:
        failure = run_teardown(repo, env, environ, tail)
        if failure and left is not None:
            left.append(failure)
    if rc is not None and head_sha(repo, git) != tested:
        say(f"agent-pytest: HEAD moved from {tested} while the tested commit's code ran; no result", tail)
        return None
    return rc


def write_outputs(path: str | None, rc: int | None, tail: str, teardown: str = "") -> None:
    """Append the step outputs the recorder job reads: ``rc`` only for a result, ``tail`` always, ``teardown`` only when
    the tear-down failed."""
    if not path:
        return
    mark = f"agent-pytest-{secrets.token_hex(16)}"  # a line the output cannot hold ends the multi-line value
    lines = ([f"rc={rc}"] if rc is not None else []) + [f"tail<<{mark}", tail, mark]
    lines += [f"teardown<<{mark}", teardown, mark] if teardown else []
    with open(path, "a", encoding="utf-8") as sink:
        sink.write("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--runner", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    known = parser.parse_args(argv)
    tail, left = Tail(), list[str]()
    rc: int | None = None
    status = EXIT_USAGE
    try:
        rc = run(known.repo.resolve(), known.runner, os.environ, tail, left)
        status = EXIT_NO_RESULT if rc is None else rc
    except (KeyError, ValueError) as exc:
        say(f"agent-pytest: REFUSED: {exc}", tail)
    write_outputs(os.environ.get("GITHUB_OUTPUT"), rc, tail.text(), "\n".join(left))
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
