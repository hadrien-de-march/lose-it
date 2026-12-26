"""A DATA-GATED migration waits for an operation to finish, not for a deploy: it parks at the end of the chain.

Its ``upgrade()`` refuses until something outside the schema is done (old records drained, a backfill ended). Read as
an ordinary migration, it would hold every deploy back for days while nothing is wrong. Two literals of the version
file declare it (plan row b26b)::

    migration_data_gate = "the old accounts are drained: no open row is left in legacy_position"
    migration_data_gate_applied = "2026-10-14: alembic_version read 0443 on the production database"   # once applied

A gate blocks only itself. While it is owed, it has exactly one parent and nothing goes after it: a new migration is put
BEFORE it, as its parent. A deploy applies everything up to that parent and names the gate (``deploy_migrations.py``,
the ``deploy`` group). The second literal is the proof about the production database; later migrations may then follow,
and on another database, where the revision is still pending, it is a migration like any other.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass

from alembic_migration_class import DeclarationError, plain_literal
from alembic_migration_source import APPLIED_NAME, GATE_NAME
from alembic_union_graph import RevisionGraph


@dataclass(frozen=True)
class DataGate:
    """What a data-gated migration waits for, and the proof that production applied it (None: still owed)."""

    waits_for: str
    applied: str | None = None


def declared_gate(tree: ast.Module) -> DataGate | None:
    """The gate a version file declares, or None; DeclarationError when a declaration says nothing."""
    values = {name: plain_literal(tree, name) for name in (GATE_NAME, APPLIED_NAME)}
    for name, value in values.items():
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise DeclarationError(f"`{name}` is {value!r}; write what the migration waits for (`{GATE_NAME}`) or the "
                                   f"proof that production applied it (`{APPLIED_NAME}`)")
    waits_for, applied = values[GATE_NAME], values[APPLIED_NAME]
    if waits_for is None:
        if applied is not None:
            raise DeclarationError(f"declares `{APPLIED_NAME}` without `{GATE_NAME}`")
        return None
    return DataGate(" ".join(str(waits_for).split()), None if applied is None else " ".join(str(applied).split()))


def owed_gate(text: str) -> DataGate | None:
    """The gate of a version file that production has not applied, or None. A malformed declaration counts as owed."""
    if GATE_NAME not in text:
        return None
    try:
        gate = declared_gate(ast.parse(text))
    except (DeclarationError, SyntaxError) as error:
        return DataGate(f"unknown: its declaration cannot be read ({error})")
    return gate if gate is not None and gate.applied is None else None


def misplaced_gates(graph: RevisionGraph, texts: Mapping[str, str]) -> dict[tuple[str, str], str]:
    """The finding of each gate still owed that a deploy could not park. ``texts``: by path.

    ``(gate, child)`` for a migration that goes after it, ``(gate, "")`` for a gate without exactly one parent."""
    gates = {item.revision for item in graph.migrations if owed_gate(texts.get(item.path, "")) is not None}
    parents = {(item.revision, ""): (
        f"{item.path}: {item.revision} waits for data (`{GATE_NAME}`) and has {len(item.parents)} parents, not exactly "
        "one, so no deploy could stop before it. Give it the last ordinary migration as its only parent; two branches "
        "are joined first, by a merge migration of their own")
        for item in graph.migrations if item.revision in gates and len(item.parents) != 1}
    return parents | {(parent, item.revision): (
        f"{item.path}: goes after {parent}, whose `{GATE_NAME}` is not declared applied: {parent} would block it and "
        f"every deploy. Put it before the gate (give {parent} the parent {item.revision}); or, once the production "
        f"database reads {parent}, write that proof in the `{APPLIED_NAME}` of {parent}")
        for item in graph.migrations for parent in item.parents if parent in gates}
