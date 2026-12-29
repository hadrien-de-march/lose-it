#!/usr/bin/env python3
"""Refuse an append to a HOT test module: one that every PR's new test lands in, so every PR collides (hstack#4669).

WHY: a few large test modules attract every author's appends. Two PRs that each add a test there conflict, and
the conflict is semantic, not textual: both sides' tests must survive, so someone hand-merges the union. The fix
is the one ``changelog.d/`` applies to release notes: one change, one file. A new behaviour gets its own
``test_<behaviour>.py`` beside the hot module, and pytest collects it with no configuration.

THE RULE. ``quality.hot_test_modules_ledger`` in ``.hstack.yaml`` names a JSON ledger mapping each hot module to
the qualified name of every test it may contain (``Class.test_x``, or ``test_x`` at module level; nested classes
and ``async def`` tests count), read from the AST, never by a text search. This check fails when:

* a listed module defines a name the ledger does not list: an APPEND. A rename is one too, because no check can
  tell a rename from a delete plus an append;
* the ledger lists a name the module no longer defines: dead slack a later PR could fill unseen, so the
  ceiling only turns downward;
* a listed module path no longer resolves, does not parse, or defines one qualified name twice;
* (with ``--base-ref``) the PR's ledger grants a module a name the BASE ledger does not, or drops a module that
  still exists: an append made through the ledger is still an append.

WHY NAMES, NOT A COUNT: a count is bypassed by the most natural edit there is, deleting or renaming one test and
appending one. The count stays equal and the new behaviour lands at the shared edit point anyway.

WHERE IT RUNS: ``run_static_gates.py`` (the ``quality`` job's static-gates step) runs the BASE copy of this file
on every PR whose base sets the knob, so the guard is never left to a test selector that might not pick it. Before a
push, ``pr_push_static_preflight.py`` runs it with ``--own-change BASE``: only the listed modules that the branch
changed since it left BASE, themselves or their entry, so nobody is refused for a fault of the base.

CLI: ``check_hot_test_modules.py [--ledger PATH] [--base-ref REF | --own-change BASE] [--repo-root DIR]``; without
``--ledger`` the knob is read from ``<repo-root>/.hstack.yaml``, and unset means nothing to check.
``--write [--add-module M]...`` seeds or refreshes the ledger from the current tree, for adoption in one PR; it never
runs in CI.

Exit: 0 clean (or no ledger declared), 1 a rule is broken (every finding named), 2 the knob, the ledger or the
base ref cannot be read.
"""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
from collections.abc import Collection
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap_config import (
    CONFIG_PATH,
    HOT_LEDGER_KEY,
    KnobError,
    canonical_prefix,
    hot_ledger_from_config_text,
    hot_ledger_path_ok,
)

EXIT_OK, EXIT_VIOLATION, EXIT_UNREADABLE = 0, 1, 2

Ledger = dict[str, list[str]]

MOVE_IT_OUT = (
    "put the new test in its own `test_<behaviour>.py` beside {module}; pytest collects it with no config. "
    "Editing or fixing a listed test in place is fine; only an APPEND is redirected, and a RENAME counts as one."
)


class LedgerError(Exception):
    """The ledger, the knob or the base ref cannot be read; the message names which and why."""


def qualified_test_names(source: str, filename: str) -> list[str]:
    """Qualified names of every ``test_*`` function in ``source``, in order, duplicates kept.

    Raises ``SyntaxError`` (or ``ValueError`` for a NUL byte) when the module does not parse.
    """
    found: list[str] = []
    _walk(ast.parse(source, filename=filename), "", found)
    return found


def _walk(node: ast.AST, prefix: str, found: list[str]) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            _walk(child, f"{prefix}{child.name}.", found)
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if child.name.startswith("test_"):
                found.append(f"{prefix}{child.name}")
            _walk(child, f"{prefix}{child.name}.", found)
        else:
            _walk(child, prefix, found)


def _module_key_ok(value: object) -> bool:
    return canonical_prefix(value) and str(value).endswith(".py")


def _entry_problem(module: object, names: object) -> str | None:
    """Why one ledger entry is malformed, or ``None``."""
    if not _module_key_ok(module):
        return f"key {module!r} is not a repo-relative path to a .py file"
    if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
        return f"{module}: the value must be a list of qualified test names"
    if len(set(names)) != len(names):
        return f"{module}: a name is listed twice (one test, one slot)"
    if names != sorted(names):
        return f"{module}: the names are not sorted (store them sorted, so a removal is a one-line diff)"
    return None


