#!/usr/bin/env python3
"""Every alembic migration a change adds declares its class, and the migration graph keeps one head.

Migration governance for a repository whose schema is managed by alembic (plan row b26, ported from the reference
consumer's ``alembic_migration_classes.py`` and ``check_alembic_graph.py``). It is ON for a repository that has an
alembic environment and SILENT, exit 0, for one that has none. An environment is recognised by its own files, an
``env.py`` and a ``script.py.mako`` beside a ``versions/`` directory; ``alembic.versions_dir`` names the directory
of a repository laid out otherwise (or picks one environment out of several).

A CHANGE (``--merge-commit``, ``--base``) that touches no version file is not judged. One that does is refused when
it INTRODUCES a second head, a revision id claimed twice, a cycle or a missing parent (a defect the base already
carries is printed and refuses nothing, so its repair can merge), and when a migration it adds or edits

* is new and declares no ``migration_class``, or drops the class it had;
* declares a class in a form that states nothing (an unknown class, no reason, a value computed at run time);
* contradicts its class (``alembic_migration_class.py`` holds the classes and the tripwire);
* goes after a data-gated migration that is not declared applied, or declares a gate that says nothing
  (``alembic_data_gate.py``).

An edited migration that never had a class still needs none: it predates the rule.

A TREE (``--tree``) is judged on its graph alone, and EVERY defect refuses: two changes that were each clean against
their own base can fork the chain once both are merged, and only the merged branch shows it.

The graph is read by ``alembic_union_graph.py``: ``revision`` and ``down_revision`` come from ``ast.literal_eval``
and no migration is imported. A migration that uses ``globals()`` without rebinding either name is read here, where the
opt-in merge guard refuses it. No approval is asked of a migration: its class says when it may be applied.

Knobs, the optional ``alembic:`` block of ``.hstack.yaml``, read from the BASE of a change so that a change cannot
relax its own check: ``versions_dir``; ``single_head: false`` for a repository that keeps several heads on purpose
(branch labels, ``upgrade heads``); ``migration_classes: false`` to check the graph alone; ``row_keys``, each table's
primary and unique key columns, without which no ``row_bounded`` UPDATE or DELETE on it is proven keyed;
``hot_tables``, the tables a ``check_widen`` migration may never name; and ``import_roots``, the directories Python
imports the application from, where a ``row_bounded`` migration's helpers are read (``alembic_migration_helpers.py``).

Usage
    python3 scripts/check_alembic_migrations.py --base origin/main     # HEAD against main
    python3 scripts/check_alembic_migrations.py --merge-commit HEAD    # CI: the PR merge commit
    python3 scripts/check_alembic_migrations.py --tree HEAD            # CI on the default branch

Exit codes: 0 clean, or no alembic here; 1 a finding (stderr); 2 the config, git or a version file could not be read,
which is never reported as clean.
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parent))

from alembic_data_gate import declared_gate, misplaced_gates  # noqa: E402 - sys.path bootstrap precedes the import
from alembic_migration_bounded import Limits  # noqa: E402 - same bootstrap
from alembic_migration_class import (  # noqa: E402 - same bootstrap
    CLASS_NAME,
    CLASS_NAMES,
    DeclarationError,
    class_violations,
    declared_class,
)
from alembic_migration_helpers import ReadModule, application_modules, default_roots  # noqa: E402 - same bootstrap
from alembic_migration_source import REASON_NAME, table_name  # noqa: E402 - same bootstrap
from alembic_union_graph import (  # noqa: E402 - same bootstrap
    Migration,
    RevisionGraph,
    UnionUnreadableError,
    checked_versions_dir,
    inherited_defects,
    introduced_findings,
    parse_migration,
)
from check_runner_targets import CheckError, config_mapping  # noqa: E402 - same bootstrap
from conflict_autoresolve_alembic import batch_sources, version_files  # noqa: E402 - same bootstrap
from conflict_autoresolve_git import GitUnreadableError  # noqa: E402 - same bootstrap
from function_size_cap_git import GitError, paths_in_revision, read_revision  # noqa: E402 - same bootstrap

NAME = "check_alembic_migrations"
CONFIG_PATH = ".hstack.yaml"
BLOCK = "alembic"
KEYS = ("versions_dir", "single_head", "migration_classes", "row_keys", "hot_tables", "import_roots")
_TEMPLATE = "script.py.mako"
_FORK_HINT = ("each was right on its own branch: join them with a no-op merge migration (`alembic merge`), "
              "never by renumbering one")
_DECLARE_HINT = (f"declare it in the version file: `{CLASS_NAME} = \"...\"` ({' or '.join(CLASS_NAMES)}) and "
                 f"`{REASON_NAME} = \"...\"`")


@dataclass(frozen=True)
class Policy:
    """The ``alembic:`` knobs; the defaults are the whole check on the environments found."""

    versions_dir: str | None = None
    single_head: bool = True
    migration_classes: bool = True
    limits: Limits = field(default_factory=Limits)
    #: Where Python imports the application from ("" is the repository's root); empty: ``default_roots``.
    import_roots: tuple[str, ...] = ()

    def modules(self, repo: Path, revision: str, paths: frozenset[str], directory: str) -> ReadModule:
        """The reader of the application modules the migrations of ``directory`` import at ``revision``."""
        return application_modules(repo, revision, paths, self.import_roots or default_roots(directory))


@dataclass
class Verdict:
    """What judging one or more environments found, and what is worth saying without refusing."""

    findings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def read_policy(text: str, source: str) -> Policy:
    """The ``alembic:`` block of a ``.hstack.yaml`` text; an absent file, or one never naming alembic, has none.

    The word is looked for first, so a repository whose config never names alembic needs no YAML parser here."""
    block = config_mapping(text, source).get(BLOCK, {}) if BLOCK in text else {}
    if not isinstance(block, dict):
        raise CheckError(f"{source}: `{BLOCK}` must be a mapping of {', '.join(KEYS)}; got {block!r}")
    values = cast(dict[object, object], block)
    unknown = sorted(str(key) for key in values if key not in KEYS)
    if unknown:
        raise CheckError(f"{source}: `{BLOCK}` has unknown keys: {', '.join(unknown)}. Allowed: {', '.join(KEYS)}")
    directory = values.get("versions_dir")
    if "versions_dir" in values and not isinstance(directory, str):
        raise CheckError(f"{source}: `{BLOCK}.versions_dir` must be a repo-relative directory; got {directory!r}")
    return Policy(checked_versions_dir(directory) if isinstance(directory, str) else None,
                  _flag(values, "single_head", source), _flag(values, "migration_classes", source),
                  Limits(_row_keys(values.get("row_keys", {}), source),
                         _names(values.get("hot_tables", []), f"{source}: `{BLOCK}.hot_tables`", empty=True)),
                  _import_roots(values.get("import_roots", []), source))


def _flag(values: Mapping[object, object], key: str, source: str) -> bool:
    value = values.get(key, True)
    if not isinstance(value, bool):
        raise CheckError(f"{source}: `{BLOCK}.{key}` must be true or false; got {value!r}")
    return value


def _names(value: object, where: str, *, empty: bool) -> frozenset[str]:
    """A list of table or column names, in the form the class checks compare."""
    items = cast(list[object], value) if isinstance(value, list) else [None]
    if (not items and not empty) or not all(isinstance(item, str) and item.strip() for item in items):
        raise CheckError(f"{where} must be a list of names; got {value!r}")
    return frozenset(table_name(str(item)) for item in items)


def _row_keys(value: object, source: str) -> dict[str, frozenset[str]]:
    where = f"{source}: `{BLOCK}.row_keys`"
    if not isinstance(value, dict) or not all(isinstance(table, str) and table.strip() for table in value):
        raise CheckError(f"{where} must map each table to its key columns; got {value!r}")
    return {table_name(table): _names(columns, f"{where}.{table}", empty=False)
            for table, columns in cast(dict[str, object], value).items()}


def _import_roots(value: object, source: str) -> tuple[str, ...]:
    items = cast(list[object], value) if isinstance(value, list) else [None]
    if not all(isinstance(item, str) for item in items):
        raise CheckError(f"{source}: `{BLOCK}.import_roots` must be a list of repo-relative directories ('.' for the "
                         f"root); got {value!r}")
    return tuple("" if item == "." else checked_versions_dir(str(item)) for item in items)


def _holds(paths: frozenset[str], directory: str) -> bool:
    """Whether ``directory`` itself holds a ``.py`` file, as alembic reads it (never recursively)."""
    return any(path.startswith(f"{directory}/") and path.endswith(".py") and "/" not in path[len(directory) + 1:]
               for path in paths)


def environments(paths: frozenset[str]) -> list[str]:
    """The ``versions`` directory of every alembic environment tracked in ``paths`` that holds a version file."""
    roots: Iterable[str] = (path[: -len(_TEMPLATE)] for path in paths
                            if path == _TEMPLATE or path.endswith(f"/{_TEMPLATE}"))
    return sorted(f"{root}versions" for root in roots if f"{root}env.py" in paths and _holds(paths, f"{root}versions"))


def migration_directories(paths: frozenset[str], policy: Policy) -> list[str]:
    """The configured directory when it holds version files, else every environment found."""
    if policy.versions_dir is not None and _holds(paths, policy.versions_dir):
        return [policy.versions_dir]
    return environments(paths)


def _graph(sources: list[tuple[str, str]]) -> RevisionGraph:
    return RevisionGraph(tuple(parse_migration(path, text, allow_reflection=True) for path, text in sources))


def _base_graph(sources: list[tuple[str, str]], verdict: Verdict) -> RevisionGraph:
    """The base's graph without the files it cannot read, so that a change repairing one is not refused for it."""
    migrations: list[Migration] = []
    for path, text in sources:
        try:
            migrations.append(parse_migration(path, text, allow_reflection=True))
        except UnionUnreadableError as error:
            verdict.notes.append(f"the base already carries an unreadable migration: {error}")
    return RevisionGraph(tuple(migrations))


