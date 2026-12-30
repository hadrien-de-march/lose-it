"""The DECLARED class of an alembic migration: may it be applied at any hour, or only in the deploy window?

Ported from the reference consumer's ``alembic_migration_classes.py`` (plan row b26). A clock can size how long a
migration waits for a lock, never how long it HOLDS one on a table the running code reads. So the author states it
where the migration is reviewed, as plain module-level literals of the version file itself::

    migration_class = "online_safe"
    migration_class_reason = "one new empty table and its index; no existing table is read, altered or locked"

THE CLASSES
    ``online_safe``   the revision only adds, under a bounded lock: a new table, a column that is nullable or has a
                      constant default, an index on a table the same revision creates or built CONCURRENTLY.
    ``row_bounded``   it only writes rows it selects by key, under a ``lock_timeout`` of 5 s or less.
    ``check_widen``   it replaces one CHECK on one small table, added NOT VALID then validated, under the same timeout.
                      The file also declares ``migration_check_widen = {"table": ..., "max_rows": ...,
                      "rows_basis": ..., "no_hot_path": ...}``.
    ``needs_window``  everything else: a rewrite, a backfill, any other constraint change, a drop. It is applied in the
                      consumer's deploy window.

The class says WHEN a migration may be applied. It is not an approval, and none is asked of a migration.

:func:`class_violations` holds a declaration to its source. For ``online_safe`` it is a TRIPWIRE beside the review,
not a proof: it reads every string and every call of the file outside ``downgrade()``, docstrings and the reason, and
names each statement it KNOWS rewrites, backfills, drops or takes a lock for the length of a scan. It does not see SQL
assembled from values only known at run time, a helper imported from the application, a SQLAlchemy statement built
before it is executed, a volatile column default, or a foreign key's lock on the table it references: the ``reason``
and its reviewer stay the control for those. ``row_bounded`` and ``check_widen`` are closed lists
(``alembic_migration_bounded.py``, ``alembic_migration_widen.py``). ``needs_window`` promises nothing, so nothing
contradicts it.

All three read the file outside ``downgrade()``, so each refuses a file that names ``downgrade`` elsewhere. That too is
a TRIPWIRE for an ``upgrade()`` that undoes first or shares a step, not a sandbox: a function reached without its name
(``globals()``, an imported helper) is not seen, as ``alembic_union_bindings.py`` says of its own reading.

Nothing here imports a migration. ``check_alembic_migrations.py`` and the deploy's ``deploy_migrations.py`` call it.
"""

from __future__ import annotations

import ast
import enum
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Final

from alembic_migration_bounded import Limits, row_bounded_violations
from alembic_migration_helpers import ReadModule
from alembic_migration_source import REASON_NAME, UNREAD, applied_nodes, called, part_of, table_name, text_of
from alembic_migration_widen import WidenTarget, check_widen_violations
from alembic_union_bindings import dynamic_binding_lines
from alembic_union_graph import module_level_value

CLASS_NAME: Final = "migration_class"
WIDEN_NAME: Final = "migration_check_widen"
_WIDEN_TEXTS: Final = ("table", "rows_basis", "no_hot_path")


class MigrationClass(enum.Enum):
    ONLINE_SAFE = "online_safe"
    ROW_BOUNDED = "row_bounded"
    CHECK_WIDEN = "check_widen"
    NEEDS_WINDOW = "needs_window"


CLASS_NAMES: Final = tuple(item.value for item in MigrationClass)
#: The classes a deploy may apply by itself at any hour.
ANY_HOUR: Final = frozenset({MigrationClass.ONLINE_SAFE, MigrationClass.ROW_BOUNDED, MigrationClass.CHECK_WIDEN})

