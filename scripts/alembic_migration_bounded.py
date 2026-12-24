"""The ``row_bounded`` and ``check_widen`` classes: a migration whose every statement is on a short allowed list.

Ported from the reference consumer's ``alembic_migration_row_bounded.py`` and ``alembic_migration_check_widen.py``
(plan row b26; ``alembic_migration_class.py`` carries the story). Where ``online_safe`` names what it knows is unsafe,
these two are CLOSED lists: what this reader cannot place is refused.

BOTH need ``SET LOCAL lock_timeout`` of 1 ms to 5 s before anything else ``upgrade()`` runs, and admit
``SET LOCAL statement_timeout``, ``SET ROLE`` and ``RESET ROLE``. SQL is sent by ``execute`` alone, from a string this
file spells out (as is, in ``text(...)``, or under one name); the only ``op`` calls are ``execute``, ``get_bind`` and
``get_context``; the connection is handed to no function the file does not define.

``row_bounded``  writes only rows it selects by key. An UPDATE, a DELETE or a SELECT ... FOR UPDATE has a WHERE whose
                 AND-ed conditions pin one of the table's keys to a bind parameter or a literal (``= ANY(:ids)`` too);
                 an INSERT gives literal VALUES. A plain SELECT and a transaction-scoped advisory lock are admitted.
                 The keys are the consumer's: ``alembic.row_keys`` in ``.hstack.yaml``, its primary and unique keys.
``check_widen``  replaces one CHECK on the one table the file declares: DROP CONSTRAINT, ADD CONSTRAINT ... CHECK (...)
                 NOT VALID, VALIDATE CONSTRAINT. Exactly one constraint, dropped, added back under its name and
                 validated, each by its own statement of ``upgrade()``, with no ``return`` from the first to the last.
                 alembic applies a revision in one transaction, so the ACCESS EXCLUSIVE lock of the
                 DROP is still held while VALIDATE scans: the declared row bound is what bounds that hold, and
                 ``alembic.hot_tables`` lists the tables it may never name.

NOT SEEN: the live size of the table, whether the new CHECK is wider than the old, a trigger or a function the
statement fires, and a helper that opens a connection of its own. The reason and its reviewer stay the control.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Final

from alembic_migration_source import applied_nodes, bindings, called, plain_steps, returns, run_at, table_name, text_of

MAX_LOCK_TIMEOUT_MS: Final = 5000
#: The largest table a ``check_widen`` migration may declare: VALIDATE reads every row once under the lock.
MAX_TABLE_ROWS: Final = 50_000
ALLOWED_OPERATIONS: Final = frozenset({"execute", "get_bind", "get_context"})
_EXECUTES: Final = frozenset({"execute", "exec_driver_sql", "scalar", "scalars"})

#: What may be called ON the connection: any other method may send SQL unread or leave the transaction that the
#: ``SET LOCAL`` belongs to (``executemany``, ``commit``, ``execution_options``, ``autocommit_block``).
_ON_CONNECTION: Final = _EXECUTES | {"begin_nested"}
#: The expressions that hold what their parts hold.
_HOLDERS: Final = (ast.Tuple, ast.List, ast.Set, ast.Dict, ast.IfExp, ast.Lambda, ast.BoolOp)

_I: Final = re.IGNORECASE
#: Read together, left to right: a quote inside a comment opens no literal, and ``--`` inside a literal no comment.
_TOKEN: Final = re.compile(r"""(?P<literal>'(?:[^']|'')*')|(?P<name>"[^"]*")|--[^\n]*|/\*.*?\*/""", re.DOTALL)
_NUMERIC_LITERAL: Final = re.compile(r"'\d+\s*(?:ms|s|min)?'", _I)
#: Quoting this reader does not split: a dollar-quoted body and a backslash-escaped quote.
_UNSPLIT: Final = re.compile(r"\$\w*\$|\\'")
_LOCK_TIMEOUT: Final = re.compile(r"SET LOCAL lock_timeout ?(?:=|TO) ?'?(\d+) ?(ms|s|min)?'?", _I)
_UNIT_MS: Final = {"": 1, "ms": 1, "s": 1000, "min": 60_000}
_SETTING: Final = re.compile(
    r"SET ROLE \w+|RESET ROLE|SET LOCAL statement_timeout ?(?:=|TO) ?'?\d+ ?(?:ms|s|min)?'?", _I)
