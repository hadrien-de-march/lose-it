"""Revert proof, the plan: the tests a pull request adds or changes, and the source files to put back to its merge base.

``scripts/revert_proof.py`` runs the tests this module selects twice, on the pull request's head and on the same
checkout with its source files put back to the merge base, and reports every test that passes both times: such a test
would still pass with the change it names reverted.

Selection, from ``git diff <merge base> <head>`` (renames split into a delete and an add):

* a **test function** is a module-level ``def test*`` or a ``Test*`` class's ``def test*`` in a ``test_*.py`` file
  under one of the test roots, whose lines (decorators included) meet the lines the pull request adds or changes. A
  test whose code stood in a test file the pull request changes, moves or deletes was only moved or reworded (comments,
  docstrings, line breaks): not selected, because it says nothing new about the source;
* a **source file** is every changed file outside the test side; the test side is every path under a test root or a
  ``tests/`` folder, every ``test_*.py`` and every ``conftest.py``, and it keeps its head version in both runs;
* a test carrying the comment ``# revert-proof: exempt <reason>`` (in its body, on a decorator line or on the line just
  above it) may pass on the reverted source, for example because it only adds coverage of existing behaviour. A marker
  with no reason is no exemption, and is reported as such. The same words in a string are no marker.

Guard tests: tests/test_revert_proof.py
"""

from __future__ import annotations

import ast
import io
import re
import subprocess
import tokenize
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

TEST_SIDE = re.compile(r"(?:^|/)tests/|(?:^|/)test_[^/]+\.py$|(?:^|/)conftest\.py$")
EXEMPT = re.compile(r"#\s*revert-proof:\s*exempt\b(?P<reason>.*)$")
#: A removed line that opens another definition: the lines above it did not change.
DEFINITION = re.compile(r"\s*(?:@|(?:async\s+def|def|class)\s)")
#: One git call's time limit. The slowest are the diffs, seconds long on a full history.
GIT_SECONDS = 300
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,(?P<count>\d+))? @@")


class RevertProofError(RuntimeError):
    """A git read, a parse or a run that gives no result; the message names the command or file and the cause."""


@dataclass(frozen=True)
class Layout:
    """Where the repository keeps its tests: ``roots`` from the repository root, ``workdir`` where pytest starts."""

    roots: tuple[str, ...]
    workdir: str = "."

    def is_test_file(self, path: str) -> bool:
        name = PurePosixPath(path).name
        return (name.startswith("test_") and name.endswith(".py")
                and any(root == "." or path.startswith(root + "/") for root in self.roots))

    def is_test_side(self, path: str) -> bool:
        return bool(TEST_SIDE.search(path)) or any(path.startswith(root + "/") for root in self.roots)

    def from_workdir(self, path: str) -> str:
        """``path`` as pytest names it, relative to ``workdir``."""
        if self.workdir == ".":
            return path
        if not path.startswith(self.workdir + "/"):
            raise RevertProofError(f"{path} is outside the pytest working directory {self.workdir}")
        return path[len(self.workdir) + 1:]


@dataclass(frozen=True)
class Change:
    """One changed path: ``A`` added, ``M`` modified, ``D`` deleted (a rename arrives as D + A)."""

    status: str
    path: str


@dataclass(frozen=True)
class SelectedTest:
    """One new or changed test function; ``nodeid`` is relative to the pytest working directory."""

    nodeid: str
    exempt_reason: str = ""
    marker_without_reason: bool = False


@dataclass(frozen=True)
class Plan:
    """What the proof runs (``tests``) and what it reverts (``sources``), between ``base`` and ``head``.

    ``other_tests`` are the changed ``test_*.py`` files outside the test roots: never run, named in the summary.
    """

    base: str
    head: str
    tests: tuple[SelectedTest, ...]
    sources: tuple[Change, ...]
    other_tests: tuple[str, ...] = ()


def git(repo: Path, *args: str) -> str:
    """``git -C repo args``; a non-zero exit or a timeout raises naming the command and the cause.

    In a session of its own: an interrupt from the keyboard reaches the whole foreground group, and must not end the
    checkout that brings the head's files back.
    """
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False,
                                timeout=GIT_SECONDS, start_new_session=True)
    except subprocess.TimeoutExpired as exc:
        raise RevertProofError(f"`git {' '.join(args)}` in {repo} gave no answer in {GIT_SECONDS} s") from exc
    if result.returncode != 0:
        raise RevertProofError(f"`git {' '.join(args)}` in {repo} exited {result.returncode}: "
                               f"{result.stderr.strip()[:400]}")
    return result.stdout


def changes(repo: Path, base: str, head: str) -> list[Change]:
    """Every path ``head`` changes against ``base``, renames split into a delete and an add."""
    out = git(repo, "diff", "--name-status", "--no-renames", "-z", base, head)
    fields = [field for field in out.split("\0") if field]
    if len(fields) % 2:
        raise RevertProofError(f"`git diff --name-status -z {base} {head}` printed an odd field count {len(fields)}")
    pairs = [(fields[i], fields[i + 1]) for i in range(0, len(fields), 2)]
    unknown = sorted({status for status, _ in pairs} - {"A", "M", "D", "T"})
    if unknown:
        raise RevertProofError(f"`git diff --name-status {base} {head}` printed unhandled status(es) {unknown}")
    return [Change("M" if status == "T" else status, path) for status, path in pairs]


