#!/usr/bin/env python3
"""A red the pushed head INHERITS from its base is a WARN of the pre-push guard set, never a refusal.

Ported from the reference consumer's ``prepush_inherited_red.py`` (loseit-reference-2026-12/b1). With a few reds
already on the base, a guard that refused every red blocked every push, including pushes whose diff touched
nothing the red test reads.

THE SOURCE OF "RED ON THE BASE": the failing tests themselves, run again now at the merge base
(``git merge-base <base> HEAD``, a commit of the base) on a CI runner through the same exact-commit route. Not a
deploy history, which is per shard and may be a week old. The probe is never cached, so it cannot be stale.

THE RULE. The failing tests of a guard's run are INHERITED when all of these hold:
1. pytest exited 1 (tests failed): any other exit means a collection error or a crash, and nothing is waived;
2. every red is a ``FAILED`` entry: an ``ERROR`` (setup, teardown, collection) always refuses;
3. the diff touches neither a failing test's file, nor a path the guard selects, nor a ``conftest.py``, nor pytest
   configuration, nor an ``inputs`` prefix the guard declares;
4. the probe at the merge base fails the same test ids, read from a complete short summary like HEAD's (a probe with
   no result, a clipped summary, or a pass, refuses).
Anything unreadable refuses, naming it: fail closed. The WARN names the base run.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from hstack.pr_push_guards_policy import PrePushGuard

TESTS_FAILED: Final = 1
PYTEST_CONFIG: Final = ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini")
#: `<FAILED|ERROR> <node id>[ - <message>]`. A parametrized id may hold spaces inside its brackets; an id whose
#: bracket never closes is taken with the rest of the line, so it names no real test and nothing is waived on it.
_ENTRY = re.compile(r"^(FAILED|ERROR) ((?:(?! -(?: |$))[^\[])+(?:\[.*?\])?(?= -(?: |$)|$)|.+)")
_SUMMARY_HEADING = re.compile(r"^=+ short test summary info =+\s*$", re.MULTILINE)


class Run(Protocol):
    """What the route returns for one remote run (``prepush_guards.Probe``)."""

    rc: int
    sha: str
    runner: str
    url: str
    tail: str


class NoResult(RuntimeError):
    """The route could not prove a result (no runner, a refusal, an unreadable artifact); retry later."""


Dispatch = Callable[[str, list[str]], Run]


@dataclass(frozen=True)
class Judgement:
    """``warn`` is True when the red is inherited; ``detail`` is the sentence the output carries."""

    warn: bool
    detail: str


def red_entries(tail: str) -> tuple[set[str], set[str]]:
    """The ``FAILED`` and the ``ERROR`` test ids of pytest's short summary."""
    failed: set[str] = set()
    errors: set[str] = set()
    for line in tail.splitlines():
        match = _ENTRY.match(line.strip())
        if match:
            (failed if match.group(1) == "FAILED" else errors).add(match.group(2))
    return failed, errors


def merge_base(repo_root: Path, base: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo_root), "merge-base", base, "HEAD"],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise NoResult(f"git merge-base {base} HEAD exited {proc.returncode} in {repo_root}: "
                       f"{proc.stderr.strip() or '(no output)'}")
    return proc.stdout.strip()


def touched_by_diff(guard: PrePushGuard, failed: set[str], changed: tuple[str, ...]) -> str | None:
    """The first changed path that could make the red the diff's own, or None."""
    test_files = {i.split("::", 1)[0] for i in failed}
    prefixes = (*guard.pytest, *guard.inputs)
    for path in changed:
        name = path.rsplit("/", 1)[-1]
        if (path in test_files or name == "conftest.py" or name in PYTEST_CONFIG
                or any(path.startswith(p) for p in prefixes)):
            return path
    return None


def _reds(run: Run) -> tuple[set[str], str]:
    """The FAILED ids of a red run (HEAD's or the base's), or why it proves no inheritance (then no id)."""
    where = f"(run {run.url or run.runner})"
    heading = _SUMMARY_HEADING.search(run.tail)
    if heading is None:  # the route keeps a bounded tail: without the heading an earlier failure may be clipped
        return set(), f"the complete pytest short summary is unavailable {where}"
    failed, errors = red_entries(run.tail[heading.end():])
    if errors:
        return set(), f"an ERROR entry is among the reds {where}"
    if run.rc != TESTS_FAILED:
        return set(), f"pytest exit {run.rc}, not a plain test failure {where}"
    return failed, "" if failed else f"no FAILED id in the output {where}"


def _base_verdict(failed: set[str], probe: Run, origin: str) -> Judgement:
    """Inherited only when the base probe's complete summary lists exactly the same FAILED ids and no error."""
    run = probe.url or probe.runner
    if probe.rc == 0:
        return Judgement(False, f"the base probe at {origin[:7]} (run {run}) passed, so the red is not inherited")
    base_failed, why = _reds(probe)
    if why:
        return Judgement(False, f"the base probe at {origin[:7]}: {why}; not inherited")
    if failed == base_failed:
        return Judgement(True, f"red INHERITED from the base: {len(failed)} test(s) fail at HEAD and at the merge base "
                               f"{origin[:7]} (base run {run}); the push goes on")
    return Judgement(False, f"the base probe at {origin[:7]} (run {run}) failed other tests, so the red is not "
                            "inherited")


def judge_red(guard: PrePushGuard, head: Run, changed: tuple[str, ...], repo_root: Path, base: str,
              dispatch: Dispatch) -> Judgement:
    """Inherited (WARN) or the diff's own (FAIL) for a guard whose run at HEAD exited non-zero."""
    failed, why = _reds(head)
    if why:
        return Judgement(False, f"RED at {head.sha[:7]}: {why}; not judged inheritable")
    own = touched_by_diff(guard, failed, changed)
    if own:
        return Judgement(False, f"RED at {head.sha[:7]}: the diff touches {own}, so the red is the diff's own")
    try:
        origin = merge_base(repo_root, base)
        probe = dispatch(origin, sorted(failed))
    except NoResult as exc:
        return Judgement(False, f"RED at {head.sha[:7]} and the base probe gave NO result ({exc}); fail closed")
    verdict = _base_verdict(failed, probe, origin)
    return verdict if verdict.warn else Judgement(False, f"RED at {head.sha[:7]}: {verdict.detail}")