#: SQL an ``online_safe`` revision must not carry. ``DROP TRIGGER`` and ``DROP FUNCTION`` are absent on purpose: the
#: idempotent pattern is ``DROP TRIGGER IF EXISTS`` then ``CREATE TRIGGER`` on a table the same revision creates.
FORBIDDEN_SQL: Final[tuple[tuple[re.Pattern[str], str], ...]] = tuple(
    (re.compile(pattern, re.IGNORECASE), why)
    for pattern, why in (
        (r"\bDROP\s+(TABLE|COLUMN|INDEX|CONSTRAINT|VIEW|MATERIALIZED)\b", "drops an object"),
        (r"\bALTER\s+COLUMN\b", "alters a column (type, default or nullability)"),
        (r"\bRENAME\b", "renames an object the running code names"),
        (r"\bTRUNCATE\b", "truncates a table"),
        (r"\bDELETE\s+FROM\b", "deletes rows"),
        (r"\bUPDATE\s+(?:ONLY\s+)?[\w.\"{}]+(?:\s*\*)?(?:\s+(?:AS\s+)?[\w\"{}]+)?\s+SET\b",
         "updates rows (a backfill)"),
        (r"\bINSERT\s+INTO\b", "inserts rows"),
        (r"\bADD\s+CONSTRAINT\b", "adds a constraint (validates every row under a lock)"),
        (r"\bSET\s+NOT\s+NULL\b", "sets NOT NULL (scans the table under a lock)"),
        (r"\b(VACUUM|CLUSTER|REINDEX|LOCK\s+TABLE)\b", "takes a table-long lock"),
    )
)
#: The alembic operations with the same effects, whatever object they are called on (``op``, a batch).
FORBIDDEN_OPERATIONS: Final = frozenset({
    "drop_table", "drop_column", "drop_index", "drop_constraint", "alter_column", "rename_table",
    "create_foreign_key", "create_unique_constraint", "create_check_constraint", "create_primary_key",
    "create_exclude_constraint", "bulk_insert", "batch_alter_table",
})
#: SQLAlchemy statements that write rows, refused inside an ``execute(...)`` (``dict.update`` elsewhere is plain code).
ROW_WRITES: Final = frozenset({"insert", "update", "delete"})
_CREATE_TABLE: Final = re.compile(r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"{}]+)", re.IGNORECASE)
_CREATE_INDEX: Final = re.compile(
    r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?!CONCURRENTLY\b)(?:IF\s+NOT\s+EXISTS\s+)?(?:(?!ON\b)\S+\s+)?"
    r"ON\s+(?:ONLY\s+)?([\w.\"{}]+)", re.IGNORECASE)


class DeclarationError(ValueError):
    """The file declares its class in a form that states nothing; the message says what to write."""


@dataclass(frozen=True)
class Declaration:
    """A file's class, its reason, and for ``check_widen`` (only) the table it widens a CHECK of."""

    migration_class: MigrationClass
    reason: str
    widen: WidenTarget | None = None


def plain_literal(tree: ast.Module, name: str) -> object | None:
    """The value a plain module-level assignment gives ``name``; None when the file never binds it."""
    lines = dynamic_binding_lines(tree, name, allow_reflection=True)
    if lines:
        raise DeclarationError(f"`{name}` is bound at run time at line(s) {', '.join(map(str, lines))}; "
                               "write it once, as a plain module-level literal")
    node = module_level_value(tree, name)
    if node is None:
        return None
    try:
        value: object = ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError) as error:
        raise DeclarationError(f"`{name}` is {ast.unparse(node)}, not a plain literal") from error
    if value is None:
        raise DeclarationError(f"`{name}` is None; leave it out or give it a value")
    return value


def _widen_target(value: object) -> WidenTarget:
    """The ``migration_check_widen`` literal, every key given and none unknown."""
    keys = sorted({*_WIDEN_TEXTS, "max_rows"})
    if not isinstance(value, dict) or set(value) != set(keys):
        raise DeclarationError(f"check_widen needs `{WIDEN_NAME}`, a literal with exactly {keys}; got {value!r}")
    rows = value["max_rows"]
    if isinstance(rows, bool) or not isinstance(rows, int):
        raise DeclarationError(f"`{WIDEN_NAME}` max_rows must be a number of rows; got {rows!r}")
    empty = [key for key in _WIDEN_TEXTS if not isinstance(value[key], str) or not value[key].strip()]
    if empty:
        raise DeclarationError(f"`{WIDEN_NAME}` says nothing for {empty}: name the table, where its row bound comes "
                               "from and why no hot path reads it")
    return WidenTarget(value["table"], rows, value["rows_basis"], value["no_hot_path"])


def declared_class(tree: ast.Module) -> Declaration | None:
    """What the version file declares, or None when it declares no class; DeclarationError when it is malformed."""
    name, reason, widen = (plain_literal(tree, item) for item in (CLASS_NAME, REASON_NAME, WIDEN_NAME))
    if name is None:
        if reason is not None or widen is not None:
            raise DeclarationError(f"declares `{REASON_NAME if widen is None else WIDEN_NAME}` without `{CLASS_NAME}`")
        return None
    if name not in CLASS_NAMES:
        raise DeclarationError(f"`{CLASS_NAME}` is {name!r}; the classes are {', '.join(CLASS_NAMES)}")
    if not isinstance(reason, str) or not reason.strip():
        raise DeclarationError(f"declares {name} with no `{REASON_NAME}`: say in one line what the reviewer can "
                               "check against the source")
    if name == MigrationClass.CHECK_WIDEN.value:
        return Declaration(MigrationClass.CHECK_WIDEN, reason, _widen_target(widen))
    if widen is not None:
        raise DeclarationError(f"declares `{WIDEN_NAME}` with class {name}; only check_widen takes it")
    return Declaration(MigrationClass(name), reason)


