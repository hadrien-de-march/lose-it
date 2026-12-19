#!/usr/bin/env python3
"""Reverse-import-closure test impact: the test files whose static imports reach a change.

Run exactly the test files whose transitive STATIC import set reaches a changed
Python module, plus any test that matches an ALWAYS-ON token (a dynamic seam —
registry lookup, plugin discovery — static analysis cannot see). A ``ci_lanes``
lane opts in with ``impact: true``; the lane-selection engine then publishes
``lane_<lane>_tests`` from this module.

SOUNDNESS CONTRACT (the donor's: selector under-selection broke its ``main`` four
times in one session — the selection must OVER-approximate, never under-select).
Every one of these answers :data:`FULL_SHARDS_TOKEN` with the cause, never a
smaller set:

* a changed file that is not ``.py`` (static imports cannot see who reads it);
* a changed ``.py`` outside every import root, deleted, or renamed away;
* a HUB: any ``conftest.py``, a test root's ``__init__.py``, or a ``--hub`` glob;
* any file of the universe that does not parse, or a relative import escaping
  its package;
* an EMPTY final selection (zero tests is never an answer for a code change).

EDGES over-approximate execution: ``import a.b.c`` runs every ancestor
``__init__``, so each import records its ancestors too; ``from a import b``
records ``a.b`` as a possible submodule. Cycles are benign (visited-set BFS).
The universe is the TRACKED tree (``git ls-files``), never a directory walk.

ROOTS (:class:`Roots`). A path under an IMPORT ROOT ``D`` is the module of its
path below ``D`` (``src/pkg/a.py`` under ``src`` -> ``pkg.a``; the root ``.``
names from the repository root, so ``tests/t.py`` -> ``tests.t``). A ``.py``
directly in a FLAT dir is a top-level module by its stem (script directories on
``sys.path``). A TEST file is ``test_*.py`` / ``*_test.py`` under a TEST ROOT.
The package root comes from ``.hstack.yaml: repo.python_package_root`` (default
``src``); nothing about a particular repository's layout is baked in.

Import facts come from ``python_import_graph.py`` — the one definition shared
with hstack's own ``pytest-targeted`` selector (hstack#2162), whose deliberate
one-hop "names" walk answers a different question (any file that NAMES a path,
Markdown included) and stays hstack-local.

Donor: lose-it ``scripts/ci_test_impact.py`` (its engines-arm scope,
``backend/app/engines`` hubs and ``ENGINE_REGISTRY`` token are now ``--hub`` /
``--always-on-token`` values). Its public names are kept.

CLI::

    python3 scripts/ci_test_impact.py --repo-root . --changed src/pkg/a.py \\
        --import-root src --import-root . --test-root tests

stdout: newline-separated test paths, or the single token ``FULL_SHARDS``. Exit 0
either way — the fallback is a sound answer, not an error.

Guard test: tests/test_ci_test_impact.py
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import re
import sys
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import python_import_graph as graph  # noqa: E402
from ci_test_impact_pytest import (  # noqa: E402
    FULL_SHARDS_TOKEN,
    FullShardsFallbackError,
    declared_plugins,
    plugins_in_source,
    pytest_module_name,
    refuse_collection_overrides,
    refuse_dynamic_declarations_in_plugins,
    sys_path_dirs,
    sys_path_names,
)

__all__ = ["FULL_SHARDS_TOKEN", "FullShardsFallbackError", "declared_plugins", "plugins_in_source"]


@dataclass(frozen=True)
class Roots:
    """Where modules and tests live (see the module docstring)."""

    import_roots: tuple[str, ...] = ("src", ".")
    test_roots: tuple[str, ...] = ("tests",)
    flat_dirs: tuple[str, ...] = ()
    hubs: tuple[str, ...] = ()
    always_on_token: str = ""


@dataclass
class Universe:
    """Module name -> the tracked paths that carry it, and each path's import deps."""

    paths: dict[str, set[str]] = field(default_factory=dict)
    deps: dict[str, frozenset[str]] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    #: Every name each path is importable under: its package names PLUS, in the
    #: test tree, the name pytest's prepend mode gives it (ci_test_impact_pytest).
    names: dict[str, list[str]] = field(default_factory=dict)
    #: Files pytest runs by directory POSITION (:func:`positional_files`).
    positional: frozenset[str] = frozenset()


