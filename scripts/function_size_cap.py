"""The fleet's code-size metric, in ONE implementation.

The authority for the rule itself is ``docs/engineering-standards.md``
("Code size limits"); this module is its executable half. Everything that needs
to answer "how many executable lines is this function?" imports from here — the
diff-scoped gate ``scripts/check_function_size_cap.py`` and any per-path ratchet
guard a consumer writes alike.

Why one implementation and not eight: in the reference consumer each guard once
carried (or imported from another test module) its own copy of the metric, and
the motivating defect of the very first one was that "is this function over?"
had two defensible answers. A second copy of a ruler is a second ruler.

THE BOUNDARY IS INCLUSIVE. ``count >= cap`` is the breach: exactly 30 executable
lines already violates the default cap, exactly 400 physical lines already
violates the file cap. Use :func:`violates_function_cap` and
:func:`violates_file_cap` rather than open-coding the comparison — a guard that
writes ``> 30`` while reporting ``must be < 30`` enforces a rule nobody holds.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import PurePosixPath

#: Executable source lines per function. Violated AT this number, not above it.
#: The default of ``.hstack.yaml`` ``quality.function_size_cap``; a consumer's
#: value reaches the functions below through their ``cap`` parameter.
MAX_FUNCTION_EXECUTABLE_LINES = 30

#: Test functions are held to the spirit only (``docs/engineering-standards.md``,
#: "Exemptions"): flagged when egregious, at this multiple of the production cap.
TEST_CAP_MULTIPLIER = 2

#: Executable source lines per TEST function at the default production cap.
MAX_TEST_FUNCTION_EXECUTABLE_LINES = MAX_FUNCTION_EXECUTABLE_LINES * TEST_CAP_MULTIPLIER

#: Physical lines per newly added source file. Violated AT this number.
MAX_FILE_PHYSICAL_LINES = 400

#: Path prefixes the caps never reach, in every repository: vendored JavaScript
#: trees. A consumer's OWN exempt trees (schema migrations, a staged-migration
#: directory, a vendored checkout) are named in ``.hstack.yaml``
#: ``quality.size_cap_exempt_paths`` and passed as ``extra_prefixes``. They are
#: not baked in here, because a canonical asset must not hardcode one
#: consumer's layout.
EXEMPT_PREFIXES: tuple[str, ...] = ("node_modules/",)

#: Path SEGMENTS the caps do not reach, anywhere in the path. ``fixtures`` is
#: here because ``docs/engineering-standards.md`` §Exemptions puts "data
#: tables, fixtures and seed data" outside BOTH caps, while ``is_test_path``
#: would otherwise hand a fixture module the merely-wider test cap.
#:
#: The doc's other exempt categories — generated files, vendored code and
#: lockfiles — need no segment here: this metric is only ever applied to
#: ``.py`` sources, so a lockfile or a generated data table is already out of
#: reach. Vendored trees are covered by the entries below and by the prefixes.
EXEMPT_SEGMENTS = frozenset(
    {"node_modules", ".venv", "venv", "site-packages", "__pycache__", "fixtures"}
)

_FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class Definition:
    """One function definition: its decorators (as source) and executable-line count."""

    signature: str
    count: int


def _counted_lines(source_lines: list[str], start: int, end: int) -> int:
    """Lines in ``[start, end]`` (1-based, inclusive) that are neither blank nor comment-only."""
    return sum(
        1
        for number in range(start, end + 1)
        if (text := source_lines[number - 1].strip()) and not text.startswith("#")
    )


def _docstring_node(node: _FunctionNode | ast.ClassDef) -> ast.Expr | None:
    """The function's docstring expression, or ``None`` when it has no docstring."""
    first = node.body[0] if node.body else None
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        return first
    return None


def executable_lines(node: _FunctionNode, *, source_lines: list[str]) -> int:
    """Physical span minus blank lines, comment-only lines and EVERY docstring in it.

    Docstrings are subtracted as the lines that were COUNTED for them, not as
    their full physical span: the span includes blank lines the count already
    excluded, so subtracting the span would discount them twice and
    under-report every paragraphed docstring.

    Every docstring inside the span is subtracted — the function's own AND
    those of nested functions and classes — because the outer span contains
    them too, and documentation is never executable in any enclosing unit. A
    wrapper holding a nested helper with a 32-line docstring is 4 lines of
    code, not 36.
    """
    counted = _counted_lines(source_lines, node.lineno, _end_of(node))
    return counted - len(_docstring_lines(node, source_lines))


