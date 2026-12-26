"""The ``check_widen`` class: a migration that replaces one CHECK on the one table the file declares.

It uses the reader and the rules of ``alembic_migration_bounded.py``: the lock timeout first, SQL spelled out in the
file, and a CLOSED list of statements: DROP CONSTRAINT, ADD CONSTRAINT ... CHECK (...) NOT VALID, VALIDATE CONSTRAINT.
Exactly one constraint, dropped, added back under its name and validated, each by its own statement of ``upgrade()``,
with no ``return`` from the first to the last. alembic applies a revision in one transaction, so the ACCESS EXCLUSIVE
lock of the DROP is still held while VALIDATE scans: the declared row bound is what bounds that hold, and
``alembic.hot_tables`` lists the tables it may never name.

NOT SEEN: the live size of the table, and whether the new CHECK is wider than the old.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Final

from alembic_migration_bounded import EXECUTES, SQL_NAME, Limits, Source, depth
from alembic_migration_source import called, returns, table_name

_I: Final = re.IGNORECASE
#: The largest table a ``check_widen`` migration may declare: VALIDATE reads every row once under the lock.
MAX_TABLE_ROWS: Final = 50_000
_ALTER: Final = rf"ALTER TABLE (?:ONLY )?{SQL_NAME} "
_DROP_CHECK: Final = re.compile(rf"{_ALTER}DROP CONSTRAINT (?:IF EXISTS )?{SQL_NAME}(?: RESTRICT)?", _I)
_ADD_CHECK: Final = re.compile(rf"{_ALTER}ADD CONSTRAINT {SQL_NAME} CHECK ?\((.*)\) NOT VALID", _I)
_VALIDATE: Final = re.compile(rf"{_ALTER}VALIDATE CONSTRAINT {SQL_NAME}", _I)


@dataclass(frozen=True)
class WidenTarget:
    """What a ``check_widen`` file declares beside its class, as the literal ``migration_check_widen``."""

    table: str
    max_rows: int
    rows_basis: str
    no_hot_path: str


class _Widening:
    """The constraints a ``check_widen`` migration drops, adds and validates, for the checks over the whole file."""

    def __init__(self, target: WidenTarget) -> None:
        self.target = target
        self.early: list[str] = []
        self.names: dict[str, set[str]] = {"dropped": set(), "added": set(), "validated": set()}

    def statement(self, statement: str) -> str | None:
        """Why one statement is refused, or None once its constraint is recorded."""
        for kind, pattern in (("dropped", _DROP_CHECK), ("added", _ADD_CHECK), ("validated", _VALIDATE)):
            match = pattern.fullmatch(statement)
            if match is None or (kind == "added" and depth(match.group(3)) != 0):
                continue  # an unbalanced CHECK body holds a second action of the same ALTER TABLE
            if table_name(match.group(1)) != table_name(self.target.table):
                return f"alters {match.group(1)}, not the declared table {self.target.table}"
            name = table_name(match.group(2))
            if name in self.names[kind]:
                return f"is a second time {name} is {kind}"
            self.names[kind].add(name)
            first = {"added": "dropped", "validated": "added"}.get(kind)
            if first is not None and name not in self.names[first]:
                self.early.append(f"has {name} {kind} before it is {first}")
            return None
        return ("is not DROP CONSTRAINT, ADD CONSTRAINT ... CHECK (...) NOT VALID or VALIDATE CONSTRAINT, one action "
                "each (a plain ADD CONSTRAINT validates every row under ACCESS EXCLUSIVE)")

    def whole(self, limits: Limits) -> Iterator[str]:
        """What the statements together, and the declared target, leave outside the class."""
        yield from self.early
        dropped, added, validated = self.names["dropped"], self.names["added"], self.names["validated"]
        if len(added) != 1:
            yield f"adds {len(added)} CHECK (...) NOT VALID; the class replaces exactly one"
        if added - dropped:
            yield f"adds {sorted(added - dropped)} without dropping the CHECK it replaces"
        if added - validated:
            yield f"leaves {sorted(added - validated)} NOT VALID"
        if (dropped | validated) - added:
            yield f"drops or validates {sorted((dropped | validated) - added)} without adding it back"
        if not 0 < self.target.max_rows <= MAX_TABLE_ROWS:
            yield f"declares max_rows {self.target.max_rows}; the class admits 1 to {MAX_TABLE_ROWS}"
        if table_name(self.target.table) in limits.hot_tables:
            yield f"names {self.target.table}, listed in `alembic.hot_tables`"


def check_widen_violations(tree: ast.Module, target: WidenTarget, limits: Limits) -> tuple[str, ...]:
    """What contradicts a ``check_widen`` declaration of ``target``, one line per cause (empty: nothing)."""
    source, widening = Source(tree), _Widening(target)
    statements = list(source.statement_violations(widening.statement, ordered=True))
    plain = {id(step.value) for step in source.upgrade.body if isinstance(step, ast.Expr)}
    statements += [f"line {call.lineno}: sends SQL outside a plain statement of upgrade(), so its order is not read"
                   for call in source.calls if called(call) in EXECUTES and id(call) not in plain]
    swap = source.judged
    statements += [f"line {at[0]}: can return after the first statement of the swap and before its last"
                   for at in returns(source.upgrade.body) if swap and swap[0] < at < swap[-1]]
    return tuple(sorted({*statements, *widening.whole(limits), *source.call_violations()}))