def added_lines(repo: Path, base: str, head: str, path: str) -> set[int]:
    """The head-side line numbers the diff adds or changes in ``path``.

    A pure deletion marks the line before it, unless its first line of code is a definition or a decorator: a test
    deleted whole does not change the test above it.
    """
    lines: set[int] = set()
    above = 0  # the line above a pure deletion whose first line of code is not read yet
    # Split on "\n" alone, as git and Python count lines: ``splitlines`` also breaks at a form feed.
    for raw in git(repo, "diff", "-U0", "--no-renames", "--no-ext-diff", base, head, "--",
                   f":(literal){path}").split("\n"):
        match = HUNK.match(raw)
        if match is not None:
            start, count = int(match["start"]), int(match["count"] or "1")
            lines.update(range(start, start + count))
            above = 0 if count else max(start, 1)
        elif above and raw.startswith("-") and raw[1:].strip() and not raw[1:].lstrip().startswith("#"):
            if not DEFINITION.match(raw[1:]):
                lines.add(above)
            above = 0
    return lines


def _comments(text: str) -> dict[int, str]:
    """The comment of each line of ``text`` that has one, by line number (1-based)."""
    return {token.start[0]: token.string for token in tokenize.generate_tokens(io.StringIO(text).readline)
            if token.type == tokenize.COMMENT}


def _marker(comments: dict[int, str], first: int, last: int) -> tuple[str, bool]:
    """(reason, marker without a reason) from the exempt marker on lines ``first - 1`` to ``last`` (1-based)."""
    for line in range(first - 1, last + 1):
        match = EXEMPT.search(comments.get(line, ""))
        if match is not None:
            reason = match["reason"].strip(" :-\t")
            return reason, not reason
    return "", False


def _test_nodes(tree: ast.Module) -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """(id suffix, node) for every module-level test function and every ``Test*`` class's test method."""
    found: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            found.append((node.name, node))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            found.extend((f"{node.name}::{item.name}", item) for item in node.body
                         if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and item.name.startswith("test"))
    return found


def _code(test: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """What ``test`` does, decorators included: its syntax tree without comments, docstrings and line breaks."""
    for node in ast.walk(test):
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and ast.get_docstring(node, clean=False) is not None):
            del node.body[0]
    return ast.dump(test)


def _located(path: str, text: str) -> Iterator[tuple[str, int, int, str]]:
    """(id suffix, first line, last line, code) of every test of ``text``, decorators included."""
    for suffix, node in _test_nodes(ast.parse(text, filename=path)):
        first = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
        yield suffix, first, node.end_lineno or node.lineno, _code(node)


def base_tests(repo: Path, base: str, changed: list[Change], layout: Layout) -> set[tuple[str, str]]:
    """(id suffix, code) of every test the changed test files held at ``base``."""
    held: set[tuple[str, str]] = set()
    for change in changed:
        if change.status == "A" or not layout.is_test_file(change.path):
            continue
        try:
            held.update((suffix, code) for suffix, _, _, code
                        in _located(change.path, git(repo, "show", f"{base}:{change.path}")))
        except SyntaxError as exc:  # why: without the old text its tests are judged as new, the stricter reading
            print(f"revert-proof: {change.path} does not parse at the merge base ({exc.msg}); its tests count as new")
    return held


def changed_tests(path: str, text: str, touched: set[int], rel: str = "",
                  moved: frozenset[tuple[str, str]] = frozenset()) -> list[SelectedTest]:
    """The test functions of ``path`` (head text) whose lines, decorators included, meet ``touched``.

    ``rel`` is the path as pytest names it, when that differs from ``path``; a test of ``moved`` is left out.
    """
    try:
        located, comments = list(_located(path, text)), _comments(text)
    except (SyntaxError, tokenize.TokenError) as exc:
        raise RevertProofError(f"{path}: the head version does not parse: {exc}") from exc
    found: list[SelectedTest] = []
    for suffix, first, last, code in located:
        if touched.isdisjoint(range(first, last + 1)) or (suffix, code) in moved:
            continue
        reason, bare = _marker(comments, first, last)
        found.append(SelectedTest(f"{rel or path}::{suffix}", reason, bare))
    return found


@dataclass(frozen=True)
class StandingTest:
    """What one test function does (:func:`_code`) and the reason of its exempt marker, "" without one."""

    code: str
    exempt_reason: str


def standing_tests(path: str, text: str) -> dict[str, StandingTest]:
    """Every test of ``text`` by its id suffix; the platform board compares two versions of one file with it."""
    try:
        located, comments = list(_located(path, text)), _comments(text)
    except (SyntaxError, tokenize.TokenError) as exc:
        raise RevertProofError(f"{path} does not parse: {exc}") from exc
    return {suffix: StandingTest(code, _marker(comments, first, last)[0]) for suffix, first, last, code in located}


def build(repo: Path, layout: Layout, base_ref: str, head_ref: str = "HEAD") -> Plan:
    """The plan for ``head_ref`` against its merge base with ``base_ref``."""
    head = git(repo, "rev-parse", "--verify", f"{head_ref}^{{commit}}").strip()
    base = git(repo, "merge-base", base_ref, head).strip()
    tests: list[SelectedTest] = []
    sources: list[Change] = []
    other: list[str] = []
    changed = changes(repo, base, head)
    moved = frozenset(base_tests(repo, base, changed, layout))
    for change in changed:
        path = change.path
        if not layout.is_test_side(path):
            sources.append(change)
        elif change.status != "D" and layout.is_test_file(path):
            touched = added_lines(repo, base, head, path)
            text = git(repo, "show", f"{head}:{path}")
            tests.extend(changed_tests(path, text, touched, layout.from_workdir(path), moved))
        elif change.status != "D" and PurePosixPath(path).name.startswith("test_") and path.endswith(".py"):
            other.append(path)
    return Plan(base, head, tuple(tests), tuple(sources), tuple(other))
