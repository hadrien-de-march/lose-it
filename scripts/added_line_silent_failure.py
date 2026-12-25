"""Rule ``silent_failure``: a failure that an added line lets pass without a word (review class C6).

It flags, on lines a change adds:

* Python: a ``subprocess.run`` that passes no ``check=True`` and whose result's ``returncode`` is never read (the
  result discarded, or only ``.stdout`` read, or the name it is bound to assigned again first);
* Python: an ``except`` body with neither a raise (or exit) nor a logged or returned error (no log call, no use of the
  caught exception, no non-zero exit code returned). One that catches only :data:`GONE` errors passes: a file or a
  process that is gone is an answer, not a failure. It is still flagged when its ``try`` calls ``subprocess`` itself,
  where the same error can mean that the program is missing;
* shell: ``|| true`` (or ``|| :``) or ``2>/dev/null`` (or ``&>/dev/null``) in the code of the line, not in its quoted
  text or its comment.

A Python construct is reported at the first line of it the change adds. Any flagged form passes with
``# why: <reason>`` on one of its lines or on the line above it (in shell: in a comment). The compliant forms:
``subprocess.run(..., check=True)``, or a read ``.returncode`` that raises naming the command and its stderr.
"""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from added_line_config import SILENT_FAILURE  # noqa: E402 — sys.path bootstrap must precede the import
from added_line_diff import SHELL_SUFFIXES, Finding  # noqa: E402 — same bootstrap
from silent_failure_parse import binding_is_checked, own_nodes, shell_lines  # noqa: E402 — same bootstrap

WHY_RE = re.compile(r"#\s*why:\s*\S")
SHELL_RE = re.compile(r"\|\|\s*(true|:)(\s|;|$|\)|`)|[2&]>\s*/dev/null")
LOG_ATTRS = frozenset({"error", "exception", "warning", "warn", "critical", "fatal"})
EXIT_CALLS = frozenset({"exit", "quit", "_exit"})
CONTROL_FLOW = frozenset({"StopIteration", "StopAsyncIteration", "GeneratorExit"})
GONE = frozenset({"FileNotFoundError", "NotADirectoryError", "ProcessLookupError"})
EXCUSE = "or, when the failure is meant to be ignored, add `# why: <reason>` on the line"
REMEDY_RUN = f"pass check=True, or read .returncode and raise naming the command and its stderr; {EXCUSE}"
REMEDY_EXCEPT = f"re-raise, or log the error naming the object, or narrow the except; {EXCUSE}"
REMEDY_SHELL = f"let the failure stop the run, or handle it explicitly; {EXCUSE}"


def _excused(lines: list[str], first: int, last: int) -> bool:
    """``# why: <reason>`` on a line of the 1-based span, or on the line above it."""
    return any(WHY_RE.search(line) for line in lines[max(first - 2, 0):last])


def _shell_findings(path: str, text: str, added: set[int]) -> Iterator[Finding]:
    parts = shell_lines(text)
    comments = [comment for _code, comment in parts]
    for n in sorted(added):
        code = parts[n - 1][0] if n <= len(parts) else ""
        if SHELL_RE.search(code) and not _excused(comments, n, n):
            yield Finding(SILENT_FAILURE, path, n, n, "`|| true` or `2>/dev/null` hides this command's failure",
                          REMEDY_SHELL)


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _subprocess_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Names bound to the subprocess module, and names bound to ``subprocess.run`` itself."""
    modules, runs = {"subprocess"}, set[str]()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.asname or a.name for a in node.names if a.name == "subprocess"}
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            runs |= {a.asname or a.name for a in node.names if a.name == "run"}
    return modules, runs


def _is_run(call: ast.Call, modules: set[str], runs: set[str]) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr == "run" and isinstance(func.value, ast.Name) and func.value.id in modules
    return isinstance(func, ast.Name) and func.id in runs


def _checked(call: ast.Call) -> bool:
    """``check=`` given as anything but a literal False (or ``**kwargs`` that may carry it)."""
    for keyword in call.keywords:
        if keyword.arg is None:
            return True
        if keyword.arg == "check":
            return not (isinstance(keyword.value, ast.Constant) and keyword.value.value is False)
    return False


def _scope_of(node: ast.AST, parents: Mapping[ast.AST, ast.AST]) -> ast.AST:
    while node in parents and not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Module):
        node = parents[node]
    return node


def _bound_name(parent: ast.AST) -> str | None:
    """The plain name *parent* binds the result of the run to, or None."""
    target: ast.expr | None = None
    if isinstance(parent, ast.Assign) and len(parent.targets) == 1:
        target = parent.targets[0]
    elif isinstance(parent, ast.AnnAssign | ast.NamedExpr):
        target = parent.target
    return target.id if isinstance(target, ast.Name) else None


def _run_unchecked(call: ast.Call, parents: Mapping[ast.AST, ast.AST]) -> str | None:
    """Why this run's failure is lost, or None when its exit code is read, checked or handed on."""
    parent = parents.get(call)
    if parent is None or isinstance(parent, ast.Expr):
        return "subprocess.run(...) result is discarded and check=True is not passed"
    if isinstance(parent, ast.Attribute):
        if parent.attr in ("returncode", "check_returncode"):
            return None
        return (f"subprocess.run(...).{parent.attr} is read but its returncode is never read and check=True is not "
                "passed")
    name = _bound_name(parent)
    if name is not None and not binding_is_checked(name, parent, _scope_of(parent, parents), parents):
        return (f"the returncode of `{name} = subprocess.run(...)` is never read before `{name}` is assigned again, "
                "and check=True is not passed")
    return None


