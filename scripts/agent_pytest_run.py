#!/usr/bin/env python3
"""The TESTED job of ``gated-pytest.sh --remote`` (``.github/workflows/agent-pytest.yml``): setup, then pytest.

The workflow starts this launcher from its own TRUSTED revision, before anything of the tested commit has run in
the job. It is the one step that runs the tested commit's code, and it runs it as CHILD processes only:

* the consumer's ``agent_pytest.setup`` script (``AGENT_PYTEST_SETUP``), from the repository root;
* ``AGENT_PYTEST_COMMAND`` (``agent_pytest.pytest_command``) with the dispatched argv, from
  ``AGENT_PYTEST_WORKDIR`` (``agent_pytest.working_directory``). The caller sends its test paths relative to the
  repository root; they are made relative to the working directory here (``agent_pytest_argv.from_repo_relative``).

This process's program, interpreter and environment were fixed before either child started, so what the children
write to the runner's command files (GITHUB_ENV, GITHUB_PATH) never reaches it, and the children are not given the
paths of those files. git and a bare command name are looked up on a fixed search path.

Nothing this job writes is published as it stands (hstack#6124). A separate RECORDER job, which runs no code of the
tested commit (``scripts/agent_pytest_record.py``), decides the result from:

* this process's exit status, which the runner itself reports as the step's outcome: 0 only when the pytest process
  started here exited 0 and HEAD is still the requested commit;
* the step outputs written here: ``rc`` (pytest's exit status; absent when there is no result) and ``tail`` (the
  end of the output). The children share this job's account, so the recorder reads both as the tested commit's own
  claims: they can turn a result into a failure or into no result, never into a pass the exit status does not carry.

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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_pytest_argv import from_repo_relative  # noqa: E402

EXIT_USAGE = 2
EXIT_NO_RESULT = 70
#: The end of the output handed to the recorder job as a step output (the whole output is this step's log). The
#: caller shows 24,000 characters; a job output may hold 1 MB and one environment string 128 KiB on Linux.
TAIL_BYTES = 60_000
#: The variables the workflow sets for this launcher only, and the runner's command files: no child sees them.
LANE_ONLY_ENV = frozenset({"AGENT_PYTEST_SHA", "AGENT_PYTEST_ARGS", "AGENT_PYTEST_COMMAND", "AGENT_PYTEST_WORKDIR",
                           "AGENT_PYTEST_SETUP", "GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE",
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


def run_setup(script: str, repo: Path, env: Mapping[str, str], environ: Mapping[str, str], tail: Tail) -> bool:
    """Run the consumer's setup script from the repository root; False, said, when it fails or cannot start."""
    if not script.strip():
        return True
    try:
        status = stream([trusted_which("bash", environ), "-e", "-c", script], repo, env, tail)
    except OSError as exc:
        say(f"agent-pytest: could not start setup: {exc}; no result", tail)
        return False
    if status != 0:
        say(f"agent-pytest: setup exited {status}; pytest was not started, no result", tail)
    return status == 0


def run(repo: Path, runner: str, environ: Mapping[str, str], tail: Tail) -> int | None:
    """pytest's exit status, or None when there is no result (setup failed, pytest did not start, HEAD moved)."""
    git = trusted_which("git", environ)
    tested = head_sha(repo, git)
    want = environ["AGENT_PYTEST_SHA"]
    if tested != want:
        raise ValueError(f"HEAD is {tested}, the caller asked for {want}")
    argv = string_list(environ["AGENT_PYTEST_ARGS"], "AGENT_PYTEST_ARGS")
    command = pinned_command(string_list(environ["AGENT_PYTEST_COMMAND"], "AGENT_PYTEST_COMMAND"), environ)
    env = {key: value for key, value in environ.items() if key not in LANE_ONLY_ENV}
    if not run_setup(environ.get("AGENT_PYTEST_SETUP", ""), repo, env, environ, tail):
        return None
    cwd = workdir(repo, environ.get("AGENT_PYTEST_WORKDIR", "."))
    argv = from_repo_relative(argv, repo, cwd)  # the caller sends repository-relative paths
    say(f"agent-pytest: {tested} on {runner} in {cwd}: {' '.join([*command, *argv])}", tail)
    try:
        rc = stream([*command, *argv], cwd, env, tail)
    except OSError as exc:
        say(f"agent-pytest: could not start {command[0]}: {exc}; no result", tail)
        return None
    if head_sha(repo, git) != tested:
        say(f"agent-pytest: HEAD moved from {tested} while the tested commit's code ran; no result", tail)
        return None
    return rc


def write_outputs(path: str | None, rc: int | None, tail: str) -> None:
    """Append the step outputs the recorder job reads: ``rc`` only for a result, ``tail`` always."""
    if not path:
        return
    mark = f"agent-pytest-{secrets.token_hex(16)}"  # a line the output cannot hold ends the multi-line value
    lines = ([f"rc={rc}"] if rc is not None else []) + [f"tail<<{mark}", tail, mark]
    with open(path, "a", encoding="utf-8") as sink:
        sink.write("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--runner", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    known = parser.parse_args(argv)
    tail = Tail()
    rc: int | None = None
    status = EXIT_USAGE
    try:
        rc = run(known.repo.resolve(), known.runner, os.environ, tail)
        status = EXIT_NO_RESULT if rc is None else rc
    except (KeyError, ValueError) as exc:
        say(f"agent-pytest: REFUSED: {exc}", tail)
    write_outputs(os.environ.get("GITHUB_OUTPUT"), rc, tail.text())
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
