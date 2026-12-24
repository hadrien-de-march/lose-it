"""Look every declared dependency of a repository up in the public security advisories.

Guide: hstack's ``docs/dependency-audit.md``.

    python3 scripts/dependency_audit [--root <folder>] [--ref <git ref>] [--json <file>]
    python3 scripts/dependency_audit issue --repo <owner/name> --report <that JSON file>

It reads the manifests of a folder, or of a git ref without a checkout, resolves the ones that state no exact version,
and asks the public OSV database about each package. It prints one table and writes nothing in the audited tree.
``issue`` keeps the repository's one open issue in step with a report (``issue.py``).

Exit codes: 0 clean; 10 a hole at or over ``dependency_audit.fail_on``; 11 the advisories could not be read, so
nothing is known; 12 a manifest could not be resolved; 13 an accepted entry is past its end date; 2 wrong options or
settings. When several apply, the order is 11, 10, 13, 12, and the JSON holds them all. Each reason is also a line on
stderr, so redirecting the report does not hide it.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

from . import issue, npm, python
from .config import load
from .docker import read_dockerfile
from .docker_files import BuildFiles
from .model import AuditError, Hole, Inventory
from .osv import AdvisoriesUnreadable, Fetch, find_holes, http_fetch
from .report import Outcome, markdown
from .resolve import Resolver, resolve, uv_resolve
from .tree import Tree

_REQUIREMENTS = re.compile(r"requirements[^/]*\.(txt|in)$|(^|/)requirements/[^/]+\.(txt|in)$")
_DOCKERFILE = re.compile(r"(^|/)(Dockerfile[^/]*|[^/]+\.Dockerfile)$")
#: Manifests this check knows and cannot read: named unresolved, so they never pass for clean.
_UNREAD = {"yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Pipfile", "Pipfile.lock", "Package.swift",
           "Package.resolved", "go.mod", "Cargo.toml", "Cargo.lock", "Gemfile", "Gemfile.lock", "composer.json"}


def read_tree(tree: Tree, resolver: Resolver = uv_resolve) -> Inventory:
    """Everything the manifests of ``tree`` declare."""
    found = Inventory()
    sets: list[python.Wanted] = []
    locks = {path: tree.read(path) for path in tree.files if path.rpartition("/")[2] in npm.LOCKS}
    for path in tree.files:
        folder, _, name = path.rpartition("/")
        if name in _UNREAD:
            found.unresolved.append((path, "is a kind of manifest this check does not read"))
        elif path in locks:
            found.add(npm.read_lock(path, locks[path]))
        elif name == "package.json":
            found.add(npm.read_unlocked(path, tree.read(path), locks))
        elif name == "uv.lock":
            found.add(python.read_uv_lock(path, tree.read(path)))
        elif name == "setup.py" and f"{folder}/pyproject.toml".lstrip("/") not in tree.files:
            found.unresolved.append((path, "computes its dependencies when it is built, and has no pyproject.toml"))
        else:
            _read_unpinned(tree, path, found, sets)
    found.add(resolve(sets, resolver))
    return found


def _read_unpinned(tree: Tree, path: str, found: Inventory, sets: list[python.Wanted]) -> None:
    """A manifest whose versions are resolved: what it wants goes to ``sets``, the rest to ``found``."""
    folder, _, name = path.rpartition("/")
    if name == "pyproject.toml" and f"{folder}/uv.lock".lstrip("/") not in tree.files:
        read, wanted = python.read_pyproject(path, tree.read(path))
    elif _REQUIREMENTS.search(path):
        read, wanted = python.read_requirements(tree, path)
    elif _DOCKERFILE.search(path):
        audited = {one for one in tree.files
                   if _REQUIREMENTS.search(one) or one.rpartition("/")[2] in ("pyproject.toml", "setup.py")}
        read, wanted = read_dockerfile(path, tree.read(path), BuildFiles(path, tree.files, audited))
    else:
        return
    found.add(read)
    sets += wanted


def audit(tree: Tree, today: dt.date, resolver: Resolver = uv_resolve, fetch: Fetch = http_fetch) -> Outcome:
    """Read the tree, look its packages up, and apply its settings."""
    settings = load(tree)
    inventory = read_tree(tree, resolver)
    try:
        found = find_holes(inventory.packages, fetch)
    except AdvisoriesUnreadable as exc:
        return Outcome(inventory, settings, today, [], str(exc), tree.commit())
    holes = [Hole(one.package, one.advisory, settings.acceptance(one.advisory, today)) for one in found]
    return Outcome(inventory, settings, today, holes, commit=tree.commit())


def main(argv: list[str] | None = None) -> int:
    """Run the audit, or its ``issue`` verb, from the command line."""
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["issue"]:
        return issue.main(argv[1:])
    parser = argparse.ArgumentParser(prog="dependency_audit", description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path("."), help="the repository or folder (default: here)")
    parser.add_argument("--ref", help="read this git ref instead of the folder's files")
    parser.add_argument("--json", type=Path, help="also write the whole result to this file")
    args = parser.parse_args(argv)
    try:
        outcome = audit(Tree(args.root, args.ref), dt.datetime.now(dt.UTC).date())
    except AuditError as exc:
        print(f"dependency-audit: {exc}", file=sys.stderr)
        return 2
    report = outcome.as_json()
    if args.json:
        args.json.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    print(markdown(report), end="")
    for line in outcome.problems():
        print(f"dependency-audit: {line}", file=sys.stderr)
    return outcome.code()

