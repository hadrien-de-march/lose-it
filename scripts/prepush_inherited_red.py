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
4. the probe at the merge base, run with the guard's own pytest options, fails the same test ids, read from a complete
   short summary like HEAD's (a probe with no result, a clipped summary, or a pass, refuses);
5. each of those tests fails THE SAME WAY in both runs (loseit-reference-2026-12/n25): the same places
   (``tests/test_x.py:12: ...``) and the same error lines (``E ...``), in order, of its section of pytest's
   ``FAILURES``. The same id is not enough: a diff can break a test the base already fails, in another place.
   What two runs of one failure never share is masked (``_MASKS``) and nothing else. A test with no readable section
   (clipped, ``--tb=no``, ``line`` or ``native``, or two failing tests of one name) has no signature, and refuses.
   The lines are compared as pytest prints them: a difference pytest itself leaves out of them is not seen.
Anything unreadable refuses, naming it: fail closed. The WARN names the base run.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from itertools import zip_longest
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
#: An object's repr: ``<T at 0x7f..>``, also with one ``<..>`` inside it, as in ``<function f.<locals>.g at 0x7f..>``.
_REPR = re.compile(r"<(?=[^\s<>])(?:[^<>]|<[^<>]*>)*>")
#: In a repr, a quoted text (the only group) or an address.
_QUOTED_OR_ADDRESS = re.compile(r"""('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")|\bat 0x[0-9a-fA-F]+""")


def _masked_repr(shown: re.Match[str]) -> str:
    """The repr without its addresses. A text it quotes is a value (``<E.BAD: 'invalid byte at 0x10'>``) and stays, but
    for the reprs in that text."""
    return _QUOTED_OR_ADDRESS.sub(lambda part: _REPR.sub(_masked_repr, part[1]) if part[1] else "at 0x?", shown[0])


#: The address in an object's repr, pytest's numbered temporary folder, xdist workers, and the folder the runner works
#: in. A hexadecimal number anywhere else (``invalid byte at 0x10``) is a value: two of them are two failures.
_MASKS: Final[tuple[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...]] = (
    (_REPR, _masked_repr),
    (re.compile(r"pytest-of-[^/\s]+/pytest-\d+"), "pytest-of-?/pytest-?"),
    (re.compile(r"\bgw\d+\b"), "gw?"),
    (re.compile(r"/[^\s'\":]*/_work/"), "?/_work/"),
)
_RULE = re.compile(r"^=+ (.+?) =+$")
#: A failure's header, ``____ TestC.test_x[p] ____``. The long traceback's ``_ _ _ _`` between two frames is not one.
_HEADER = re.compile(r"^_+ (?=.*[^_ ])(.+?) _+$")
_CAPTURED = re.compile(r"^-+ .+ -+$")
_PLACE = re.compile(r"^\S[^:]*\.py:\d+:(?: |$)")
_ERROR_LINE = re.compile(r"^E(?: |$)")
#: Characters of one line a refusal quotes, around the first one that differs.
_QUOTED = 200

#: How one test failed: the masked place and error lines of its section, in order.
Signature = tuple[str, ...]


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


def failure_sections(output: str) -> dict[str, list[Signature]]:
    """The signature of each section under pytest's ``FAILURES`` title, by header name.

    A captured-output block ends a signature: it is log text, not the failure."""
    found: dict[str, list[list[str]]] = {}
    inside = False
    current: list[str] | None = None
    for line in output.split("\n"):  # LF only: str.splitlines also cuts an error line at a form feed or U+2028
        rule = _RULE.match(line)
        header = _HEADER.match(line) if inside else None
        if rule:
            inside, current = rule.group(1) == "FAILURES", None
        elif header:
            current = []
            found.setdefault(header.group(1), []).append(current)
        elif _CAPTURED.match(line):
            current = None
        elif current is not None and (_ERROR_LINE.match(line) or _PLACE.match(line)):
            for pattern, masked in _MASKS:
                line = pattern.sub(masked, line)
            current.append(line)
    return {name: [tuple(lines) for lines in sections] for name, sections in found.items()}


def _node_name(header: str) -> str:
    """``TestC.test_x[a.b]``, a section's header, as its node id writes it: ``TestC::test_x[a.b]``."""
    name, bracket, parameters = header.partition("[")
    return name.replace(".", "::") + bracket + parameters


def signatures(output: str, failed: set[str]) -> dict[str, Signature]:
    """How each of ``failed`` failed. An id is left out unless exactly one section is its own, holding at least one
    place and one error line: without both, two different failures could read as one."""
    by_name = {_node_name(header): found for header, found in failure_sections(output).items()}
    read: dict[str, Signature] = {}
    for node_id in failed:
        found = by_name.get(node_id.partition("::")[2], [])
        if len(found) == 1 and any(map(_PLACE.match, found[0])) and any(map(_ERROR_LINE.match, found[0])):
            read[node_id] = found[0]
    return read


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


