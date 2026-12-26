#!/usr/bin/env python3
"""Run the checks a repository declares under ``pr_push.preflight_checks``, for the static preflight.

``pr_push_static_preflight.py`` calls this beside the checks hstack ships, so a repository with cheap checks of its own
declares them instead of keeping a copy of the preflight. The entry shape and what each field means are in
``hstack.pr_push_preflight_checks_policy``. Outcomes are the preflight's own:

* PASS: exit 0. A line of its output that starts with ``NOT JUDGED`` is shown under the PASS line.
* SKIP: it measures against the PR's base, and that base lacks a file it runs from. When nobody could read the base, a
  file missing from its stand-in proves nothing: the check FAILS, and the push is to be tried again.
* FAIL: another exit, a missing file it runs from, no interpreter, or a command that cannot start. The last three
  measured nothing, so they refuse the push also when the PR's base could not be read.
* NO-ANSWER: still running after the preflight's time limit.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pr_push_config import DeclaredCheck, configured_preflight_checks  # noqa: E402

if TYPE_CHECKING:
    from pr_push_static_preflight import Outcome


@dataclass(frozen=True)
class Declared:
    """One declared check, with what the preflight needs to know of it before it runs."""

    check: DeclaredCheck
    env_prefix: str
    name: str = field(init=False)
    #: Every path it needs on disk; a sparse worktree without one refuses the push instead of failing the check.
    reads: tuple[str, ...] = field(init=False)
    uses_base: bool = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", self.check.name)
        object.__setattr__(self, "reads", (*self.check.needs, *self.check.reads))
        object.__setattr__(self, "uses_base", self.check.uses_base)


def declared_checks(repo_root: Path) -> list[Declared]:
    """The checks ``repo_root`` declares; ``ConfigUnavailableError`` when its ``.hstack.yaml`` cannot be read."""
    checks, env_prefix = configured_preflight_checks(repo_root)
    return [Declared(check, env_prefix) for check in checks]


def interpreter(repo_root: Path, relative: str, env_prefix: str) -> tuple[Path | None, str]:
    """(the interpreter, where it was looked for): this worktree's, else the shared checkout's."""
    variable = f"{env_prefix}_REPO"
    shared = os.environ.get(variable, "")
    places = [repo_root / relative, *([Path(shared) / relative] if shared else [])]
    looked = ", ".join(map(str, places)) + ("" if shared else f" (${variable} is not set)")
    return next((place for place in places if os.access(place, os.X_OK)), None), looked


def missing_at(repo_root: Path, base: str, paths: Sequence[str]) -> list[str]:
    """The ``paths`` the tree of ``base`` lacks; an unreadable tree raises, it never reads as "nothing missing"."""
    if not paths:
        return []
    argv = ["git", "-C", str(repo_root), "ls-tree", "-r", "--full-tree", "--name-only", "-z", base, "--", *paths]
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-tree {base} exited {proc.returncode}: {proc.stderr.strip()[:300]}")
    present = set(proc.stdout.split("\0"))
    return [path for path in paths if path not in present]


def _argv(repo_root: Path, declared: Declared, base: str) -> list[str]:
    """Its command with the placeholders filled; ``RuntimeError`` when a file or the interpreter is missing."""
    absent = [path for path in declared.check.needs if not (repo_root / path).is_file()]
    if absent:
        raise RuntimeError(f"it runs from {', '.join(absent)}, missing from this checkout")
    python = ""
    if declared.check.python:
        found, looked = interpreter(repo_root, declared.check.python, declared.env_prefix)
        if found is None:
            raise RuntimeError(f"no interpreter to run it: looked at {looked}")
        python = str(found)
    return [part.replace("{base}", base).replace("{python}", python) for part in declared.check.command]


def run_one(repo_root: Path, declared: Declared, base: str, unanswered: str = "") -> Outcome:
    """One check's outcome; ``unanswered`` says why ``base`` only stands in for a PR base nobody could read."""
    from pr_push_static_preflight import CHECK_TIMEOUT_SECONDS, Outcome, output_excerpt  # it imports this module

    started = time.monotonic()
    where, argv = repo_root / declared.check.cwd, list(declared.check.command)

    def outcome(status: str, reason: str, output: str = "", ran: bool = True) -> Outcome:
        reproduce = f"cd {shlex.quote(str(where))} && {shlex.join(argv)}"
        return Outcome(declared.name, status, time.monotonic() - started,
                       f"{reason}\n{output_excerpt(output)}\n      reproduce: {reproduce}\n"
                       f"      remedy: {declared.check.remedy}", started=ran)

    try:
        gone = missing_at(repo_root, base, declared.check.needs) if declared.uses_base else []
        if gone and unanswered:  # the real base may hold it, so no skip: the caller turns this into "push again"
            return outcome("FAIL", f"{', '.join(gone)} is not on {base}, and the PR's own base could not be read")
        if gone:
            return Outcome(declared.name, "SKIP", 0.0, f"{', '.join(gone)} is not on the PR's base, so it owes nothing")
        argv = _argv(repo_root, declared, base)
        proc = subprocess.run(argv, cwd=str(where), capture_output=True, text=True, check=False,
                              timeout=CHECK_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return outcome("NO-ANSWER", f"no answer in {CHECK_TIMEOUT_SECONDS} s, so its result is unknown (busy host?)")
    except (OSError, RuntimeError) as exc:
        return outcome("FAIL", f"could not run: {type(exc).__name__}: {exc}", ran=False)
    if proc.returncode != 0:
        return outcome("FAIL", f"exit {proc.returncode}", f"{proc.stdout}\n{proc.stderr}")
    unjudged = "\n".join(line for line in proc.stdout.splitlines() if line.startswith("NOT JUDGED"))
    return Outcome(declared.name, "PASS", time.monotonic() - started,
                   f"\n{output_excerpt(unjudged)}" if unjudged else "")


def run_declared(repo_root: Path, checks: Sequence[Declared], base: str, unanswered: str = "") -> list[Outcome]:
    """Every declared check's outcome, in the order declared; they run beside each other."""
    if not checks:
        return []
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(lambda declared: run_one(repo_root, declared, base, unanswered), checks))
