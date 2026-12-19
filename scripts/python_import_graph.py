#!/usr/bin/env python3
"""Static Python import facts, shared by every test-impact selector.

ONE definition of "which modules does this file import", so two selectors cannot
disagree about an edge. Two selectors read it:

* ``ci_test_impact.py`` — the canonical reverse-import-closure selector.
* hstack's own ``pytest_targeted_index.py``, behind its one-hop ``pytest-targeted``
  lane (hstack#2162).

The donor's closure selector (lose-it ``ci_test_impact.py``) and its
``ast_statements.walk_statements`` shared exactly this seam for the same reason
(QTP #6012 -> #6021 -> #6024: three selectors, three opinions).

WHAT COUNTS AS AN IMPORT. Every ``import`` / ``from ... import`` statement anywhere
in the file — inside functions, classes, ``try``/``if``, ``TYPE_CHECKING`` blocks —
because a guarded or lazy import is still a coupling edge a change can break.
``from a import b`` yields ``a`` AND ``a.b`` (``b`` may be a submodule). Relative
imports are resolved against the caller-supplied package; one that climbs above
it is refused. Only statement lists are walked, never expressions: ``ast.walk``
was 80% of an index build (measured on hstack, 2026-09-26).

A file that does not parse is refused by name (:class:`ImportGraphError`): a hole
in the graph is not a selection.

Guard test: tests/test_ci_test_impact.py
"""

from __future__ import annotations

import ast
import subprocess
from collections.abc import Iterable, Sequence


class ImportGraphError(RuntimeError):
    """The tree could not be read as an import graph; names the file and the cause."""


#: The fields of a statement that hold nested statement lists.
_STATEMENT_LISTS = ("body", "orelse", "finalbody", "handlers", "cases")


def statements(body: Sequence[ast.stmt]) -> Iterable[ast.AST]:
    """Every statement in ``body``, at any nesting depth, without visiting expressions."""

    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        yield node
        for field_name in _STATEMENT_LISTS:
            nested = getattr(node, field_name, None)
            if isinstance(nested, list):
                stack.extend(child for child in nested if isinstance(child, ast.AST))


def resolve_from(path: str, node: ast.ImportFrom, package: Sequence[str]) -> str:
    """The absolute module a ``from`` statement names, anchored at ``package``."""

    if node.level == 0:
        return node.module or ""
    if node.level - 1 > len(package):
        raise ImportGraphError(f"{path}: relative import at level {node.level} escapes its package")
    anchor = list(package[: len(package) - (node.level - 1)])
    return ".".join([*anchor, node.module] if node.module else anchor)


def imported_modules(path: str, source: str, package: Sequence[str]) -> set[str]:
    """Modules ``source`` imports (``from a import b`` also yields ``a.b``)."""

    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        raise ImportGraphError(
            f"{path}: not valid Python ({exc.msg} at line {exc.lineno}); cannot index its imports"
        ) from exc
    found: set[str] = set()
    for node in statements(tree.body):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_from(path, node, package)
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names if alias.name != "*")
    return {module for module in found if module}


def with_ancestors(dotted: str) -> Iterable[str]:
    """``a.b.c`` -> ``a``, ``a.b``, ``a.b.c``: importing it runs every ancestor ``__init__``."""

    parts = dotted.split(".")
    return (".".join(parts[: index + 1]) for index in range(len(parts)))


def tracked_files(repo_root: str) -> list[str]:
    """``git ls-files`` of ``repo_root``; a git failure is refused, never guessed around.

    The TRACKED tree, never a directory walk, so a runner's leftover build
    artefacts cannot change an answer.
    """

    proc = subprocess.run(
        ["git", "-C", repo_root, "ls-files", "-z"], capture_output=True, text=True, check=False, timeout=120
    )
    if proc.returncode != 0:
        raise ImportGraphError(
            f"`git -C {repo_root} ls-files` exited {proc.returncode}: {proc.stderr.strip() or '<no stderr>'}"
        )
    return sorted(path for path in proc.stdout.split("\0") if path)
