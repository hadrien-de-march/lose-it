"""What a migration's SOURCE says when it is applied: its nodes, the strings it builds, the calls it makes.

The reading half of the migration classes (``alembic_migration_class.py`` carries the story). Pure ``ast``: nothing
here imports or runs a migration.
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Iterator, Mapping, Sequence
from typing import Final

REASON_NAME: Final = "migration_class_reason"
GATE_NAME: Final = "migration_data_gate"
APPLIED_NAME: Final = "migration_data_gate_applied"
#: The literals that hold a sentence for the reader, never SQL.
_SENTENCES: Final = frozenset({REASON_NAME, GATE_NAME, APPLIED_NAME})
#: What a part of a built string reads as when it is neither a string nor a plain variable.
UNREAD: Final = "{}"
#: What holds code that runs later than the statement it stands in, or never.
_DEFERRED: Final = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.GeneratorExp)


def _is_sentence(node: ast.stmt) -> bool:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return bool(targets) and all(isinstance(target, ast.Name) and target.id in _SENTENCES for target in targets)


def applied_nodes(tree: ast.Module, *, revision: bool = True) -> list[ast.AST]:
    """What applying it reads: all nodes but docstrings, the declared sentences and a ``revision``'s ``downgrade()``."""
    nodes = [node for top in tree.body
             if not (revision and isinstance(top, ast.FunctionDef) and top.name == "downgrade")
             and not _is_sentence(top)
             for node in ast.walk(top)]
    scopes = [tree, *(n for n in nodes if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))]
    docstrings = {id(scope.body[0].value) for scope in scopes
                  if scope.body and isinstance(scope.body[0], ast.Expr)}
    return [node for node in nodes if id(node) not in docstrings or not isinstance(node, ast.Constant)]


def text_of(node: ast.AST) -> str | None:
    """The string ``node`` builds: a literal, an f-string or a ``+`` holding one; None for any other node."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        return "".join(part_of(part) for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        if text_of(node.left) is None and text_of(node.right) is None:
            return None
        return part_of(node.left) + part_of(node.right)
    return None


def part_of(node: ast.AST) -> str:
    """One piece of a built string: its text, ``{name}`` for a variable (two uses of it compare equal), else ``{}``."""
    value = node.value if isinstance(node, ast.FormattedValue) else node
    text = text_of(value)
    if text is not None:
        return text
    return f"{{{value.id}}}" if isinstance(value, ast.Name) else UNREAD


def called(node: ast.Call) -> str:
    """``create_index`` for ``op.create_index(...)``, and for an imported ``create_index(...)``."""
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return node.func.id if isinstance(node.func, ast.Name) else ""


def bindings(node: ast.AST) -> list[tuple[ast.AST, ast.expr]]:
    """Each (target, value) this node binds: assignments, ``with ... as``, loops, ``match``, ``:=``, defaults."""
    if isinstance(node, ast.Assign):
        return [(target, node.value) for target in node.targets]
    if isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
        return [(node.target, node.value)]
    if isinstance(node, ast.withitem) and node.optional_vars is not None:
        return [(node.optional_vars, node.context_expr)]
    if isinstance(node, ast.arguments):
        positional = [*node.posonlyargs, *node.args]
        defaults = [*zip(positional[len(positional) - len(node.defaults):], node.defaults),
                    *zip(node.kwonlyargs, node.kw_defaults)]
        return [(ast.Name(arg.arg), value) for arg, value in defaults if value is not None]
    if isinstance(node, ast.Match):
        return [(ast.Name(name), node.subject) for case in node.cases for part in ast.walk(case.pattern)
                for name in bound_names(part)]
    return [(node.target, node.iter)] if isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)) else []


def bound_names(node: ast.AST) -> list[str]:
    """Every name this one node binds, parameters aside: an assignment or ``del``, a ``def``, a class, an import,
    ``except ... as`` and the captures of a ``match``."""
    if isinstance(node, ast.Name):
        return [] if isinstance(node.ctx, ast.Load) else [node.id]
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return [alias.asname or alias.name.split(".")[0] for alias in node.names]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return [node.name] if node.name else []
    return [node.rest] if isinstance(node, ast.MatchMapping) and node.rest else []


def comes_from(node: ast.AST, package: str, nodes: Sequence[ast.AST]) -> bool:
    """Whether ``sa.text`` or ``text`` is ``package``'s: all that binds its first name in ``nodes`` imports from it."""
    while isinstance(node, ast.Attribute):
        node = node.value
    if not isinstance(node, ast.Name):
        return False
    name, origins = node.id, []
    for item in nodes:
        if isinstance(item, (ast.Import, ast.ImportFrom)):
            relative = isinstance(item, ast.ImportFrom) and item.level > 0
            origins += ["" if relative else (getattr(item, "module", None) or alias.name).split(".")[0]
                        for alias in item.names if (alias.asname or alias.name.split(".")[0]) == name]
        elif name in bound_names(item) or (isinstance(item, ast.arg) and item.arg == name):
            origins.append("")
    return bool(origins) and set(origins) == {package}


def _from_alembic(node: ast.AST, nodes: Sequence[ast.AST]) -> bool:
    return isinstance(node, ast.Name) and comes_from(node, "alembic", nodes)


def _is_connection(node: ast.AST | None, held: Collection[str], nodes: Sequence[ast.AST]) -> bool:
    """``op.get_bind()`` of alembic's ``op``, or a name that ``upgrade()`` has just given it."""
    if isinstance(node, ast.Name):
        return node.id in held
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get_bind"
            and _from_alembic(node.func.value, nodes) and not node.args and not node.keywords)


