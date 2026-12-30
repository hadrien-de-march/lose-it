"""Rule ``load_time_clock``: a test file that reads the clock while it loads.

A module-level ``NOW = datetime.now(UTC)`` runs once, when pytest collects the file. The tests that use it run later, in
a long lane many minutes later, so "ten minutes ago" is as old as that wait and an age limit trips on a day when nothing
changed. The rule refuses a call of the wall clock (:data:`CLOCKS`) that an added line of a test file touches when it
runs at load: at module level, in a class body, a decorator (``parametrize`` included) or a default argument. The body
of a function or a lambda runs with its test and is not judged.

The compliant form reads the clock inside the test or a fixture, or uses a fixed time. A line whose time may be old says
why: ``# clock-at-load: <reason>``.
"""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from added_line_config import LOAD_TIME_CLOCK
from added_line_diff import Finding

#: The owner of a clock call, as its last name (``datetime.datetime.now`` is ``datetime``), and its methods.
CLOCKS = {
    "datetime": frozenset({"now", "utcnow", "today"}),
    "date": frozenset({"today"}),
    "time": frozenset({"time", "time_ns"}),
}
EXEMPT_RE = re.compile(r"#\s*clock-at-load:\s*\S")
REMEDY = ("read the clock inside the test or a fixture, or use a fixed time; a time that may be old says why: "
          "`# clock-at-load: <reason>`")


def _clock(node: ast.AST) -> str:
    """The clock *node* calls, such as ``time.time``; empty for anything else."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return ""
    value = node.func.value
    owner = value.attr if isinstance(value, ast.Attribute) else value.id if isinstance(value, ast.Name) else ""
    return f"{owner}.{node.func.attr}" if node.func.attr in CLOCKS.get(owner, ()) else ""


def _only_named(node: ast.AST) -> bool:
    """An assignment that gives its value a name and does nothing else with it: ``A, B = ...`` goes through it."""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return bool(targets) and not any(isinstance(target, ast.Tuple | ast.List) for target in targets)


def _run_when_made(node: ast.AST) -> ast.AST:
    """Of a generator that nobody goes through yet, what making it runs: its first iterable, which may be one too."""
    while isinstance(node, ast.GeneratorExp):
        node = node.generators[0].iter
    return node


def _run_at_load(node: ast.AST) -> Iterator[ast.AST]:
    """*node* and all below it that runs while the file loads: of a function, its decorators and defaults only; of a
    generator that is only given a name, what it goes through first."""
    yield node
    below: list[ast.AST] = list(ast.iter_child_nodes(node))
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
        decorators = [] if isinstance(node, ast.Lambda) else node.decorator_list
        below = [*decorators, *node.args.defaults, *(value for value in node.args.kw_defaults if value is not None)]
    named = _only_named(node)
    for child in below:
        yield from _run_at_load(_run_when_made(child) if named else child)


def findings(path: str, text: str, added: set[int], tree: ast.Module) -> Iterator[Finding]:
    """Every clock read at load that touches an added line of one test file."""
    rows = text.split("\n")
    for node in _run_at_load(tree):
        clock = _clock(node)
        if not clock or not isinstance(node, ast.Call):
            continue
        last = node.end_lineno or node.lineno
        explained = any(EXEMPT_RE.search(row) for row in rows[node.lineno - 1:last])
        if explained or not added.intersection(range(node.lineno, last + 1)):
            continue
        yield Finding(LOAD_TIME_CLOCK, path, node.lineno, last,
                      f"`{clock}()` runs while the test file loads: its time is as old as the wait before the test",
                      REMEDY)