def _class_findings(path: str, text: str, before: str | None, limits: Limits, read: ReadModule) -> list[str]:
    """Why one added or edited migration is refused for its class. ``before`` is its text in the base, if any."""
    tree = ast.parse(text, filename=path)
    try:
        declaration = declared_class(tree)
    except DeclarationError as error:
        return [f"{path}: {error}"]
    if declaration is None:
        if before is None:
            return [f"{path}: a new migration with no declared class; {_DECLARE_HINT}"]
        return [f"{path}: drops the class it declared in the base; {_DECLARE_HINT}"] if _declared(before) else []
    return [f"{path}: declared {declaration.migration_class.value}, but {why}"
            for why in class_violations(declaration, tree, limits, read)]


def _gate_findings(path: str, text: str) -> list[str]:
    """Why the data gate one added or edited migration declares is refused, if it declares one that says nothing."""
    try:
        declared_gate(ast.parse(text, filename=path))
    except DeclarationError as error:
        return [f"{path}: {error}"]
    return []


def _declared(text: str) -> bool:
    try:
        return declared_class(ast.parse(text)) is not None
    except DeclarationError:
        return True


def _judge(before: list[tuple[str, str]], after: list[tuple[str, str]], policy: Policy, read: ReadModule, *,
           change: bool) -> Verdict:
    """The verdict on one environment: ``after`` against ``before`` (empty for a tree judged on its own)."""
    verdict = Verdict()
    base, head, old = _base_graph(before, verdict), _graph(after), dict(before)
    for finding in introduced_findings(base, head, lambda path: "in the base" if path in old else "in this tree"):
        if finding.kind == "multiple_heads":
            if policy.single_head:
                heads = ", ".join(head.heads())
                verdict.findings.append(f"{len(head.heads())} heads ({heads}), so `alembic upgrade head` refuses: "
                                        + ("re-parent this change's migration on the base's head" if change
                                           else _FORK_HINT))
        else:
            verdict.findings.append(finding.summary)
    verdict.notes += inherited_defects(base, head)
    inherited = misplaced_gates(base, old)
    verdict.findings += [why for pair, why in misplaced_gates(head, dict(after)).items() if pair not in inherited]
    texts = {item.revision: old[item.path] for item in base.migrations}
    for item, (path, text) in zip(head.migrations, after):
        if change and (previous := texts.get(item.revision)) != text:
            verdict.findings += _gate_findings(path, text)
            if policy.migration_classes:
                verdict.findings += _class_findings(path, text, previous, policy.limits, read)
    return verdict


