"""Which long functions a change may move to another file as they are.

A long function that moves keeps its size when both hold:

* ``function_size_cap_relocations.py`` finds it once in its new place, with the same name and code, and gone from the
  old one;
* its old file lost at least as much code as the long functions that left it, so the room they made is not filled
  again.

The code of a file is counted without blank lines, comments, docstrings, imports and ``__all__``: a file that is split
must import back what left it, and that is not new code. A file git reports as renamed is still the same file. The new
file has no allowance: it obeys the file cap.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from typing import NamedTuple

from function_size_cap import _walk_functions, executable_lines, violates_function_cap
from function_size_cap_git import WORKING_TREE, GitError, _git, read_revisions, z_fields
from function_size_cap_relocations import RelocationDebt, Snapshot

#: The search over all of this repository took 0.4 seconds on 27 December 2026.
SEARCH_SECONDS = 60
_DOCUMENTED = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
#: What runs code or binds a name inside an expression: an ``__all__`` or a condition with one is not wiring.
_WORK = (ast.Call, ast.NamedExpr, ast.Lambda, ast.comprehension, ast.Await, ast.Yield, ast.YieldFrom)


class LongFunction(NamedTuple):
    """One function over the cap in one revision of one file."""

    path: str
    unit: str
    count: int
    node: ast.stmt
    code: int  #: its lines of code, imports not counted

    def same_code(self, other: LongFunction) -> bool:
        return self.unit == other.unit and ast.dump(self.node) == ast.dump(other.node)


def _is_wiring(node: ast.AST) -> bool:
    """An import, a condition that holds only imports (``if TYPE_CHECKING:``), or a statement that sets ``__all__``;
    none of them when any part of it does work: its value, its test, its annotation."""
    if isinstance(node, ast.If):
        wiring = all(isinstance(child, ast.Import | ast.ImportFrom) for child in [*node.body, *node.orelse])
    elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        wiring = all(isinstance(target, ast.Name) and target.id == "__all__" for target in targets)
    else:
        wiring = isinstance(node, ast.Import | ast.ImportFrom)
    return wiring and not any(isinstance(child, _WORK) for child in ast.walk(node))


def _lines_of(node: ast.stmt) -> range:
    """Every line of a statement; for one that holds other statements, the line it starts on."""
    return range(node.lineno, (node.lineno if hasattr(node, "body") else node.end_lineno or node.lineno) + 1)


def _free_lines(parent: ast.AST) -> set[int]:
    """The lines under ``parent`` that hold only docstrings, imports and ``__all__``: code beside one still counts."""
    free: set[int] = set()
    exempt: set[ast.AST] = set()
    for node in ast.walk(parent):
        documented = isinstance(node, _DOCUMENTED) and ast.get_docstring(node, clean=False) is not None
        unit = node.body[0] if documented and isinstance(node, _DOCUMENTED) else node
        if isinstance(unit, ast.stmt) and (unit is not node or _is_wiring(node)):
            exempt.add(unit)
            free.update(range(unit.lineno, (unit.end_lineno or unit.lineno) + 1))
    code = (node for node in ast.walk(parent) if isinstance(node, ast.stmt) and node not in exempt)
    return free.difference(*map(_lines_of, code))


def _code_lines(node: ast.Module | ast.stmt, lines: list[str]) -> int:
    """The lines of code of one function, or of a whole file for its module node."""
    first, last = (1, len(lines)) if isinstance(node, ast.Module) else (node.lineno, node.end_lineno or node.lineno)
    free = _free_lines(node)
    return sum(1 for number in range(first, last + 1)
               if number not in free and (line := lines[number - 1].strip()) and not line.startswith("#"))


def _file_code(text: str | None) -> int:
    return _code_lines(ast.parse(text), text.split("\n")) if text else 0


def _long_functions(path: str, text: str | None, cap: int) -> list[LongFunction]:
    """Every function of the file over the cap; none for a base that does not parse, which the gate itself reports."""
    try:
        tree = ast.parse(text or "", filename=path)
    except SyntaxError:
        return []
    lines = (text or "").split("\n")
    return [LongFunction(path, unit, count, node, _code_lines(node, lines))
            for unit, node in _walk_functions(tree, prefix="")
            if violates_function_cap(count := executable_lines(node, source_lines=lines), path=path, cap=cap)]


def _has_long(debt: RelocationDebt, path: str) -> bool:
    return any(body.over_cap for bodies in debt.heads[path].values() for body in bodies)


def _added(row: Snapshot, cap: int) -> list[LongFunction]:
    """The long functions of a file that were not long in it before."""
    had = {unit.unit for unit in _long_functions(row.base_path, row.base_text, cap)}
    return [unit for unit in _long_functions(row.path, row.head_text, cap) if unit.unit not in had]


def _identifiers(node: ast.AST) -> set[str]:
    """The names the code of ``node`` uses, which every copy of it uses too, however it is laid out."""
    fields = [getattr(child, field, None) for child in ast.walk(node) for field in ("id", "attr", "arg")]
    return {name for name in fields if isinstance(name, str) and name.isascii()}


class Unchanged(NamedTuple):
    """The files a change does not touch: read only to say which of them a refused function was copied from."""

    repo: Path
    base: str
    head: str

    def _files_that_may_hold(self, unit: LongFunction) -> list[str]:
        name = unit.unit.rpartition(".")[2]
        rarest = max(_identifiers(unit.node), key=len, default=name)
        command = ["git", "-C", str(self.repo), "grep", "-z", "-l", "-F", "--all-match", "-e", f"def {name}",
                   "-e", rarest, self.base, "--", "*.py"]
        try:
            done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=SEARCH_SECONDS)
        except subprocess.TimeoutExpired as error:
            raise GitError(f"`{' '.join(command)}` took more than {SEARCH_SECONDS} seconds") from error
        if done.returncode not in (0, 1) or done.stderr:  # 1: no file has it
            raise GitError(f"`{' '.join(command)}` failed (exit {done.returncode}): {done.stderr.strip()}")
        paths = [found.removeprefix(f"{self.base}:") for found in z_fields(done.stdout)]
        head = [] if self.head == WORKING_TREE else [self.head]
        if not paths:
            return []
        changed = z_fields(_git(self.repo, "diff", "-z", "--name-only", self.base, *head, "--", *paths))
        return [path for path in paths if path not in changed]

    def holder(self, unit: LongFunction) -> str | None:
        """The first untouched file with the same function: same name, same code. Raises when none was found and a file
        that may hold it could not be parsed."""
        code = ast.dump(unit.node)
        unread: list[str] = []
        for path, text in read_revisions(self.repo, self.base, self._files_that_may_hold(unit)).items():
            try:
                functions = _walk_functions(ast.parse(text, filename=path), prefix="")
            except SyntaxError as error:
                unread.append(f"{path}: {error}")
                continue
            if any(name == unit.unit and ast.dump(node) == code for name, node in functions):
                return path
        if unread:
            raise GitError(f"files that may hold it could not be parsed: {'; '.join(unread)}")
        return None


class MovedFunctions:
    """The long functions a file has and had not before, and which of them moved there and may keep their size."""

    def __init__(self, snapshots: list[Snapshot], cap: int, unchanged: Unchanged) -> None:
        self._unchanged = unchanged
        debt = RelocationDebt(snapshots, cap)  # it also refuses a head that does not parse
        self._sources = {row.base_path: row for row in snapshots}
        self._new = {(unit.path, unit.unit): unit for row in snapshots if _has_long(debt, row.path)
                     for unit in _added(row, cap)}
        self._old = [unit for path, row in self._sources.items() for unit in _long_functions(path, row.base_text, cap)
                     ] if self._new else []
        self._reasons: dict[tuple[str, str], str | None] = {}
        came: dict[str, list[LongFunction]] = {}
        for (path, name), unit in self._new.items():
            if debt.excuses(path, name):
                came.setdefault(self._left(unit), []).append(unit)
        for source, units in came.items():
            self._settle(source, units)

    def _codes_now(self, unit: LongFunction) -> list[str]:
        """The code of every function of that name in the old file of ``unit``, as the change leaves it."""
        tree = ast.parse(self._sources[unit.path].head_text or "")
        return [ast.dump(node) for name, node in _walk_functions(tree, prefix="") if name == unit.unit]

    def _gone(self, unit: LongFunction) -> bool:
        """Whether the old file of ``unit`` no longer has a function of that name."""
        return not self._codes_now(unit)

    def _left(self, moved: LongFunction) -> str:
        """The old file ``moved`` left. Each old function answers for one new place."""
        source = next(unit for unit in self._old if unit.same_code(moved) and self._gone(unit))
        self._old.remove(source)
        return source.path

    def _settle(self, source: str, units: list[LongFunction]) -> None:
        """Allow the functions that left ``source`` when it lost at least their code, else none of them."""
        row = self._sources[source]
        names = {unit.unit for unit in units}
        # A nested function left inside its parent: its lines are its parent's.
        whole = [unit for unit in units if not any(unit.unit.startswith(f"{name}.") for name in names)]
        left = sum(unit.code for unit in whole)
        lost = _file_code(row.base_text) - _file_code(row.head_text)
        reason = None if lost >= left else (
            f"moved unchanged, but its old file {source} lost {lost} lines of code and {left} left it in long "
            "functions: take the new code out of the old file, or shorten the function")
        self._reasons.update({(unit.path, unit.unit): reason for unit in units})

    def refusal(self, path: str, unit: str, reason: str) -> str | None:
        """Why a long function is refused; ``None`` when it moved and may keep its size.

        ``reason`` is what the check says of it. A function that is not new keeps that text, and so does a name its file
        defines more than once, which nobody can follow from file to file."""
        if not reason.startswith("introduced by this change"):
            return reason
        if (path, unit) in self._reasons:
            return self._reasons[path, unit]
        same_name = [old for old in self._old if old.unit == unit and old.path != path]
        for old in same_name:
            if self._gone(old):
                return (f"moved from {old.path} ({old.count} lines there) and edited, or moved to two places: "
                        "move it once and unchanged, or shorten it")
        if (new := self._new.get((path, unit))) is None:
            return reason
        kept = [old for old in same_name if old.same_code(new)]
        holders = [self._sources[old.path].path for old in kept if ast.dump(new.node) in self._codes_now(old)]
        if kept and not holders:
            return f"{reason}: {kept[0].path} had it, and still has a function of that name: a move leaves none behind"
        try:
            copied = holders[0] if holders else self._unchanged.holder(new)
        except GitError as error:
            return f"{reason} (not known whether it is a copy of a function in a file left as it was: {error})"
        return f"{reason}: a copy, {copied} still has it" if copied else reason