def _table_argument(node: ast.Call, position: int) -> str:
    """The table an operation names, as :func:`part_of` reads it."""
    values = [item.value for item in node.keywords if item.arg == "table_name"] or node.args[position:position + 1]
    return part_of(values[0]) if values else UNREAD


def _concurrent(node: ast.Call) -> bool:
    return any(item.arg == "postgresql_concurrently" and isinstance(item.value, ast.Constant)
               and item.value.value is True for item in node.keywords)


def _index_violations(calls: list[ast.Call], texts: list[tuple[int, str]]) -> Iterator[str]:
    """Each index built under a lock on a table this revision does not create (a table it cannot read included)."""
    created = {table_name(_table_argument(call, 0)) for call in calls if called(call) == "create_table"}
    created |= {table_name(match.group(1)) for _line, text in texts for match in _CREATE_TABLE.finditer(text)}
    created = {name for name in created if UNREAD not in name}
    why = "blocks its writers while it builds: create the table in the same revision or build it CONCURRENTLY"
    for call in calls:
        if called(call) == "create_index" and not _concurrent(call):
            table = _table_argument(call, 1)
            if table_name(table) not in created:
                yield f"line {call.lineno}: an index on {table} {why}"
    for line, text in texts:
        for match in _CREATE_INDEX.finditer(text):
            if table_name(match.group(1)) not in created:
                yield f"line {line}: SQL index on {match.group(1)} {why}"


def _online_safe_violations(tree: ast.Module) -> tuple[str, ...]:
    """What contradicts an ``online_safe`` declaration, one line per cause (empty: nothing seen)."""
    nodes = applied_nodes(tree)
    texts = [(getattr(node, "lineno", 0), text) for node in nodes if (text := text_of(node))]
    calls = [node for node in nodes if isinstance(node, ast.Call)]
    found = {f"line {line}: SQL {match.group(0)!r} {why}" for line, text in texts
             for pattern, why in FORBIDDEN_SQL if (match := pattern.search(text))}
    found |= {f"line {call.lineno}: {called(call)} is not additive" for call in calls
              if called(call) in FORBIDDEN_OPERATIONS}
    found |= {f"line {inner.lineno}: {called(inner)}() writes rows" for call in calls if called(call) == "execute"
              for inner in ast.walk(call) if isinstance(inner, ast.Call) and called(inner) in ROW_WRITES}
    return tuple(sorted(found | set(_index_violations(calls, texts))))


def _names_downgrade(node: ast.AST) -> bool:
    """A read of the name, an attribute of that name (``command.downgrade``), or an import of it."""
    if isinstance(node, ast.Name):
        return node.id == "downgrade" and isinstance(node.ctx, ast.Load)
    if isinstance(node, ast.alias):
        return node.name.split(".")[-1] == "downgrade"
    return isinstance(node, ast.Attribute) and node.attr == "downgrade"


def _undo_violations(tree: ast.Module) -> tuple[str, ...]:
    """Each place outside ``downgrade()`` that names it, and a decorator of it, which receives the function."""
    decorated = [top for top in tree.body
                 if isinstance(top, ast.FunctionDef) and top.name == "downgrade" and top.decorator_list]
    return tuple(f"line {getattr(node, 'lineno', 0)}: uses downgrade outside itself, and no class reads its body; "
                 "write the steps out in upgrade(), or declare needs_window"
                 for node in (*decorated, *filter(_names_downgrade, applied_nodes(tree))))


def class_violations(declaration: Declaration, tree: ast.Module, limits: Limits, read: ReadModule) -> tuple[str, ...]:
    """What in the file, and in the helpers ``read`` finds for a ``row_bounded`` one, contradicts its declaration."""
    if declaration.migration_class is MigrationClass.NEEDS_WINDOW:
        return ()
    if not any(isinstance(node, ast.FunctionDef) and node.name == "upgrade" for node in tree.body):
        return ("no upgrade() function is defined at module level",)
    undone = _undo_violations(tree)
    if declaration.migration_class is MigrationClass.ROW_BOUNDED:
        return (*undone, *row_bounded_violations(tree, limits, read))
    if declaration.widen is not None:
        return (*undone, *check_widen_violations(tree, declaration.widen, limits))
    return (*undone, *_online_safe_violations(tree))
