"""Which files run code of a changed test file.

A test file may lend helpers and fixtures: other tests import them from it, so a change to it can break every borrower.
``ci_coverage_impact`` adds the borrowers to the file itself (ported from the reference consumer).

Every doubt selects more, never less: a name is matched by the end of a file's path, a string that spells a module
counts (``pytest_plugins``, ``import_module``), and in a file Python cannot parse every word counts.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Collection
from functools import cache
from pathlib import Path, PurePosixPath

_WORDS = re.compile(r"\w[\w.]*")


@cache
def _names(text: str) -> frozenset[str]:
    """Every dotted name that this file may import, without the dots of a relative import."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return frozenset(_WORDS.findall(text))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            found.add(module)
            found.update(f"{module}.{alias.name}".lstrip(".") for alias in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value)
    return frozenset(found)


def _endings(path: str) -> set[str]:
    """Every dotted name that could mean this file: its module path and each shorter end of it.

    A package's ``__init__.py`` is imported by the name of its folder."""
    parts = PurePosixPath(path).with_suffix("").parts
    names = (parts, parts[:-1]) if parts[-1] == "__init__" else (parts,)
    return {".".join(name[at:]) for name in names for at in range(len(name))}


def borrowers_of(root: Path, readers: Collection[str], lent: Collection[str]) -> set[str]:
    """The files among ``readers`` that import a file of ``lent``, directly or through another reader.

    A lent file may be deleted: its borrowers are what breaks. A reader that is missing or unreadable raises
    :class:`OSError`.
    """
    waiting = [path for path in lent if path.endswith(".py")]
    if not waiting:
        return set()
    texts = {path: (root / path).read_text(encoding="utf-8", errors="replace") for path in readers}
    seen = set(waiting)
    while waiting:
        lender = waiting.pop()
        endings = _endings(lender)
        words = {name for name in endings if "." not in name}
        # Only a file that holds the name at all is parsed.
        new = {path for path, text in texts.items()
               if path not in seen and any(word in text for word in words) and not endings.isdisjoint(_names(text))}
        seen |= new
        waiting.extend(new)
    return seen.difference(lent)
