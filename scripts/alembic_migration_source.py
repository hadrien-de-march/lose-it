"""What a migration's SOURCE says when it is applied: its nodes, the strings it builds, the calls it makes.

The reading half of the migration classes (``alembic_migration_class.py`` carries the story). Pure ``ast``: nothing
here imports or runs a migration.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator, Sequence
from typing import Final

REASON_NAME: Final = "migration_class_reason"
#: What a part of a built string reads as when it is neither a string nor a plain variable.
UNREAD: Final = "{}"
#: What holds code that runs later than the statement it stands in, or never.
_DEFERRED: Final = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.GeneratorExp)


def _is_reason(node: ast.stmt) -> bool:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return any(isinstance(target, ast.Name) and target.id == REASON_NAME for target in targets)


def applied_nodes(tree: ast.Module) -> list[ast.AST]:
    """Every node outside ``downgrade()`` and the reason, docstrings excluded: what applying the revision reads."""
    nodes = [node for top in tree.body
             if not (isinstance(top, ast.FunctionDef) and top.name == "downgrade") and not _is_reason(top)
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
    """Each (target, value) this node binds: assignments, ``with ... as``, loops, ``:=`` and parameter defaults."""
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
    return [(node.target, node.iter)] if isinstance(node, (ast.For, ast.comprehension)) else []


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
