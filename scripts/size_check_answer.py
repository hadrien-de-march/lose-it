"""What the size check says about one range of commits, asked once and kept.

``size_merge_gate.py`` (a merge) and ``size_push_gate.py`` (a push) both obey ``check_function_size_cap.py``, run from
beside this file, by name: exit 0 passes, 1 refuses, anything else is no answer. An answer is kept in
``<git common dir>/hstack-size-gate/``, under a key made of the two commits, the pull request's text, the scripts
beside this one and ``ON_MAIN``, so it never outlives the check that gave it. A refusal that rests on a render that
could not be made is not kept: the next attempt may reach the release tag this one missed.

Sizes only: ``HSTACK_SIZE_LIMITS_ONLY=1`` tells the check to leave out its limits on added comments and its search for
residue, which stay with the CI ``quality`` job.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

#: Not resolved through a symlink: the scripts beside THIS path are the checkout's own.
HERE = Path(os.path.abspath(__file__)).parent
CHECK = HERE / "check_function_size_cap.py"
GIT_SECONDS = 120
#: Set to 1 by ``size_main_check.py``: the check then obeys no line that lets a size through.
ON_MAIN = "HSTACK_SIZE_ON_MAIN"
KEPT_DAYS = 30
#: ``NOT_MADE`` of ``function_size_cap_render.py``. Not imported: a repository may keep its own check without that file.
UNSETTLED = "the trusted render could not be made"


class NoAnswer(Exception):
    """The limits could not be judged; the message names the step and its error."""


class Answer(NamedTuple):
    refuses: bool
    text: str


def git(root: Path, *args: str, given: str = "") -> str:
    """What git prints; ``given`` is its stdin."""
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False,
                              timeout=GIT_SECONDS, input=given)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise NoAnswer(f"`git {' '.join(args)}` did not finish: {error}") from error
    if done.returncode != 0:
        raise NoAnswer(f"`git {' '.join(args)}` failed (exit {done.returncode}): {done.stderr.strip()}")
    return done.stdout.strip()


def _scripts_state() -> str:
    rows = []
    for path in sorted(HERE.glob("*.py")):
        stat = path.stat()
        rows.append(f"{path} {stat.st_size} {stat.st_mtime_ns}")
    return "\n".join(rows)


def _kept_file(root: Path, base: str, head: str, body: str) -> Path:
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    key = "\0".join((base, head, body, _scripts_state(), os.environ.get(ON_MAIN, "")))
    return common / "hstack-size-gate" / f"{hashlib.sha256(key.encode('utf-8', 'surrogatepass')).hexdigest()}.json"


def _read_kept(path: Path) -> Answer | None:
    try:
        kept = json.loads(path.read_text(encoding="utf-8"))
        refuses, text = kept["refuses"], kept["text"]
        if not isinstance(refuses, bool) or not isinstance(text, str):
            raise ValueError(f"refuses={refuses!r} is not true or false, or the text is no text")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"size-gate: NOTE {path} is not an answer, measuring again: {error}", file=sys.stderr)
        return None
    return Answer(refuses, text)


def _keep(path: Path, answer: Answer) -> None:
    """Write the answer whole or not at all, and drop those older than ``KEPT_DAYS``."""
    try:
        path.parent.mkdir(exist_ok=True)
        partial = path.with_suffix(f".{os.getpid()}")
        partial.write_text(json.dumps(answer._asdict()), encoding="utf-8")
        partial.replace(path)
        for old in path.parent.iterdir():
            if old.stat().st_mtime < time.time() - KEPT_DAYS * 86400:
                old.unlink(missing_ok=True)
    except OSError as error:
        print(f"size-gate: NOTE the answer could not be kept, the next attempt measures again: {error}",
              file=sys.stderr)


def _ask(root: Path, base: str, head: str, body: str, seconds: float) -> Answer:
    given = {"PR_BODY": body, "HSTACK_SIZE_LIMITS_ONLY": "1"}
    command = [sys.executable, str(CHECK), "--repo-root", str(root), "--base", base, "--head", head]
    try:  # python reports a syntax error of the script itself with exit 1 and no traceback: a refusal, by its looks
        compile(CHECK.read_bytes(), str(CHECK), "exec", dont_inherit=True)
    except (OSError, SyntaxError, ValueError) as error:
        raise NoAnswer(f"{CHECK.name} cannot be read as Python: {error}") from error
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=seconds,
                              stdin=subprocess.DEVNULL, env={**os.environ, **given})
    except (OSError, subprocess.TimeoutExpired) as error:
        raise NoAnswer(f"{CHECK.name} did not finish: {error}") from error
    text = (done.stdout + done.stderr).replace("::error::", "").replace("::warning::", "").strip()
    if done.returncode not in (0, 1) or (done.returncode == 1 and "Traceback (most recent call last)" in done.stderr):
        raise NoAnswer(f"{CHECK.name} broke (exit {done.returncode}):\n{text}")
    return Answer(done.returncode == 1, text)


def answer_for(root: Path, base: str, head: str, body: str, *, seconds: float) -> Answer:
    """The check's own answer for ``base..head``; ``body`` reaches it as ``PR_BODY``. Raises :class:`NoAnswer`."""
    kept_file = _kept_file(root, base, head, body)
    answer = _read_kept(kept_file)
    if answer is None:
        answer = _ask(root, base, head, body, seconds)
        if not (answer.refuses and UNSETTLED in answer.text):
            _keep(kept_file, answer)
    return answer