_VALUE: Final = r"(?::\w+|CAST ?\( ?:\w+ AS [\w\[\] ]+\)|'[^']*'|-?\d+)"
_NAME: Final = r"([\w.\"]+)"
_ADVISORY: Final = re.compile(r"SELECT pg_(?:try_)?advisory_xact_lock ?\([^()]*(?:\([^()]*\)[^()]*)*\)", _I)
_ROW_LOCK: Final = re.compile(r"\bFOR (?:UPDATE|NO KEY UPDATE|SHARE|KEY SHARE)\b", _I)
_LOCKING_SELECT: Final = re.compile(rf"SELECT .*? FROM {_NAME} WHERE (.*?)(?: ORDER BY .*?)? FOR .*", _I)
_SIDE_EFFECT: Final = re.compile(
    r"\bINTO\b|\bpg_(?:try_)?advisory|\b(?:setval|nextval|pg_terminate_backend|pg_cancel_backend)\b", _I)
#: Wherever it stands (a RETURNING, an argument), it can undo the lock timeout.
_SET_CONFIG: Final = re.compile(r"\bset_config\b\"? ?\(", _I)
_SUBQUERY: Final = re.compile(r"\b(?:FROM|SELECT)\b", _I)
_UPDATE: Final = re.compile(rf"UPDATE (?:ONLY )?{_NAME} SET (.*?) WHERE (.*?)(?: RETURNING .*)?", _I)
_DELETE: Final = re.compile(rf"DELETE FROM (?:ONLY )?{_NAME} WHERE (.*?)(?: RETURNING .*)?", _I)
_INSERT: Final = re.compile(rf"INSERT INTO {_NAME} ?(?:\([^)]*\))? ?VALUES\b.*", _I)
_ALTER: Final = rf"ALTER TABLE (?:ONLY )?{_NAME} "
_DROP_CHECK: Final = re.compile(rf"{_ALTER}DROP CONSTRAINT (?:IF EXISTS )?{_NAME}(?: RESTRICT)?", _I)
_ADD_CHECK: Final = re.compile(rf"{_ALTER}ADD CONSTRAINT {_NAME} CHECK ?\((.*)\) NOT VALID", _I)
_VALIDATE: Final = re.compile(rf"{_ALTER}VALIDATE CONSTRAINT {_NAME}", _I)

#: Why one statement is refused, or None.
Judge = Callable[[str], "str | None"]


@dataclass(frozen=True)
class Limits:
    """What only the consumer knows, from the ``alembic:`` block: each table's keys, and the tables never widened."""

    row_keys: Mapping[str, frozenset[str]] = field(default_factory=dict)
    hot_tables: frozenset[str] = frozenset()


@dataclass(frozen=True)
class WidenTarget:
    """What a ``check_widen`` file declares beside its class, as the literal ``migration_check_widen``."""

    table: str
    max_rows: int
    rows_basis: str
    no_hot_path: str


def _statements(text: str) -> list[str]:
    """The statements of one SQL string, on one line each, comments removed and literals masked (numbers kept)."""
    def read(item: re.Match[str]) -> str:
        if item["name"] or (item["literal"] and _NUMERIC_LITERAL.fullmatch(item["literal"])):
            return item[0]
        return "'s'" if item["literal"] else " "

    return [" ".join(part.split()) for part in _TOKEN.sub(read, text).split(";") if part.strip()]


def _bounds_locks(statement: str) -> bool:
    """Whether the statement is a ``SET LOCAL lock_timeout`` inside the bound."""
    wait = _LOCK_TIMEOUT.fullmatch(statement)
    return wait is not None and 0 < int(wait[1]) * _UNIT_MS[(wait[2] or "").lower()] <= MAX_LOCK_TIMEOUT_MS


def _depth(text: str) -> int | None:
    """How many parentheses ``text`` leaves open, or None when it closes one it did not open."""
    depth = 0
    for char in text:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth < 0:
            return None
    return depth


