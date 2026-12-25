"""Rule ``stale_input``: a job that runs on a clock reads a JSON snapshot without checking its age (review class C4).

A job that acts on a snapshot, cache or board file its writer left behind keeps acting on it after the writer dies,
unless it checks the file's age. The rule refuses a ``json.load(...)`` or a ``json.loads(<...>.read_text()/.read())``
that an added line touches when

* the file path or the enclosing function or class names a scheduler, tick or janitor role (:data:`ROLE_RE`), and
* the statements of the enclosing function (the module, at top level) show no age check (:data:`AGE_RE`): its name, its
  signature, its docstring, its comments and the functions defined inside it are not one, and
* the call reads no config, schema or standard input (a pipe has no age) and carries no ``# fresh-read: <reason>``.

The compliant form is ``read_fresh_json(path, max_age_seconds, what)`` of ``scripts/fresh_read.py``, which raises
naming the file, its age and the limit.
"""

from __future__ import annotations

import ast
import copy
import re
import sys
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from added_line_config import STALE_INPUT  # noqa: E402 — sys.path bootstrap must precede the import
from added_line_diff import Finding  # noqa: E402 — same bootstrap

ROLE_RE = re.compile(
    # `tick(?!et)`: a ticket reader is not a tick.
    r"sched|tick(?!et)|janitor|watchdog|daemon|sweep|reap|refresh|poll|cron|launchd|heal|watcher|dispatch|monitor",
    re.IGNORECASE,
)
AGE_RE = re.compile(
    # `(?<!re)fresh`: a call that refreshes something else is no age check.
    r"st_mtime|getmtime|max_age|\bage\b|_age\b|\bage_|stale|(?<!re)fresh|generated_at|as_of|expir|\bttl\b|older|"
    r"written_at|captured_at|updated_at|heartbeat_at",
    re.IGNORECASE,
)
EXEMPT_RE = re.compile(r"#\s*fresh-read:\s*\S")
AGELESS_RE = re.compile(r"config|schema|\bstdin\b", re.IGNORECASE)
FILE_READ_RE = re.compile(r"\.read(_text|_bytes)?\(")
REMEDY = ("read it with read_fresh_json(path, max_age_seconds, what) from scripts/fresh_read.py, or mark the line "
          "`# fresh-read: <why its age does not matter>`")
Scope = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _is_json_file_read(call: ast.Call) -> bool:
    func = call.func
    if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)):
        return False
    if func.value.id not in {"json", "orjson"} or func.attr not in {"load", "loads"}:
        return False
    return func.attr == "load" or bool(call.args) and FILE_READ_RE.search(ast.unparse(call.args[0])) is not None


def _scopes(tree: ast.Module) -> list[tuple[Scope, str]]:
    """Every function and class with its dotted name, an inner one after the one that holds it."""
    found: list[tuple[Scope, str]] = []

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                found.append((child, f"{prefix}{child.name}"))
                walk(child, f"{prefix}{child.name}.")
            else:
                walk(child, prefix)

    walk(tree, "")
    return found


def _enclosing(scopes: list[tuple[Scope, str]], line: int) -> tuple[Scope | None, str]:
    inside = [(node, name) for node, name in scopes if node.lineno <= line <= (node.end_lineno or node.lineno)]
    return inside[-1] if inside else (None, "")


class _WithoutDefinitions(ast.NodeTransformer):
    """Drops every nested function and class: what they check, the enclosing scope does not."""

    def visit(self, node: ast.AST) -> ast.AST | None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            return None
        return self.generic_visit(node)


def _executable_code(body: list[ast.stmt]) -> str:
    """What a scope runs, as text: no docstring, comment or nested definition, whose words are not an age check."""
    kept = [_WithoutDefinitions().visit(copy.deepcopy(statement)) for statement in body
            if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant))]
    return "\n".join(ast.unparse(statement) for statement in kept if statement is not None)


def findings(path: str, text: str, added: set[int], tree: ast.Module) -> Iterator[Finding]:
    """Every unchecked snapshot read that touches an added line of one Python file."""
    scopes, rows = _scopes(tree), text.split("\n")
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not _is_json_file_read(call):
            continue
        if not added.intersection(range(call.lineno, (call.end_lineno or call.lineno) + 1)):
            continue
        node, name = _enclosing(scopes, call.lineno)
        role = ROLE_RE.search(f"{path} {name}")
        row = "\n".join(rows[call.lineno - 1:call.end_lineno or call.lineno])
        if role is None or EXEMPT_RE.search(row) or AGELESS_RE.search(row):
            continue
        if AGE_RE.search(_executable_code((node or tree).body)) is None:
            yield Finding(STALE_INPUT, path, call.lineno, call.end_lineno or call.lineno,
                          f"a JSON snapshot read in a {role.group(0)!r} job with no age check in "
                          f"{name or 'the module body'}", REMEDY)
