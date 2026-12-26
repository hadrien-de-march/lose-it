"""The application function a ``row_bounded`` migration gives its connection to: where it is, and what of it is read.

A migration often keeps its row writes in the application (``from app.rows import move`` then ``move(bind)``). The
function is read from its own file, at the revision being judged, with the module-level statements it uses, and is held
to the class's closed list as if it stood in the migration (``alembic_migration_bounded.py``). Nothing is imported or
run. A module that two import roots hold is refused, since which one runs is not known here.

FOLLOWED: a function imported by its own name with ``from <module> import <name>`` and defined by one plain,
undecorated ``def`` at module level. Anything else given the connection (a method, ``module.function``, a re-export, a
third-party function) is refused by name: what cannot be read is not proven.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from alembic_migration_source import bound_names
from function_size_cap_git import read_revision

#: A dotted module name -> its file and source at the judged revision; None when the repository holds no such module.
ReadModule = Callable[[str], "tuple[str, str] | None"]


class HelperUnread(ValueError):
    """The function cannot be read, so nothing is known of what it does with the connection; the message says why."""


@dataclass(frozen=True)
class Helper:
    """One function of an application module, and the statements of that module it depends on (itself included)."""

    path: str
    function: ast.FunctionDef
    tree: ast.Module


def default_roots(versions_dir: str) -> tuple[str, ...]:
    """Where Python finds the application when ``alembic.import_roots`` names nothing ("" is the repository's root)."""
    home = versions_dir.rsplit("/", 2)[0] if versions_dir.count("/") > 1 else ""
    return tuple(dict.fromkeys((home, f"{home}/src" if home else "src", "")))


def application_modules(repo: Path, revision: str, paths: frozenset[str], roots: Iterable[str]) -> ReadModule:
    """The reader of ``repo``'s modules at ``revision``, whose files are ``paths``."""
    prefixes = [f"{root}/" if root else "" for root in roots]

    def read(module: str) -> tuple[str, str] | None:
        stem = module.replace(".", "/")
        # A package wins over a module of the same name, as Python resolves them.
        held = [next((path for path in (f"{prefix}{stem}/__init__.py", f"{prefix}{stem}.py") if path in paths), None)
                for prefix in prefixes]
        files = list(dict.fromkeys(path for path in held if path is not None))
        if len(files) > 1:
            raise HelperUnread(f"{module} is both {' and '.join(files)}: name the directory Python imports from in "
                               "`alembic.import_roots`")
        try:
            return (files[0], read_revision(repo, revision, files[0])) if files else None
        except UnicodeDecodeError as error:
            raise HelperUnread(f"{files[0]} is not text this reader can decode") from error

    return read


def _bound_by(step: ast.stmt) -> Iterator[str]:
    """Every name a module-level statement may bind in the module."""
    if isinstance(step, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        yield step.name
        return
    for node in ast.walk(step):
        yield from bound_names(node)


def _needed(tree: ast.Module, name: str) -> tuple[list[ast.stmt], set[str]]:
    """The module-level statements ``name`` depends on, in the module's order, and every name they use."""
    binders: dict[str, list[ast.stmt]] = {}
    for step in tree.body:
        for bound in _bound_by(step):
            binders.setdefault(bound, []).append(step)
    kept: set[int] = set()
    names, left = {name}, [name]
    while left:
        for step in binders.get(left.pop(), []):
            if id(step) not in kept:
                kept.add(id(step))
                used = {node.id for node in ast.walk(step) if isinstance(node, ast.Name)} - names
                names |= used
                left.extend(used)
    return [step for step in tree.body if id(step) in kept], names


def load_helper(read: ReadModule, module: str, name: str) -> Helper:
    """The helper ``name`` of ``module`` as the repository holds it; HelperUnread when it is not one plain function."""
    source = read(module)
    if source is None:
        raise HelperUnread(f"{module} is no module of this repository")
    path, text = source
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError as error:
        raise HelperUnread(f"{path} is not valid Python ({error.msg}, line {error.lineno})") from error
    if any(alias.name == "*" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names):
        raise HelperUnread(f"{path} imports `*`, which may replace any name it defines")
    defined = [step for step in tree.body if name in _bound_by(step)]
    function = defined[0] if len(defined) == 1 else None
    if not isinstance(function, ast.FunctionDef) or function.decorator_list:
        raise HelperUnread(f"{path} does not define {name} by one plain, undecorated `def` at module level")
    steps, names = _needed(tree, name)
    rebound = {item for node in ast.walk(tree) if isinstance(node, ast.Global) for item in node.names} & names
    if rebound:
        raise HelperUnread(f"{path} rebinds {', '.join(sorted(rebound))} through a `global`, so its value is not read")
    return Helper(path, function, ast.Module(body=steps, type_ignores=[]))