def parse_ledger(text: str, source: str) -> Ledger:
    """The ledger ``text`` holds, refusing any shape that would weaken the check; ``source`` names it in errors."""
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LedgerError(f"{source} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict) or not raw:
        raise LedgerError(
            f"{source} must be a non-empty JSON object mapping each hot module to its test names; "
            f"to check nothing, remove `quality.{HOT_LEDGER_KEY}` instead"
        )
    problems = [why for module, names in sorted(raw.items()) if (why := _entry_problem(module, names))]
    if problems:
        raise LedgerError(f"{source} is malformed:\n  " + "\n  ".join(problems))
    return {str(module): list(names) for module, names in raw.items()}


def _read_names(root: Path, module: str) -> tuple[list[str] | None, str | None]:
    """``(names, None)`` for a module that exists and parses, else ``(None, why)``."""
    path = root / module
    if not path.is_file():
        return None, f"the ledger lists {module}, which does not exist"
    try:
        return qualified_test_names(path.read_text(encoding="utf-8"), module), None
    except (SyntaxError, ValueError, UnicodeDecodeError) as exc:
        return None, f"{module} does not parse, so its tests cannot be counted: {exc}"


def module_problems(root: Path, module: str, allowed: list[str], ledger_rel: str) -> list[str]:
    """Every rule one listed module breaks, each with what to do about it."""
    if not (root / module).is_file():
        return [
            f"the ledger lists {module}, which does not exist. Fix: if you split or deleted it, remove its entry "
            f"from {ledger_rel} in this PR; if you moved or renamed it, list the new path with its test names"
        ]
    names, why = _read_names(root, module)
    if names is None:
        return [f"{why}. Fix the module so it parses"]
    problems: list[str] = []
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        problems.append(f"{module} defines {', '.join(repeated)} more than once; only the last one runs")
    added = sorted(set(names) - set(allowed))
    if added:
        problems.append(f"{module} gained tests its ledger does not list: {', '.join(added)}. Fix: " +
                        MOVE_IT_OUT.format(module=module))
    stale = sorted(set(allowed) - set(names))
    if stale:
        problems.append(f"{ledger_rel} lists tests {module} no longer has: {', '.join(stale)}. Fix: remove "
                        f"{', '.join(stale)} from {ledger_rel} in this PR (each stale name is a free slot)")
    return problems


def tree_problems(root: Path, ledger: Ledger, ledger_rel: str) -> list[str]:
    """Every rule the tree under ``root`` breaks against ``ledger``."""
    return [p for module, allowed in sorted(ledger.items()) for p in module_problems(root, module, allowed, ledger_rel)]


def growth_problems(root: Path, base: Ledger, head: Ledger, ledger_rel: str) -> list[str]:
    """What the PR's ledger grants that the base ledger did not: a new name, or a still-present module delisted."""
    problems: list[str] = []
    for module, base_names in sorted(base.items()):
        if module not in head:
            if (root / module).is_file():
                problems.append(
                    f"{ledger_rel} drops {module}, which still exists, so it would be unguarded. Fix: a module "
                    "leaves the ledger only once it is split out or deleted"
                )
            continue
        granted = sorted(set(head[module]) - set(base_names))
        if granted:
            problems.append(
                f"{ledger_rel} grants {module} names its base ledger does not list: {', '.join(granted)}. An "
                f"append through the ledger is still an append. Fix: remove them from {ledger_rel} and "
                + MOVE_IT_OUT.format(module=module)
            )
    return problems


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)


def _base_has_ledger(root: Path, base_ref: str, ledger_rel: str) -> bool:
    """Whether ``base_ref``'s tree lists ``ledger_rel``; a tree Git cannot read is a :class:`LedgerError`.

    ``ls-tree`` exits 0 with no output for an absent path and non-zero when the
    tree itself cannot be read (hstack#4868): only the first means "no base ledger".
    The path is a literal, never pathspec magic: ``:x.json`` is that file, not ``x.json`` (hstack#5141).
    """
    listed = _git(root, "--literal-pathspecs", "ls-tree", "--full-tree", "-z", f"{base_ref}^{{commit}}", "--",
                  ledger_rel)
    if listed.returncode != 0:
        raise LedgerError(
            f"git ls-tree {base_ref} -- {ledger_rel} failed (exit {listed.returncode}): {listed.stderr.strip()}; "
            "whether the base has the ledger cannot be judged, so its growth is not skipped"
        )
    return bool(listed.stdout)