def _run_findings(path: str, tree: ast.AST) -> Iterator[Finding]:
    parents = _parents(tree)
    modules, runs = _subprocess_names(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_run(node, modules, runs) and not _checked(node):
            why = _run_unchecked(node, parents)
            if why is not None:
                yield Finding(SILENT_FAILURE, path, node.lineno, node.end_lineno or node.lineno, why, REMEDY_RUN)


def _call_name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def _reports(node: ast.AST, caught: str | None) -> bool:
    """*node* raises, exits, logs, writes to stderr, uses the caught error or returns a non-zero code."""
    if isinstance(node, ast.Raise):
        return True
    if isinstance(node, ast.Name) and caught is not None and node.id == caught:
        return True
    if isinstance(node, ast.Return) and isinstance(node.value, ast.Constant):
        value = node.value.value
        return isinstance(value, int) and not isinstance(value, bool) and value != 0
    if isinstance(node, ast.Attribute) and node.attr == "stderr":
        return True
    return isinstance(node, ast.Call) and _call_name(node) in LOG_ATTRS | EXIT_CALLS


def _catches_only(handler: ast.ExceptHandler, names: frozenset[str]) -> bool:
    if handler.type is None:
        return False
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return all(isinstance(kind, ast.Name) and kind.id in names for kind in kinds)


def _starts_a_program(body: list[ast.stmt], modules: set[str], runs: set[str]) -> bool:
    """A statement of *body* calls the subprocess module (``run``, ``Popen``, ``check_output`` ...)."""
    calls = [node.func for node in own_nodes(body) if isinstance(node, ast.Call)]
    return any(isinstance(func, ast.Name) and func.id in runs
               or isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in modules
               for func in calls)


def _judged_handlers(tree: ast.AST) -> Iterator[ast.ExceptHandler]:
    """Every handler but those of control flow, and those of a file or a process that is gone."""
    modules, runs = _subprocess_names(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Try | ast.TryStar):
            passing = CONTROL_FLOW if _starts_a_program(node.body, modules, runs) else CONTROL_FLOW | GONE
            yield from (handler for handler in node.handlers if not _catches_only(handler, passing))


def _except_findings(path: str, tree: ast.AST) -> Iterator[Finding]:
    for node in _judged_handlers(tree):
        if not any(_reports(child, node.name) for child in own_nodes(node.body)):
            head = f"except {ast.unparse(node.type)}" if node.type is not None else "except"
            yield Finding(SILENT_FAILURE, path, node.lineno, node.end_lineno or node.lineno,
                          f"`{head}` body neither raises nor logs or returns the error", REMEDY_EXCEPT)


def findings(path: str, text: str, added: set[int], tree: ast.Module | None) -> Iterator[Finding]:
    """The silent failures that touch an added line of one file; *tree* is its parse when it is Python."""
    if tree is None:
        if path.endswith(SHELL_SUFFIXES):
            yield from _shell_findings(path, text, added)
        return
    lines = text.split("\n")
    for finding in (*_run_findings(path, tree), *_except_findings(path, tree)):
        if added.intersection(range(finding.line, finding.end_line + 1)):
            if not _excused(lines, finding.line, finding.end_line):
                yield finding