def _keyed(name: str, where: str, limits: Limits) -> str | None:
    """None when a top-level AND-ed condition of ``where`` pins a key of the table and nothing widens it; else why."""
    keys = limits.row_keys.get(table_name(name))
    if not keys:
        return f"table {name} has no key in `alembic.row_keys`, so no WHERE on it is proven keyed"
    if re.search(r"\bOR\b|\bSELECT\b", where, _I):
        return f"has a WHERE ({where}) with an OR or a sub-query, which can widen it past one key"
    pin = re.compile(rf"(?:\w+\.)?\"?(?:{'|'.join(map(re.escape, sorted(keys)))})\"? ?= ?"
                     rf"(?:{_VALUE}|ANY ?\( ?{_VALUE} ?\))", _I)
    parts = re.split(r"\bAND\b", where, flags=_I)
    if any(pin.fullmatch(part.strip()) and _depth(" ".join(parts[:index])) == 0 for index, part in enumerate(parts)):
        return None
    return f"has a WHERE ({where}) that pins none of the keys {sorted(keys)} to a bind parameter or a literal"


def _row_statement(statement: str, limits: Limits) -> str | None:
    """Why one statement is refused in a ``row_bounded`` migration, or None."""
    if "{" in statement:
        return "holds a value assembled at run time: pass it as a bind parameter"
    if (update := _UPDATE.fullmatch(statement)) is not None:
        if _SUBQUERY.search(update.group(2)):
            return "joins another table or reads a sub-query"
        return _keyed(update.group(1), update.group(3), limits)
    if (delete := _DELETE.fullmatch(statement)) is not None:
        return _keyed(delete.group(1), delete.group(2), limits)
    if _ADVISORY.fullmatch(statement) or (_INSERT.fullmatch(statement) and not _SUBQUERY.search(statement)):
        return None
    if re.match(r"SELECT\b", statement, _I) and not _SIDE_EFFECT.search(statement):
        if not _ROW_LOCK.search(statement):
            return None
        if (locking := _LOCKING_SELECT.fullmatch(statement)) is not None:
            return _keyed(locking.group(1), locking.group(2), limits)
    return "is not a keyed row write, literal VALUES, a plain or keyed SELECT, or an advisory transaction lock"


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
            if match is None or (kind == "added" and _depth(match.group(3)) != 0):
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


