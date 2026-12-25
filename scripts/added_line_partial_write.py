"""Rule ``partial_write``: an added line writes shared state non-atomically (review class C5).

``path.write_text(...)``, ``path.write_bytes(...)``, ``open(path, "w")`` and ``path.open("w")`` truncate the file and
then fill it, so a scheduler tick, a board or a second agent that reads it in between, or a crash, a SIGTERM or a full
disk in between, leaves a truncated file behind.

What it flags: such a write whose target path names a state, cache or spool folder, or a shared root of
``quality.added_line_rules.shared_roots`` (``~/.hstack`` by default). The target is read from the call itself and, when
it is a plain name, from that name's assignments in the enclosing function and the module (up to three hops). A target
that names nothing shared (a report path handed in by the caller) is not flagged: the rule never judges a private
one-process file it cannot see.

What it does not flag: a write to a temporary file (``tmp``/``temp`` in its target); a write inside a function that
renames (``os.replace``/``os.rename``), which is the compliant pattern; and a call carrying
``# single-writer: <reason>``, for a file one process alone writes and reads.

The compliant form is ``scripts/atomic_write.py``.
"""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from added_line_config import PARTIAL_WRITE  # noqa: E402 — sys.path bootstrap must precede the import
from added_line_diff import Finding  # noqa: E402 — same bootstrap

SHARED_TOKENS = frozenset({"state", "states", "statedir", "statefile", "cache", "caches", "cached", "spool", "spools"})
TEMPORARY_TOKENS = frozenset({"tmp", "temp", "temporary", "tempfile", "partial"})
RENAME_CALLS = frozenset({"os.replace", "os.rename", "shutil.move"})
#: What a resolved target adds to its tokens when it goes through a shared root: no word split can produce it.
ROOT_TOKEN = "<shared root>"
SINGLE_WRITER = re.compile(r"#\s*single-writer:\s*\S")
REMEDY = ("write it through scripts/atomic_write.py (atomic_write_text / atomic_write_json / atomic_write_bytes: "
          "temporary file in the same folder, fsync, rename), or, for a file one process alone writes and reads, end "
          "the line with `# single-writer: <reason>`")


def tokens(text: str, shared_roots: tuple[str, ...]) -> set[str]:
    """The lower-case words of a path expression, ``stateDir`` and ``state_dir`` split alike."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    found = {part for part in re.split(r"[^a-z0-9]+", spaced.lower()) if part}
    if any(re.search(rf"(?:^|[/'\"]){re.escape(root)}(?:$|[/'\"])", text) for root in shared_roots):
        found.add(ROOT_TOKEN)
    return found


def _truncates(call: ast.Call, position: int) -> bool:
    """The call's mode, by keyword or at *position*, is a literal that starts with ``w``."""
    modes = [keyword.value for keyword in call.keywords if keyword.arg == "mode"]
    mode = modes[0] if modes else call.args[position] if len(call.args) > position else None
    return isinstance(mode, ast.Constant) and isinstance(mode.value, str) and mode.value.startswith("w")


def write_target(call: ast.Call) -> ast.expr | None:
    """The path expression a truncating write call writes, else None."""
    func = call.func
    if isinstance(func, ast.Name):
        return call.args[0] if func.id == "open" and call.args and _truncates(call, 1) else None
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr in ("write_text", "write_bytes"):
        return func.value
    if func.attr != "open":
        return None
    if isinstance(func.value, ast.Name) and func.value.id in ("io", "codecs"):
        return call.args[0] if call.args and _truncates(call, 1) else None
    return func.value if _truncates(call, 0) else None


def _own_nodes(node: ast.AST) -> list[ast.AST]:
    """Every node of ``node`` that is not inside a nested function or class."""
    found: list[ast.AST] = []
    stack = list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            continue
        found.append(child)
        stack.extend(ast.iter_child_nodes(child))
    return found


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    return f"{_dotted(node.value)}.{node.attr}" if isinstance(node, ast.Attribute) else ""


def _renames(call: ast.Call) -> bool:
    """``os.replace(a, b)`` and its like, or ``path.replace(other)``; ``"text".replace("a", "b")`` is neither."""
    if _dotted(call.func) in RENAME_CALLS:
        return True
    return (isinstance(call.func, ast.Attribute) and call.func.attr in ("replace", "rename")
            and len(call.args) == 1 and not isinstance(call.args[0], ast.Constant))


class _Scope:
    """Assignments of one function (or the module) by target name, its parameters, and whether it renames a file."""

    def __init__(self, node: ast.AST) -> None:
        self.assigned: dict[str, list[ast.expr]] = {}
        self.params: set[str] = set()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            self.params = {arg.arg for arg in (*node.args.args, *node.args.kwonlyargs, *node.args.posonlyargs)}
        nodes = _own_nodes(node)
        self.calls = [child for child in nodes if isinstance(child, ast.Call)]
        self.renames = any(_renames(call) for call in self.calls)
        for child in nodes:
            self._record(child)

    def _record(self, child: ast.AST) -> None:
        if isinstance(child, ast.Assign):
            for target in child.targets:
                self._bind(target, child.value)
        elif isinstance(child, ast.AnnAssign) and child.value is not None:
            self._bind(child.target, child.value)
        elif isinstance(child, ast.withitem) and child.optional_vars is not None:
            self._bind(child.optional_vars, child.context_expr)

    def _bind(self, target: ast.expr, value: ast.expr) -> None:
        if isinstance(target, ast.Name):
            self.assigned.setdefault(target.id, []).append(value)


def _resolved(expr: ast.expr, scopes: list[_Scope], roots: tuple[str, ...], depth: int = 3) -> set[str]:
    """The tokens of *expr* and, up to *depth* hops, of what the names in it were assigned."""
    found = tokens(ast.unparse(expr), roots)
    if depth == 0:
        return found
    for name in {n.id for n in ast.walk(expr) if isinstance(n, ast.Name)}:
        scope = next((s for s in scopes if name in s.assigned or name in s.params), None)
        for value in scope.assigned.get(name, []) if scope is not None else []:
            found |= _resolved(value, scopes, roots, depth - 1)
    return found


def _flagged(call: ast.Call, scopes: list[_Scope], lines: list[str], roots: tuple[str, ...]) -> ast.expr | None:
    target = write_target(call)
    if target is None or scopes[0].renames:
        return None
    if any(SINGLE_WRITER.search(line) for line in lines[call.lineno - 1:call.end_lineno or call.lineno]):
        return None
    resolved = _resolved(target, scopes, roots)
    shared = resolved & SHARED_TOKENS or ROOT_TOKEN in resolved
    return target if shared and not resolved & TEMPORARY_TOKENS else None


def findings(path: str, text: str, added: set[int], tree: ast.Module, roots: tuple[str, ...]) -> Iterator[Finding]:
    """Every truncating write of shared state that touches an added line of one Python file."""
    lines = text.split("\n")
    module = _Scope(tree)
    functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
    for scopes in ([module], *([_Scope(node), module] for node in functions)):
        for call in scopes[0].calls:
            end = call.end_lineno or call.lineno
            if not added.intersection(range(call.lineno, end + 1)):
                continue
            target = _flagged(call, scopes, lines, roots)
            if target is not None:
                yield Finding(PARTIAL_WRITE, path, call.lineno, end,
                              f"non-atomic write of shared state: `{ast.unparse(call.func)}` writes "
                              f"`{ast.unparse(target)}`, which another process may read; a crash, a SIGTERM or a "
                              "concurrent reader sees a truncated file", REMEDY)