def module_names(path: str, roots: Roots) -> list[str]:
    """Every dotted name ``path`` is importable under (empty when none)."""

    pure = PurePosixPath(path)
    if pure.suffix != ".py" or not all(part.isidentifier() for part in pure.with_suffix("").parts[-1:]):
        return []
    names = [pure.stem] if str(pure.parent) in roots.flat_dirs and pure.name != "__init__.py" else []
    for root in roots.import_roots:
        below = pure if root == "." else _below(pure, root)
        if below is None:
            continue
        parts = list(below.with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        if parts and all(part.isidentifier() for part in parts):
            names.append(".".join(parts))
    return names


def _below(pure: PurePosixPath, root: str) -> PurePosixPath | None:
    root_parts = PurePosixPath(root).parts
    return PurePosixPath(*pure.parts[len(root_parts):]) if pure.parts[: len(root_parts)] == root_parts else None


def under_test_root(path: str, roots: Roots) -> bool:
    in_a_root = any(path.startswith(root.rstrip("/") + "/") for root in roots.test_roots)
    return in_a_root and PurePosixPath(path).suffix == ".py"


def is_test_file(path: str, roots: Roots) -> bool:
    pure = PurePosixPath(path)
    return under_test_root(path, roots) and (pure.name.startswith("test_") or pure.stem.endswith("_test"))


def positional_files(tracked: Sequence[str], roots: Roots) -> frozenset[str]:
    """Files pytest EXECUTES by directory position, never through an import a test makes.

    Every ``conftest.py`` and package ``__init__.py`` in OR ABOVE the directory
    of a test file (pytest loads conftests from the rootdir down and imports a
    test's whole package chain), plus any under a test root. One classification
    for both the universe and the invisible-consumer rule: an ancestor above
    the configured root escaped both (#2261 round 14).
    """

    test_dirs = {str(parent) for path in tracked if is_test_file(path, roots) for parent in PurePosixPath(path).parents}
    return frozenset(
        path
        for path in tracked
        if PurePosixPath(path).name in ("conftest.py", "__init__.py")
        and (str(PurePosixPath(path).parent) in test_dirs or under_test_root(path, roots))
    )


def _package(path: str, name: str) -> list[str]:
    parts = name.split(".")
    return parts if PurePosixPath(path).name == "__init__.py" else parts[:-1]


def all_names(path: str, roots: Roots, inits: frozenset[str], sys_path: frozenset[str] = frozenset()) -> list[str]:
    """Package names of ``path``, its prepend-mode name in the test tree, and every name it has
    below a ``sys_path`` directory pytest inserts (:func:`sys_path_dirs`, :func:`sys_path_names`)."""

    names = module_names(path, roots)
    extra = [pytest_module_name(path, inits)] if under_test_root(path, roots) else []
    for name in extra + sys_path_names(path, sys_path):
        if name and name not in names:
            names.append(name)
    return names


def build_universe(repo_root: Path, tracked: Iterable[str], roots: Roots) -> Universe:
    """Parse every tracked ``.py`` with a module name AND every ``.py`` under a test root.

    Any unreadable or unparseable file refuses. A file needs no dotted name to
    be an IMPORTER -- only an imported module does. So every test-tree file
    (a test, a conftest, a helper under ``tests/unit-tests/``) is parsed with no
    package anchor and joins the closure through its own imports; skipped for
    lacking a name, it would silently never be selected, and a conftest there
    would escape the reached-conftest rule (review HIGHs on #2261, rounds 1-2).
    A relative import in such a file has no anchor and is refused.
    """

    tracked = list(tracked)
    universe = Universe(positional=positional_files(tracked, roots))
    inits = frozenset(path for path in tracked if PurePosixPath(path).name == "__init__.py")
    sys_path = sys_path_dirs((p for p in tracked if p in universe.positional or is_test_file(p, roots)), inits)
    for path in tracked:
        package_names = module_names(path, roots)
        names = all_names(path, roots, inits, sys_path)
        if not names and not under_test_root(path, roots) and path not in universe.positional:
            continue
        # The anchor for relative imports is the most-qualified PACKAGE name; a
        # prepend-mode alias (pytest_module_name) is an extra spelling to import
        # the file by, never the package its own relative imports resolve in.
        package = _package(path, package_names[-1]) if package_names else []
        try:
            source = (repo_root / path).read_text(encoding="utf-8")
            # The shared parser first: it turns a SyntaxError into a named refusal.
            deps = {ancestor for dep in graph.imported_modules(path, source, package)
                    for ancestor in graph.with_ancestors(dep)}
            if not package:
                # No parent package (a top-level or prepend-mode name, or none at
                # all): `from . import x` is an ImportError at run time, so it is
                # refused rather than resolved to a guess.
                _refuse_relative_imports(path, source)
        except (OSError, UnicodeDecodeError, graph.ImportGraphError) as exc:
            raise FullShardsFallbackError(f"cannot build the import graph: {exc}") from exc
        universe.deps[path], universe.sources[path], universe.names[path] = frozenset(deps), source, names
        for name in names:
            universe.paths.setdefault(name, set()).add(path)
    return universe


def invisible_consumer_files(reached: set[str], universe: Universe, roots: Roots, plugins: set[str]) -> list[str]:
    """Reached files whose effect on tests travels WITHOUT an import a closure can follow.

    The class, enumerated rather than grown one site per review round (review
    HIGHs on #2261, rounds 1-3). Pytest runs code for a test that never imports
    it in exactly these ways, so a change reaching any of them is FULL_SHARDS:

    * ``conftest.py`` -- its fixtures and hooks reach every test below it;
    * a test package's ``__init__.py`` -- executed at collection; both of these
      in or ABOVE a test root (:func:`positional_files`, round 14);
    * a PLUGIN module -- loaded by name through ``pytest_plugins`` or ``-p`` --
      and every package ``__init__`` above it, which loading it executes;
    * a non-test file with NO dotted name -- imported through ``sys.path`` tricks.
    """

    loaded = {ancestor for plugin in plugins for ancestor in graph.with_ancestors(plugin)}
    found = set()
    for path in reached:
        names = universe.names.get(path, [])
        if path in universe.positional:
            found.add(path)
        elif any(name in loaded for name in names) or (not names and not is_test_file(path, roots)):
            found.add(path)
    return sorted(found)


def refuse_invisible_importers(
    reached: set[str], seeds: Sequence[str], universe: Universe, roots: Roots, plugins: set[str]
) -> None:
    """FULL_SHARDS naming every reached file in :func:`invisible_consumer_files`."""

    hubs = invisible_consumer_files(reached, universe, roots, plugins)
    if hubs:
        raise FullShardsFallbackError(
            f"{', '.join(hubs)} imports what {', '.join(seeds)} changed, and the tests it reaches (fixtures, "
            "collection, plugins, sys.path imports) are invisible to an import closure"
        )


def _refuse_relative_imports(path: str, source: str) -> None:
    """A file with no dotted name has no package for ``from . import x`` to resolve against."""

    tree = ast.parse(source, filename=path)
    relative = next(
        (node for node in graph.statements(tree.body) if isinstance(node, ast.ImportFrom) and node.level > 0), None
    )
    if relative is not None:
        raise graph.ImportGraphError(
            f"{path}: relative import at line {relative.lineno} escapes its package -- the file has no dotted "
            "module name for it to resolve against"
        )


def _reverse(universe: Universe) -> dict[str, set[str]]:
    """Module name -> the PATHS that import it."""

    reverse: dict[str, set[str]] = {}
    for path, deps in universe.deps.items():
        for dep in deps:
            if dep in universe.paths:
                reverse.setdefault(dep, set()).add(path)
    return reverse


def reverse_closure(universe: Universe, seed_paths: Iterable[str], roots: Roots) -> set[str]:
    """Every path whose transitive imports reach a seed path (seeds included)."""

    reverse = _reverse(universe)
    seen: set[str] = set()
    queue: deque[str] = deque(seed_paths)
    while queue:
        current = queue.popleft()
        if current in seen:
            continue
        seen.add(current)
        for name in universe.names.get(current, ()):
            queue.extend(reverse.get(name, ()))
    return seen


def classify_changed(changed: Sequence[str], tracked: frozenset[str], roots: Roots) -> list[str]:
    """The changed paths as closure seeds, or :class:`FullShardsFallbackError` naming why not."""

    seeds: list[str] = []
    for raw in changed:
        path = raw.removeprefix("./")
        pure = PurePosixPath(path)
        if pure.name == "conftest.py" or any(fnmatch.fnmatchcase(path, hub) for hub in roots.hubs):
            raise FullShardsFallbackError(f"{path} is a hub every test depends on without importing it")
        if pure.name == "__init__.py" and str(pure.parent) in roots.test_roots:
            raise FullShardsFallbackError(f"{path} is the package every test under {pure.parent} imports")
        if pure.suffix != ".py":
            raise FullShardsFallbackError(f"{path} is not Python; static imports cannot see who reads it")
        if path not in tracked:
            raise FullShardsFallbackError(f"{path} is not in the tree (deleted or renamed); its importers are gone")
        if not module_names(path, roots):
            raise FullShardsFallbackError(f"{path} is under no import root or flat dir; no module name to follow")
        seeds.append(path)
    if not seeds:
        raise FullShardsFallbackError("no changed path to select from")
    return seeds


def select_impacted_tests(repo_root: Path, changed: Sequence[str], roots: Roots | None = None) -> list[str]:
    """Sorted test paths impacted by ``changed``; raises :class:`FullShardsFallbackError` when unsound."""

    roots = roots or Roots()
    try:
        tracked = graph.tracked_files(str(repo_root))
    except graph.ImportGraphError as exc:
        raise FullShardsFallbackError(str(exc)) from exc
    seeds = classify_changed(changed, frozenset(tracked), roots)
    refuse_collection_overrides(repo_root)
    universe = build_universe(repo_root, tracked, roots)
    reached = reverse_closure(universe, seeds, roots)
    # EVERY name, not only reached ones: an unreached plugin can still declare a reached one.
    candidates = {name for names in universe.names.values() for name in names}
    plugins = declared_plugins(universe.sources, repo_root, candidates)
    refuse_dynamic_declarations_in_plugins(universe.sources, universe.names, plugins)
    refuse_invisible_importers(reached, seeds, universe, roots, plugins)
    if roots.always_on_token:
        token = re.compile(roots.always_on_token)
        marked = [p for p, text in universe.sources.items() if is_test_file(p, roots) and token.search(text)]
        reached |= set(marked)
    selected = sorted(path for path in reached if is_test_file(path, roots))
    if not selected:
        raise FullShardsFallbackError(
            f"no test reaches {', '.join(seeds)} -- zero selected tests is never an answer for a code change"
        )
    return selected


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--changed", nargs="+", required=True, metavar="FILE", help="repo-relative changed paths")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--import-root", action="append", default=None, help="default: src and .")
    parser.add_argument("--test-root", action="append", default=None, help="default: tests")
    parser.add_argument("--flat-dir", action="append", default=[], help="a sys.path script directory")
    parser.add_argument("--hub", action="append", default=[], help="a changed-path glob that forces FULL_SHARDS")
    parser.add_argument("--always-on-token", default="", help="regex; a matching test file is always selected")
    return parser


def roots_from_args(args: argparse.Namespace) -> Roots:
    return Roots(
        import_roots=tuple(args.import_root or Roots.import_roots),
        test_roots=tuple(args.test_root or Roots.test_roots),
        flat_dirs=tuple(args.flat_dir),
        hubs=tuple(args.hub),
        always_on_token=str(args.always_on_token),
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        tests = select_impacted_tests(Path(args.repo_root).resolve(), list(args.changed), roots_from_args(args))
    except FullShardsFallbackError as exc:
        print(f"[ci_test_impact] falling back to {FULL_SHARDS_TOKEN}: {exc}", file=sys.stderr)
        print(FULL_SHARDS_TOKEN)
        return 0
    print("\n".join(tests))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