def _base_entries(repo: Path, base: str, directory: str, after: list[tuple[str, str]], head_paths: frozenset[str],
                  policy: Policy) -> list[tuple[str, str]]:
    """``(path, blob)`` of the base's version files: the same directory, else the one it was moved from.

    Moved from: an environment of the base that the head no longer holds, the one sharing the most unchanged files.
    One still in place, or sharing none, is another chain: a new environment is judged on its own."""
    paths = paths_in_revision(repo, base)
    if _holds(paths, directory):
        return version_files(repo, base, directory)
    blobs = {blob for _path, blob in after}
    held = {*environments(paths), *migration_directories(paths, policy)}
    gone = [version_files(repo, base, old) for old in sorted(held) if not _holds(head_paths, old)]
    shared = {len(blobs & {blob for _path, blob in entries}): entries for entries in gone}
    return shared[max(shared)] if max(shared, default=0) else []


def collect(repo: Path, base: str | None, head: str) -> dict[str, Verdict]:
    """The verdict of every environment of ``head`` that ``base`` does not hold unchanged (``base`` None: all)."""
    rule = base or head
    config = read_revision(repo, rule, CONFIG_PATH) if CONFIG_PATH in paths_in_revision(repo, rule) else ""
    policy = read_policy(config, f"{CONFIG_PATH} at {rule}")
    verdicts: dict[str, Verdict] = {}
    head_paths = paths_in_revision(repo, head)
    directories = migration_directories(head_paths, policy)
    if policy.versions_dir is not None and policy.versions_dir not in directories:
        verdicts[policy.versions_dir] = Verdict(notes=[f"`{BLOCK}.versions_dir` holds no version file at {head}"])
    for directory in directories:
        after = version_files(repo, head, directory)
        before = _base_entries(repo, base, directory, after, head_paths, policy) if base else []
        if after != before:
            verdicts[directory] = _judge(batch_sources(repo, before), batch_sources(repo, after), policy,
                                         policy.modules(repo, head, head_paths, directory), change=base is not None)
    return verdicts


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Alembic migrations declare their class; the graph keeps one head.")
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--base", help="judge --head (default HEAD) against this revision")
    where.add_argument("--merge-commit", help="judge this merge commit against its first parent (CI)")
    where.add_argument("--tree", help="judge the graph of this one revision, every defect included")
    parser.add_argument("--head", default="HEAD", help="the revision judged with --base (default HEAD)")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="the repository (default: cwd)")
    return parser


def _report(verdicts: Mapping[str, Verdict]) -> int:
    for directory, verdict in verdicts.items():
        for note in verdict.notes:
            print(f"{NAME}: {directory}: note: {note}")
        for finding in verdict.findings:
            print(f"{NAME}: {directory}: {finding}", file=sys.stderr)
        if not verdict.findings and not verdict.notes:
            print(f"{NAME}: {directory}: clean")
    return 1 if any(verdict.findings for verdict in verdicts.values()) else 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.tree:
        base, head = None, args.tree
    else:
        base, head = (f"{args.merge_commit}^1", args.merge_commit) if args.merge_commit else (args.base, args.head)
    try:
        return _report(collect(args.repo_root.resolve(), base, head))
    except (GitError, GitUnreadableError, CheckError, UnionUnreadableError) as error:
        print(f"{NAME}: unreadable, which is not clean: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