def _reds(run: Run) -> tuple[dict[str, Signature], str]:
    """How each FAILED test of a red run (HEAD's or the base's) failed, or why it proves no inheritance (then none)."""
    where = f"(run {run.url or run.runner})"
    heading = _SUMMARY_HEADING.search(run.tail)
    if heading is None:  # the route keeps a bounded tail: without the heading an earlier failure may be clipped
        return {}, f"the complete pytest short summary is unavailable {where}"
    failed, errors = red_entries(run.tail[heading.end():])
    if errors:
        return {}, f"an ERROR entry is among the reds {where}"
    if run.rc != TESTS_FAILED:
        return {}, f"pytest exit {run.rc}, not a plain test failure {where}"
    if not failed:
        return {}, f"no FAILED id in the output {where}"
    read = signatures(run.tail[:heading.start()], failed)
    unread = sorted(failed - read.keys())
    if unread:
        return {}, (f"the place and error lines of {len(unread)} failing test(s), {unread[0]} first, cannot be read in "
                    f"the output {where}")
    return read, ""


def _difference(node_id: str, head: Signature, base: Signature) -> str:
    """The first line where two failures of one test part, as a refusal quotes it: of a long line, the part around the
    first character that differs, so that the two quotes are never the same."""
    ours, theirs = next(pair for pair in zip_longest(head, base, fillvalue="(nothing more)") if pair[0] != pair[1])
    at = next(index for index, pair in enumerate(zip_longest(ours, theirs)) if pair[0] != pair[1])
    start = max(0, at - _QUOTED // 2)
    mark = "..." if start else ""
    head_part, base_part = (mark + line[start:start + _QUOTED] for line in (ours, theirs))
    return f"{node_id}: HEAD {head_part!r}, base {base_part!r}"


def _base_verdict(failed: dict[str, Signature], probe: Run, origin: str) -> Judgement:
    """Inherited only when the base probe fails exactly the same tests, each the same way, and has no error."""
    run = probe.url or probe.runner
    if probe.rc == 0:
        return Judgement(False, f"the base probe at {origin[:7]} (run {run}) passed, so the red is not inherited")
    base_failed, why = _reds(probe)
    if why:
        return Judgement(False, f"the base probe at {origin[:7]}: {why}; not inherited")
    if failed.keys() != base_failed.keys():
        return Judgement(False, f"the base probe at {origin[:7]} (run {run}) failed other tests, so the red is not "
                                "inherited")
    changed = [node_id for node_id in sorted(failed) if failed[node_id] != base_failed[node_id]]
    if changed:
        first = _difference(changed[0], failed[changed[0]], base_failed[changed[0]])
        return Judgement(False, f"the base probe at {origin[:7]} (run {run}) fails {len(changed)} of these tests in "
                                f"another way, so the red is not inherited ({first})")
    return Judgement(True, f"red INHERITED from the base: {len(failed)} test(s) fail the same way at HEAD and at the "
                           f"merge base {origin[:7]} (base run {run}); the push goes on")


def _options(argv: tuple[str, ...]) -> list[str]:
    """The options of a guard's selection. The probe needs them: ``--tb`` alone changes how a failure is printed."""
    from agent_pytest_argv import positional_indexes  # on demand: a repository with no guard may not ship it

    paths = set(positional_indexes(list(argv)))
    return [arg for index, arg in enumerate(argv) if index not in paths]


def judge_red(guard: PrePushGuard, head: Run, changed: tuple[str, ...], repo_root: Path, base: str,
              dispatch: Dispatch) -> Judgement:
    """Inherited (WARN) or the diff's own (FAIL) for a guard whose run at HEAD exited non-zero."""
    failed, why = _reds(head)
    if why:
        return Judgement(False, f"RED at {head.sha[:7]}: {why}; not judged inheritable")
    own = touched_by_diff(guard, set(failed), changed)
    if own:
        return Judgement(False, f"RED at {head.sha[:7]}: the diff touches {own}, so the red is the diff's own")
    try:
        origin = merge_base(repo_root, base)
        probe = dispatch(origin, [*sorted(failed), *_options(guard.pytest)])
    except NoResult as exc:
        return Judgement(False, f"RED at {head.sha[:7]} and the base probe gave NO result ({exc}); fail closed")
    verdict = _base_verdict(failed, probe, origin)
    return verdict if verdict.warn else Judgement(False, f"RED at {head.sha[:7]}: {verdict.detail}")
