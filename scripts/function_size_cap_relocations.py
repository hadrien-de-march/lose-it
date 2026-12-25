"""Recognize unchanged relocated debt without excusing copies or rewritten units."""

from __future__ import annotations

import ast
import hashlib
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from function_size_cap import _walk_functions, executable_lines, is_exempt_path, violates_function_cap
from function_size_cap_git import WORKING_TREE, GitError, _git, read_revisions, z_fields


class Snapshot(NamedTuple):
    path: str
    base_path: str
    base_text: str | None
    head_text: str | None


class Body(NamedTuple):
    fingerprint: tuple[str, str]
    over_cap: bool


def _bodies(text: str | None, path: str, cap: int) -> dict[str, list[Body]]:
    if text is None:
        return {}
    result: dict[str, list[Body]] = {}
    lines = text.split("\n")
    for qualname, node in _walk_functions(ast.parse(text, filename=path), prefix=""):
        count = executable_lines(node, source_lines=lines)
        identity = ast.dump(node, include_attributes=False) + f"\ncount={count}"
        digest = hashlib.sha256(identity.encode()).hexdigest()
        over_cap = violates_function_cap(count, path=path, cap=cap)
        result.setdefault(qualname, []).append(Body((qualname, digest), over_cap))
    return result


def _deleted_python_paths(repo: Path, base: str, head: str, base_paths: frozenset[str]) -> list[str]:
    args = ["diff", "-z", "--name-only", "--diff-filter=D", base]
    if head != WORKING_TREE:
        args.append(head)
    return [p for p in z_fields(_git(repo, *args)) if p.endswith(".py") and p in base_paths]


def read_snapshots(repo: Path, base: str, head: str, paths: list[str], base_paths: frozenset[str],
                   renamed: dict[str, str], read_head: Callable[[Path, str, str], str | None],
                   exempt_prefixes: tuple[str, ...] = ()) -> list[Snapshot]:
    deleted = [p for p in _deleted_python_paths(repo, base, head, base_paths) if not is_exempt_path(p, exempt_prefixes)]
    sources = [renamed.get(path, path) for path in paths]
    before = read_revisions(repo, base, [p for p in [*sources, *deleted] if p in base_paths])
    after = {} if head == WORKING_TREE else read_revisions(repo, head, paths)
    snapshots = [
        Snapshot(path, source, before.get(source), after[path] if path in after else read_head(repo, head, path))
        for path, source in zip(paths, sources, strict=True)
    ]
    return snapshots + [Snapshot(path, path, before[path], None) for path in deleted]


class RelocationDebt:
    """A removed over-cap definition credits one unchanged destination at most.

    The original qualified name must disappear from its logical source, and
    the definition's AST, decorators, signature and executable count must match.
    A surviving source, rewritten body, extra copy or ambiguous repeated name
    never earns a credit. Whole-file renames remain accounted by the main gate.
    """

    def __init__(self, snapshots: list[Snapshot], cap: int) -> None:
        self.snapshots = snapshots
        self.heads = self._head_bodies(cap)
        self.before: Counter[tuple[str, str]] = Counter()
        self.after = Counter(body.fingerprint for groups in self.heads.values()
                             for bodies in groups.values() for body in bodies)
        self.available: Counter[tuple[str, str]] = Counter()
        self._removed_bodies(cap)

    def _head_bodies(self, cap: int) -> dict[str, dict[str, list[Body]]]:
        heads = {}
        for snapshot in self.snapshots:
            try:
                heads[snapshot.path] = _bodies(snapshot.head_text, snapshot.path, cap)
            except SyntaxError as error:
                raise GitError(f"{snapshot.path} does not parse at the head revision: {error}") from error
        return heads

    def _removed_bodies(self, cap: int) -> None:
        seen = set()
        for snapshot in self.snapshots:
            if snapshot.base_path in seen:
                continue
            seen.add(snapshot.base_path)
            try:
                before = _bodies(snapshot.base_text, snapshot.base_path, cap)
            except SyntaxError:
                # The main gate records the unreadable-base diagnostic; it earns no credit.
                continue
            present = {qual for row in self.snapshots if row.base_path == snapshot.base_path
                       for qual in self.heads[row.path]}
            for qualname, bodies in before.items():
                self.before.update(body.fingerprint for body in bodies)
                if qualname not in present and len(bodies) == 1:
                    self.available.update(body.fingerprint for body in bodies if body.over_cap)

    def excuses(self, path: str, unit: str) -> bool:
        bodies = self.heads[path].get(unit, [])
        if len(bodies) != 1:
            return False
        fingerprint = bodies[0].fingerprint
        if self.available[fingerprint] < 1 or self.after[fingerprint] > self.before[fingerprint]:
            return False
        self.available[fingerprint] -= 1
        return True