def _is_dialect_guard(step: ast.stmt, held: Collection[str], nodes: Sequence[ast.AST]) -> bool:
    """``if bind.dialect.name != "postgresql": return``, and nothing more."""
    if not isinstance(step, ast.If) or step.orelse or not isinstance(step.test, ast.Compare):
        return False
    read, test = step.test.left, step.test
    return (all(isinstance(inner, ast.Pass) or (isinstance(inner, ast.Return) and inner.value is None)
                for inner in step.body)
            and len(test.ops) == 1 and isinstance(test.ops[0], (ast.Eq, ast.NotEq))
            and isinstance(test.comparators[0], ast.Constant)
            and isinstance(read, ast.Attribute) and read.attr == "name"
            and isinstance(read.value, ast.Attribute) and read.value.attr == "dialect"
            and _is_connection(read.value.value, held, nodes))


def exact_text(node: ast.AST, texts: Mapping[str, str]) -> str | None:
    """The very string ``node`` is, made of literals and the names of ``texts``; None when a part is anything else."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        return texts.get(node.id)
    if isinstance(node, ast.FormattedValue):
        return exact_text(node.value, texts) if node.conversion == -1 and node.format_spec is None else None
    added = isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)
    if not added and not isinstance(node, ast.JoinedStr):
        return None
    parts = [exact_text(part, texts) for part in ast.iter_child_nodes(node) if not isinstance(part, ast.operator)]
    return None if None in parts else "".join(part for part in parts if part is not None)


def _sent(
    call: ast.AST | None, held: Collection[str], texts: Mapping[str, str], nodes: Sequence[ast.AST]
) -> str | None:
    """What ``execute(<text>)`` or ``execute(sa.text(<text>))`` on alembic's ``op`` or the connection sends, when the
    text is exact and nothing stands beside it."""
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute) or call.func.attr != "execute":
        return None
    on = call.func.value
    if not (_from_alembic(on, nodes) or _is_connection(on, held, nodes)):
        return None
    inner = call.args[0] if call.args else None
    if isinstance(inner, ast.Call) and called(inner) == "text" and comes_from(inner.func, "sqlalchemy", nodes):
        if len(call.args) != 1 or call.keywords:
            return None
        call = inner
    return exact_text(call.args[0], texts) if len(call.args) == 1 and not call.keywords else None


def _is_plain_function(step: ast.stmt) -> bool:
    """A definition that runs nothing: no decorator, default or annotation."""
    return (isinstance(step, ast.FunctionDef) and not step.decorator_list and step.returns is None
            and all(isinstance(node, (ast.arguments, ast.arg)) for node in ast.walk(step.args)))


def opening(upgrade: ast.FunctionDef, nodes: Sequence[ast.AST]) -> Iterator[str]:
    """The SQL that ``upgrade()`` sends before the first step that may run anything else.

    A closed list of steps. Python runs code that no call in the source shows (a decorator, an unpacking, a property,
    an operator, the formatting of an object), and a list of those forms always lacks one. Only a name that one of
    these steps set is known: code of the module can give a name of the module another value."""
    held: set[str] = set()
    texts: dict[str, str] = {}
    for step in upgrade.body:
        value = step.value if isinstance(step, (ast.Expr, ast.Assign, ast.AnnAssign)) else None
        sql = _sent(value, held, texts, nodes) if isinstance(step, ast.Expr) else None
        if sql is not None:
            yield sql
            continue
        targets = step.targets if isinstance(step, ast.Assign) else [step.target] if isinstance(
            step, ast.AnnAssign) else []
        given = _is_connection(value, held, nodes)
        plain = isinstance(value, ast.Constant) or (given and bool(targets)) or isinstance(step, ast.Pass)
        if not (plain or _is_plain_function(step) or _is_dialect_guard(step, held, nodes)) or not all(
                isinstance(target, ast.Name) for target in targets):
            return
        names = {name for node in (*targets, step) for name in bound_names(node)}
        held = held | names if given else held - names
        text = exact_text(value, {}) if value is not None else None
        texts = {**{name: old for name, old in texts.items() if name not in names},
                 **({} if text is None else dict.fromkeys(names, text))}


def plain_steps(function: ast.FunctionDef) -> dict[int, int]:
    """``id`` of what each plain statement of the body calls or assigns -> its position: they run once, in order."""
    return {id(step.value): index for index, step in enumerate(function.body)
            if isinstance(step, (ast.Expr, ast.Assign, ast.AnnAssign)) and step.value is not None}


def _run_by(steps: Sequence[ast.stmt]) -> Iterator[ast.AST]:
    """Every node that runs, if at all, while these statements do."""
    left: list[ast.AST] = list(steps)
    while left:
        node = left.pop()
        if not isinstance(node, _DEFERRED):
            yield node
            left.extend(ast.iter_child_nodes(node))


def run_at(function: ast.FunctionDef) -> dict[int, int]:
    """``id`` of each node of the body -> the position of the statement that runs it; a deferred one has none."""
    return {id(node): index for index, step in enumerate(function.body) for node in _run_by([step])}


def returns(steps: Sequence[ast.stmt]) -> list[tuple[int, int]]:
    """Where these statements may return, as (line, column); the returns of a function they define are its own."""
    return sorted((node.lineno, node.col_offset) for node in _run_by(steps) if isinstance(node, ast.Return))


def table_name(name: str) -> str:
    """A table name without its quotes and schema, lower case: how two spellings of one table compare."""
    return name.replace('"', "").rsplit(".", 1)[-1].lower()