class _Source:
    """The applied half of one file: the SQL it sends, where its connection goes, and what it does besides."""

    def __init__(self, tree: ast.Module) -> None:
        self.nodes = nodes = applied_nodes(tree)
        self.calls = sorted((node for node in nodes if isinstance(node, ast.Call)),
                            key=lambda call: (call.lineno, call.col_offset))
        self.functions = {node.name: node for node in nodes if isinstance(node, ast.FunctionDef)}
        self.upgrade = [node for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == "upgrade"][-1]
        self.imports = [node for node in nodes if isinstance(node, ast.ImportFrom)]
        self.order, self.at = plain_steps(self.upgrade), run_at(self.upgrade)
        self.judged: list[tuple[int, int]] = []  # where each call that sends more than settings stands
        #: Every name -> what each of its bindings gives it; None for one that is not a plain ``name = value``.
        self.bound: dict[str, list[ast.expr | None]] = {}
        plain: set[int] = set()
        self.pairs: list[tuple[ast.AST, ast.expr]] = []
        for node in nodes:
            self.pairs.extend(bindings(node))
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(target, ast.Name):
                        plain.add(id(target))
                        self.bound.setdefault(target.id, []).append(node.value)
        for node in nodes:
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and id(node) not in plain:
                self.bound.setdefault(node.id, []).append(None)
            elif isinstance(node, ast.arg):
                self.bound.setdefault(node.arg, []).append(None)

    def _resolved(self, text: str) -> str:
        """``text`` with each ``{name}`` hole written in when the file gives the name one string."""
        def fill(hole: re.Match[str]) -> str:
            values = self.bound.get(hole.group(1), [])
            text = text_of(values[0]) if len(values) == 1 and values[0] is not None else None
            return hole.group(0) if text is None else text
        return re.sub(r"\{(\w+)\}", fill, text)

    def sql(self, node: ast.expr, at: int | None, seen: frozenset[object] = frozenset()) -> list[str] | None:
        """The strings ``node`` may send, or None when one of them is not spelled out in this file.

        A name bound only by plain statements of ``upgrade()`` holds, during its step ``at``, the last one before it."""
        text = text_of(node)
        if text is not None:
            return [self._resolved(text)]
        if isinstance(node, ast.Call) and called(node) == "text" and node.args:
            return self.sql(node.args[0], at, seen)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "bindparams":
            return self.sql(node.func.value, at, seen)
        if not isinstance(node, ast.Name) or (node.id, at) in seen:
            return None
        values = self.bound.get(node.id, [])
        if at is not None and len(values) > 1 and all(id(value) in self.order for value in values):
            values = [value for value in values if self.order[id(value)] < at][-1:]
        read = [None if value is None else self.sql(value, self.at.get(id(value)), seen | {(node.id, at)})
                for value in values]
        return [text for texts in read if texts for text in texts] if values and None not in read else None

    def statement_violations(self, judge: Judge, *, ordered: bool = False) -> Iterator[str]:
        """Every statement sent that is neither a setting nor admitted by ``judge``, and an unbounded lock wait.

        An ``ordered`` judge counts what each call sends, so a call that may send one of several texts is refused."""
        for call in self.calls:
            if called(call) not in _EXECUTES or (not call.args and called(call).startswith("scalar")):
                continue
            texts = self.sql(call.args[0], self.at.get(id(call))) if call.args else None
            if texts is None or any(_UNSPLIT.search(text) for text in texts):
                yield f"line {call.lineno}: {called(call)} sends SQL this reader cannot read statement by statement"
                continue
            if ordered and len(texts) != 1:
                yield f"line {call.lineno}: {called(call)} sends one of {len(texts)} texts; which one is not read"
                continue
            for statement in (item for text in texts for item in _statements(text)):
                if _bounds_locks(statement) or _SETTING.fullmatch(statement):
                    continue
                self.judged.append((call.lineno, call.col_offset))
                if why := "calls set_config, which can undo the timeout" if _SET_CONFIG.search(statement) else (
                        judge(statement)):
                    yield f"line {call.lineno}: SQL `{statement[:80]}` {why}"
        if not self._timeout_first():
            yield (f"sets no SET LOCAL lock_timeout of 1 to {MAX_LOCK_TIMEOUT_MS} ms in upgrade() itself, before "
                   "anything else it runs")

    def _timeout_first(self) -> bool:
        """Whether the first step of ``upgrade()`` that calls anything but ``get_bind`` sends the bounded timeout.

        Only a plain statement of its body counts: one under an ``if`` or in a helper may never run."""
        for step in self.upgrade.body:
            # Defining a function runs its decorators and defaults, not its body.
            run = [*step.decorator_list, step.args] if isinstance(step, ast.FunctionDef) else [step]
            if all(called(node) == "get_bind" for part in run for node in ast.walk(part) if isinstance(node, ast.Call)):
                continue
            sent = step.value if isinstance(step, ast.Expr) else None
            if not isinstance(sent, ast.Call) or called(sent) not in _EXECUTES or not sent.args or any(
                    isinstance(node, ast.Call) and node is not sent and called(node) not in {"get_bind", "text"}
                    for node in ast.walk(sent)):
                return False
            texts = self.sql(sent.args[0], self.at.get(id(sent)))
            for statement in _statements(texts[0]) if texts and len(texts) == 1 else ["unread"]:
                if _bounds_locks(statement):
                    return True
                if not _SETTING.fullmatch(statement):
                    return False
        return False

    def _holds(self, node: ast.AST, names: set[str]) -> bool:
        """Whether an expression IS the connection or carries it: one of ``names``, ``op.get_bind()``, an attribute or
        a method of one that does not send SQL, a call of a local function that returns it, a container of one."""
        if isinstance(node, ast.Name):
            return node.id in names
        if isinstance(node, ast.Call):
            name = called(node)
            return name not in _EXECUTES and (name in {"get_bind", "get_context"} or self._holds(node.func, names))
        if isinstance(node, (ast.Attribute, ast.Subscript, ast.Starred, ast.NamedExpr)):
            return self._holds(node.value, names)
        return isinstance(node, _HOLDERS) and any(self._holds(child, names) for child in ast.iter_child_nodes(node))

    def _given(self, call: ast.Call, names: set[str]) -> bool:
        return any(self._holds(value, names) for value in (*call.args, *(item.value for item in call.keywords)))

    def _received(self, call: ast.Call, names: set[str]) -> set[str]:
        """The parameters of a local function that this call gives the connection to (all of them when unpacked)."""
        signature = self.functions[called(call)].args
        every = [arg.arg for arg in ast.walk(signature) if isinstance(arg, ast.arg)]
        positional = [arg.arg for arg in (*signature.posonlyargs, *signature.args)]
        given = {item.arg for item in call.keywords if self._holds(item.value, names)}
        at = [index for index, value in enumerate(call.args) if self._holds(value, names)]
        if any(isinstance(value, ast.Starred) for value in call.args) or not given <= set(every) or (
                at and at[-1] >= len(positional)):
            return set(every) if at or given else set()
        return {name for name in given if name} | {positional[index] for index in at}

    def _connections(self) -> set[str]:
        """Every name the connection may be under: bound from it, given it, or a local function that returns it."""
        names, size = {"bind", "conn", "connection"}, 0
        while size != len(names):
            size = len(names)
            names |= {item.id for target, value in self.pairs if self._holds(value, names)
                      for item in ast.walk(target) if isinstance(item, ast.Name)}
            names |= {name for name, function in self.functions.items() for item in ast.walk(function)
                      if isinstance(item, ast.Return) and item.value is not None and self._holds(item.value, names)}
            for call in self.calls:
                if isinstance(call.func, ast.Name) and call.func.id in self.functions:
                    names |= self._received(call, names)
        return names

    def _operations_as_values(self, operations: set[str]) -> Iterator[str]:
        """``op`` under another name (``o = op``, ``import alembic``), where its calls would not be recognised."""
        direct = {id(call.func.value) for call in self.calls if isinstance(call.func, ast.Attribute)}
        for node in self.nodes:
            if isinstance(node, ast.Name) and node.id in operations and id(node) not in direct:
                yield f"line {node.lineno}: uses {node.id} as a value; call its operations as {node.id}.<name>"
            elif isinstance(node, ast.Import) and any(alias.name.split(".")[0] == "alembic" for alias in node.names):
                yield f"line {node.lineno}: imports the alembic package; write `from alembic import op`"

    def call_violations(self) -> Iterator[str]:
        """An operation besides sending SQL, and a connection given to code this file does not define."""
        names, operations = self._connections(), {"op"}
        for node in self.imports:
            if node.module == "alembic":
                operations |= {alias.asname or alias.name for alias in node.names if alias.name == "op"}
            elif node.module == "alembic.op":
                yield f"line {node.lineno}: imports operations from alembic.op; call them as op.<name>"
        yield from self._operations_as_values(operations)
        for call in self.calls:
            name, on = called(call), call.func.value if isinstance(call.func, ast.Attribute) else None
            if isinstance(on, ast.Name) and on.id in operations:
                if name not in ALLOWED_OPERATIONS:
                    yield f"line {call.lineno}: op.{name} is not `execute` of a readable statement"
            elif on is not None and name not in _ON_CONNECTION and self._holds(on, names):
                yield f"line {call.lineno}: calls {name}() on the connection, which is not read"
            elif on is None and name not in self.functions and self._holds(call.func, names):
                yield f"line {call.lineno}: calls {ast.unparse(call.func)}, which carries the connection unread"
            elif name not in _EXECUTES and self._given(call, names) and (on is not None or name not in self.functions):
                yield f"line {call.lineno}: hands the connection to {ast.unparse(call.func)}, which is not read"


def row_bounded_violations(tree: ast.Module, limits: Limits) -> tuple[str, ...]:
    """What contradicts a ``row_bounded`` declaration, one line per cause (empty: nothing)."""
    source = _Source(tree)
    statements = source.statement_violations(lambda statement: _row_statement(statement, limits))
    return tuple(sorted({*statements, *source.call_violations()}))


def check_widen_violations(tree: ast.Module, target: WidenTarget, limits: Limits) -> tuple[str, ...]:
    """What contradicts a ``check_widen`` declaration of ``target``, one line per cause (empty: nothing)."""
    source, widening = _Source(tree), _Widening(target)
    statements = list(source.statement_violations(widening.statement, ordered=True))
    plain = {id(step.value) for step in source.upgrade.body if isinstance(step, ast.Expr)}
    statements += [f"line {call.lineno}: sends SQL outside a plain statement of upgrade(), so its order is not read"
                   for call in source.calls if called(call) in _EXECUTES and id(call) not in plain]
    swap = source.judged
    statements += [f"line {at[0]}: can return after the first statement of the swap and before its last"
                   for at in returns(source.upgrade.body) if swap and swap[0] < at < swap[-1]]
    return tuple(sorted({*statements, *widening.whole(limits), *source.call_violations()}))