def read_base_ledger(root: Path, base_ref: str, ledger_rel: str) -> Ledger | None:
    """The ledger as ``base_ref`` has it; ``None`` when the base has no such file."""
    if _git(root, "rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}").returncode != 0:
        raise LedgerError(f"base ref {base_ref!r} is not a commit in {root}; the ledger growth cannot be judged")
    if not _base_has_ledger(root, base_ref, ledger_rel):
        return None
    shown = _git(root, "show", f"{base_ref}:{ledger_rel}")
    if shown.returncode != 0:
        raise LedgerError(f"git show {base_ref}:{ledger_rel} failed: {shown.stderr.strip()}")
    return parse_ledger(shown.stdout, f"{ledger_rel} at {base_ref}")


def resolve_ledger_path(root: Path, explicit: str | None) -> str | None:
    """The ledger path: ``--ledger`` when given, else the knob in ``<root>/.hstack.yaml``; ``None`` means off."""
    if explicit is not None:
        if not hot_ledger_path_ok(explicit):
            raise LedgerError(f"--ledger {explicit!r} must be a repo-relative path to a .json file")
        return explicit
    config = root / CONFIG_PATH
    if not config.is_file():
        return None
    try:
        return hot_ledger_from_config_text(config.read_text(encoding="utf-8"), str(config))
    except KnobError as exc:
        raise LedgerError(str(exc)) from exc


def load_head_ledger(root: Path, ledger_rel: str) -> Ledger:
    """The ledger in the tree; a declared ledger that is missing fails naming the knob and the file."""
    path = root / ledger_rel
    if not path.is_file():
        raise LedgerError(
            f"`quality.{HOT_LEDGER_KEY}` names {ledger_rel}, which does not exist in {root}. Fix: seed it with "
            f"`check_hot_test_modules.py --write --add-module <module>`, or remove the key"
        )
    return parse_ledger(path.read_text(encoding="utf-8"), ledger_rel)


def check(root: Path, ledger_rel: str, base_ref: str | None) -> list[str]:
    """Every finding for the tree under ``root``; with ``base_ref``, the ledger's growth over the base too."""
    head = load_head_ledger(root, ledger_rel)
    problems = tree_problems(root, head, ledger_rel)
    if base_ref is not None:
        base = read_base_ledger(root, base_ref, ledger_rel)
        if base is None:
            print(f"hot-test-modules: base {base_ref} has no {ledger_rel}; the ledger's growth is not judged")
        else:
            problems += growth_problems(root, base, head, ledger_rel)
    return problems


def own_change(root: Path, base: str) -> tuple[str, frozenset[str]]:
    """The commit at which HEAD left ``base``, and every path HEAD changed since: both paths of a rename."""
    left = _git(root, "merge-base", base, "HEAD")
    start = left.stdout.strip()
    shown = _git(root, "diff", "--name-only", "--no-renames", "-z", start, "HEAD") if left.returncode == 0 else left
    if shown.returncode != 0:
        raise LedgerError(f"git cannot say what this branch changed since it left {base} (exit {shown.returncode}): "
                          f"{shown.stderr.strip() or 'they share no commit'}")
    return start, frozenset(path for path in shown.stdout.split("\0") if path)


def _write_committed(root: Path, modules: Collection[str], into: Path) -> None:
    """HEAD's version of each of ``modules`` under ``into``; one that HEAD does not have is not written."""
    if not modules:
        return  # without a path ``ls-tree`` would list the whole tree
    listed = _git(root, "--literal-pathspecs", "ls-tree", "-r", "--full-tree", "--name-only", "-z", "HEAD", "--",
                  *modules)
    if listed.returncode != 0:
        raise LedgerError(f"git ls-tree HEAD failed (exit {listed.returncode}): {listed.stderr.strip()}")
    for module in filter(None, listed.stdout.split("\0")):
        shown = subprocess.run(["git", "-C", str(root), "show", f"HEAD:{module}"], capture_output=True, check=False)
        if shown.returncode != 0:
            raise LedgerError(f"git show HEAD:{module} failed: {shown.stderr.decode(errors='replace').strip()}")
        (into / module).parent.mkdir(parents=True, exist_ok=True)
        (into / module).write_bytes(shown.stdout)