def _docstring_lines(node: _FunctionNode, source_lines: list[str]) -> set[int]:
    """The COUNTED, documentation-ONLY line numbers of every docstring in ``node``'s span.

    Covers the docstrings of ``node`` and of the units nested in it. A line on
    which any OTHER statement starts is code, not documentation — a def line
    carrying its own one-line docstring, or a docstring followed by ``; x = 0``
    — and stays counted: subtracting it would under-report exactly the code
    the cap exists to measure.
    """
    docstrings = [doc for inner in ast.walk(node) if (doc := _unit_docstring(inner)) is not None]
    if not docstrings:
        return set()
    doc_ids = {id(doc) for doc in docstrings}
    code_starts = {
        stmt.lineno for stmt in ast.walk(node) if isinstance(stmt, ast.stmt) and id(stmt) not in doc_ids
    }
    lines: set[int] = set()
    for docstring in docstrings:
        for number in range(docstring.lineno, _end_of(docstring) + 1):
            text = source_lines[number - 1].strip()
            if text and not text.startswith("#") and number not in code_starts:
                lines.add(number)
    return lines


def _unit_docstring(inner: ast.AST) -> ast.Expr | None:
    """The docstring of a function or class node; ``None`` for any other node."""
    if isinstance(inner, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return _docstring_node(inner)
    return None


def _end_of(node: ast.stmt) -> int:
    """``node.end_lineno``, which ``ast.parse`` always populates.

    Typed ``int | None`` on the AST for nodes built by hand; a parsed tree never
    carries ``None`` there. Fail LOUD rather than defaulting to ``lineno``,
    which would silently measure a multi-line function as one line.
    """
    if node.end_lineno is None:
        raise ValueError(
            f"AST node {type(node).__name__} at line {node.lineno} has no end_lineno — "
            "the tree was not produced by ast.parse() and cannot be measured"
        )
    return node.end_lineno


def _qualify(prefix: str, name: str) -> str:
    return f"{prefix}.{name}" if prefix else name


def _walk_functions(parent: ast.AST, *, prefix: str) -> list[tuple[str, _FunctionNode]]:
    """Every function under ``parent``, depth-first, keyed by dotted qualified name.

    Qualified rather than bare names because two methods on two classes in one
    module routinely share a name; a bare-name mapping silently drops one of
    them, which is the vacuously-passing shape these guards exist to avoid.

    Descent is over ``ast.iter_child_nodes`` — every child, not an enumerated
    list of statement types. An enumerated descent is complete only against
    itself: it would miss a function defined inside an ``else:``, an ``except:``
    handler or a ``finally:`` block, because those are sibling fields of the
    ``body`` such a list names.
    """
    found: list[tuple[str, _FunctionNode]] = []
    for node in ast.iter_child_nodes(parent):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            qualname = _qualify(prefix, node.name)
            found.append((qualname, node))
            found.extend(_walk_functions(node, prefix=qualname))
        elif isinstance(node, ast.ClassDef):
            found.extend(_walk_functions(node, prefix=_qualify(prefix, node.name)))
        else:
            found.extend(_walk_functions(node, prefix=prefix))
    return found


def paired_definitions(head: list[Definition], base: list[Definition]) -> list[tuple[Definition, Definition | None]]:
    """Each definition of one name with the one it was before, or ``None`` when it is new.

    First one with the same decorators, then any left. So deleting an ``@overload`` stub leaves the unchanged
    implementation paired, while a NEW setter beside a getter is not.
    """
    remaining = list(base)
    pairs: list[tuple[Definition, Definition | None]] = []
    unmatched: list[Definition] = []
    for definition in head:
        same = next((old for old in remaining if old.signature == definition.signature), None)
        if same is None:
            unmatched.append(definition)
        else:
            remaining.remove(same)
            pairs.append((definition, same))
    left = [*remaining, *[None] * len(unmatched)]
    return pairs + list(zip(unmatched, left, strict=False))


def measure_definitions(text: str, *, filename: str) -> dict[str, list[Definition]]:
    """Every function definition in ``text``, grouped by dotted qualified name, in source order.

    A qualname CAN legitimately repeat: a property getter and its
    ``@x.setter``, two defs under opposite branches of an ``if``, an
    ``@overload`` stub before its implementation. No per-definition KEY can
    match such definitions across two revisions — ordinals shift when one is
    deleted, and decorators need not differ — so every definition is kept and
    the gate compares each qualname's GROUP (see ``check_function_size_cap``).

    Raises ``SyntaxError`` when ``text`` does not parse — callers decide whether
    an unparseable revision of a file is a violation or an error, but nothing
    here silently returns an empty mapping (that would read as "no functions").
    """
    tree = ast.parse(text, filename=filename)
    source_lines = text.split("\n")
    groups: dict[str, list[Definition]] = {}
    for qualname, node in _walk_functions(tree, prefix=""):
        signature = ",".join(ast.unparse(decorator) for decorator in node.decorator_list)
        count = executable_lines(node, source_lines=source_lines)
        groups.setdefault(qualname, []).append(Definition(signature, count))
    return groups


def measure_functions(text: str, *, filename: str) -> dict[str, int]:
    """Map every qualname in ``text`` to its LARGEST definition's executable-line count.

    Answers "how big is the function called X" for a per-path guard: the
    largest, because a guard that loses the larger of two same-named
    definitions fails in the one direction that matters — a false PASS.
    Attribution across revisions needs every definition, which is
    :func:`measure_definitions`.
    """
    return {
        qualname: max(definition.count for definition in definitions)
        for qualname, definitions in measure_definitions(text, filename=filename).items()
    }


def physical_lines(text: str) -> int:
    """Total physical lines, with ``wc -l`` semantics plus an unterminated final line.

    NOT ``len(text.split("\\n"))``: a file ending in a newline yields a trailing
    empty element there, so that idiom reports 401 for a 400-line file. Getting
    this wrong by one is exactly how a file-cap guard ends up enforcing a
    different number from the one it prints.
    """
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def is_test_path(path: str) -> bool:
    """Test code, which the standard holds to the spirit only."""
    posix = PurePosixPath(path)
    return (
        "tests" in posix.parts
        or posix.name.startswith("test_")
        or posix.name.endswith("_test.py")
        or posix.name == "conftest.py"
    )


def is_exempt_path(path: str, extra_prefixes: tuple[str, ...] = ()) -> bool:
    """Vendored trees, virtualenvs, fixtures, and the consumer's own exempt prefixes."""
    if path.startswith(EXEMPT_PREFIXES + tuple(p for p in extra_prefixes if p.endswith("/"))):
        return True
    if path in extra_prefixes:  # an exact file entry (no trailing ``/``) exempts that one file only
        return True
    return bool(EXEMPT_SEGMENTS.intersection(PurePosixPath(path).parts))


def function_cap_for(path: str, *, cap: int = MAX_FUNCTION_EXECUTABLE_LINES) -> int:
    """The executable-line cap that applies to functions in ``path``."""
    if is_test_path(path):
        return cap * TEST_CAP_MULTIPLIER
    return cap


def violates_function_cap(
    count: int, *, path: str, cap: int = MAX_FUNCTION_EXECUTABLE_LINES
) -> bool:
    """Inclusive boundary: a count EQUAL to the cap already violates it."""
    return count >= function_cap_for(path, cap=cap)


def violates_file_cap(count: int, *, path: str = "") -> bool:
    """Inclusive boundary: exactly ``MAX_FILE_PHYSICAL_LINES`` already violates it.

    Test suites are outside the file cap (``docs/engineering-standards.md``:
    "the 400-line file cap does not gate test suites"), so a ``path`` that is
    test code never violates it. ``path`` defaults to empty so a caller asking
    only about a count gets the plain inclusive comparison.
    """
    if path and is_test_path(path):
        return False
    return count >= MAX_FILE_PHYSICAL_LINES


def file_cap_breach(
    path: str, base_path: str, base_text: str | None, head_text: str, *, crossing: bool = True
) -> tuple[int, str] | None:
    """``(head_lines, reason)`` when a change ADDS a file at the cap or PUSHES one across it, else ``None``.

    A file the base lacks (``base_text is None``) breaches at ``MAX_FILE_PHYSICAL_LINES``. A file the
    base has breaches only when it was UNDER the cap there and is at or over it in the head (hstack#4304,
    ported from lose-it #12360): one already at or over the cap is the full-tree gate's business,
    never this diff-scoped rule's, because refusing its growth would red half of all merges. ``crossing=False``
    (``quality.file_cap_crossing: false``) restores the added-files-only rule. The base is scored with
    ``base_path``, so a pure rename of an over-cap file stays green and a move out of ``tests/`` is
    measured against the cap it now meets.
    """
    count = physical_lines(head_text)
    if not violates_file_cap(count, path=path):
        return None
    if base_text is None:
        return count, "new file added by this change"
    before = physical_lines(base_text)
    if not crossing or violates_file_cap(before, path=base_path):
        return None
    source = "" if base_path == path else f" as {base_path}"
    return count, f"pushed past the file cap by this change (was {before} lines{source})"