def check_own_change(root: Path, ledger_rel: str, base: str) -> list[str]:
    """What the branch at HEAD brings itself. The base may owe a repair in a module this branch left alone, and its
    ledger may have lost names since the branch left it: neither is this branch's to answer for.

    Read from the commit, never from the disk: a sparse checkout holds a part of the listed modules, and one that is
    only absent there would read as deleted."""
    start, changed = own_change(root, base)
    head = read_base_ledger(root, "HEAD", ledger_rel)
    if head is None:
        raise LedgerError(f"`quality.{HOT_LEDGER_KEY}` names {ledger_rel}, which the commit at HEAD does not hold. "
                          "Fix: commit it, or remove the key")
    before = read_base_ledger(root, start, ledger_rel) or {}
    own = {module: names for module, names in head.items() if module in changed or before.get(module) != names}
    with TemporaryDirectory(prefix="hot-test-modules-") as folder:
        tree = Path(folder)
        _write_committed(root, {*own, *(before.keys() - head.keys())}, tree)
        return tree_problems(tree, own, ledger_rel) + growth_problems(tree, before, head, ledger_rel)


def seed_ledger(root: Path, ledger_rel: str, add_modules: list[str]) -> Ledger:
    """The ledger the current tree implies for the listed modules plus ``add_modules``."""
    path = root / ledger_rel
    existing = parse_ledger(path.read_text(encoding="utf-8"), ledger_rel) if path.is_file() else {}
    bad = [module for module in add_modules if not _module_key_ok(module) or not (root / module).is_file()]
    if bad:
        raise LedgerError(f"--add-module names no repo-relative .py file under {root}: {', '.join(bad)}")
    seeded: Ledger = {}
    for module in sorted(set(existing) | set(add_modules)):
        names, why = _read_names(root, module)
        if names is None and (root / module).is_file():
            # Only a vanished module may leave the ledger: dropping one that exists but does not parse would turn
            # the check's own failure into a ledger that never guards it.
            raise LedgerError(f"{why}; fix it before seeding")
        if names is None:
            print(f"hot-test-modules: dropping {module} from the ledger: {why}")
            continue
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise LedgerError(f"{module} defines {', '.join(repeated)} more than once; fix it before seeding")
        seeded[module] = sorted(names)
    if not seeded:
        raise LedgerError("the seeded ledger would list no module; name one with --add-module")
    return seeded


def write_ledger(root: Path, ledger_rel: str, add_modules: list[str]) -> int:
    """Write the seeded ledger to ``<root>/<ledger_rel>``, sorted, one name per line."""
    ledger = seed_ledger(root, ledger_rel, add_modules)
    path = root / ledger_rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    count = sum(len(names) for names in ledger.values())
    print(f"hot-test-modules: wrote {ledger_rel}: {len(ledger)} module(s), {count} test name(s)")
    return EXIT_OK


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0] if __doc__ else None)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="the tree to judge (default: cwd)")
    parser.add_argument("--ledger", help=f"the ledger path (default: `quality.{HOT_LEDGER_KEY}`)")
    against = parser.add_mutually_exclusive_group()
    against.add_argument("--base-ref", help="also refuse ledger growth over this commit's ledger")
    against.add_argument("--own-change", metavar="BASE", help="judge only what HEAD changed since it left BASE")
    parser.add_argument("--write", action="store_true", help="seed or refresh the ledger from the tree (not CI)")
    parser.add_argument("--add-module", action="append", default=[], help="with --write: a module to list")
    return parser


def _run(args: argparse.Namespace) -> int:
    root = args.repo_root.resolve()
    ledger_rel = resolve_ledger_path(root, args.ledger)
    if ledger_rel is None:
        print(f"hot-test-modules: {CONFIG_PATH} sets no `quality.{HOT_LEDGER_KEY}`; nothing to check")
        return EXIT_OK
    if args.write:
        return write_ledger(root, ledger_rel, list(args.add_module))
    problems = (check_own_change(root, ledger_rel, args.own_change) if args.own_change
                else check(root, ledger_rel, args.base_ref))
    for problem in problems:
        print(f"::error title=hot-test-modules::{problem}", flush=True)
    if problems:
        print(f"hot-test-modules: {len(problems)} finding(s) against {ledger_rel}")
        return EXIT_VIOLATION
    print(f"hot-test-modules: {ledger_rel} matches the tree")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.add_module and not args.write:
        print("hot-test-modules: --add-module needs --write", file=sys.stderr)
        return EXIT_UNREADABLE
    try:
        return _run(args)
    except LedgerError as exc:
        print(f"::error title=hot-test-modules::{exc}", flush=True)
        return EXIT_UNREADABLE


if __name__ == "__main__":
    sys.exit(main())
