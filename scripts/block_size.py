"""How long one class, one component or one literal object may be. It reads text, never git; stdlib only.

The size of a block is its lines of code: blank lines, comment lines and docstrings do not count.

* Python: a class, and a module-level name bound to a literal table (a dict, list, set or tuple, bare or inside a call,
  or ``dict(...)`` and its like), also under a module-level ``if`` or ``try``.
* TypeScript and JavaScript: a top-level function, class or table, a default export without a name included. It opens on
  a line at column zero that ends with a bracket and closes on the next bracket at column zero that opens nothing: what
  the formatter writes. One that never closes cannot be measured: a ``SyntaxError``, like Python that does not parse,
  never a short block.

A block over the limit is debt: it may stay, change or move, and never grows. A new one may not pass the limit.
The pieces of a class that is cut up are moved, not new.
"""

from __future__ import annotations

import ast
import hashlib
import re
from collections import Counter
from collections.abc import Iterator, Mapping
from typing import Final, NamedTuple

#: The most lines of code of one block, and of one block of a test file.
MAX_BLOCK_LINES: Final = 100
MAX_TEST_BLOCK_LINES: Final = 200
SCRIPT_SUFFIXES: Final = (".ts", ".tsx", ".js", ".jsx")
SUFFIXES: Final = (".py", *SCRIPT_SUFFIXES)
_TEST_PATH: Final = re.compile(
    r"(^|/)(tests?|e2e|__tests__)/|(^|/)(test_[^/]*|conftest)\.py$|_test\.py$|\.(test|spec)\.\w+$"
)
_TABLES: Final = (ast.Dict, ast.List, ast.Set, ast.Tuple)
_CONSTRUCTORS: Final = {"dict", "list", "set", "tuple", "frozenset"}
_SCOPES: Final = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_OPENS: Final = re.compile(
    r"^(?:(?:export )?(?:default )?(?:declare )?(?:abstract )?(?:async )?"
    r"(?:(?P<kind>function\*?|class)(?![\w$])\s*(?!extends\b)(?P<name>[\w$]+)?|(?:const|let|var)\s+(?P<bound>[\w$]+))"
    r"|export default\b).*[({\[]\s*$"
)
_KINDS: Final = {"function": "function", "class": "class"}
_REOPENS: Final = re.compile(r"[({\[]\s*$")
_HOLDS_A_TABLE: Final = re.compile(r"=>|[{\[]\s*$", re.MULTILINE)


class Block(NamedTuple):
    kind: str
    name: str
    lines: int
    code: str  #: the digest of its code, so that a block moved unchanged is recognised
    parts: tuple[str, ...] = ()  #: of a class, the digest of each statement, so that a piece of it is recognised


Blocks = dict[tuple[str, str], Block]


class Refusal(NamedTuple):
    path: str
    block: Block
    before: int
    limit: int

    def render(self) -> str:
        was = f"was {self.before}" if self.before else "new"
        what = f"{self.path}: {self.block.kind} {self.block.name}"
        return f"  {what} has {self.block.lines} lines of code ({was}; limit {self.limit})"


def limit_of(path: str) -> int:
    return MAX_TEST_BLOCK_LINES if _TEST_PATH.search(path) else MAX_BLOCK_LINES


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _doc_lines(node: ast.AST) -> set[int]:
    """The lines of every docstring under ``node``."""
    lines: set[int] = set()
    for unit in ast.walk(node):
        if isinstance(unit, _SCOPES) and ast.get_docstring(unit, clean=False) is not None:
            text = unit.body[0]
            lines.update(range(text.lineno, (text.end_lineno or text.lineno) + 1))
    return lines


def _python_nodes(
    parent: ast.AST, prefix: str = "", module: bool = True
) -> Iterator[tuple[str, str, ast.expr | ast.ClassDef]]:
    """(kind, name, node) of every class at any depth, and of every table bound to a name outside functions, classes."""
    for node in ast.iter_child_nodes(parent):
        name = f"{prefix}{node.name}" if isinstance(node, _SCOPES) else prefix
        if isinstance(node, ast.ClassDef):
            yield "class", name, node
        elif module and isinstance(node, ast.Assign | ast.AnnAssign) and _is_table(node.value):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            assert node.value is not None  # why: _is_table answered yes
            yield "object", ast.unparse(target), node.value
        inner = f"{name}." if name and name != prefix else prefix
        yield from _python_nodes(node, inner, module and not isinstance(node, _SCOPES))


def _is_table(value: ast.expr | None) -> bool:
    """A literal table, or a call that wraps one (``MappingProxyType({...})``) or builds one (``dict(a=1)``)."""
    if isinstance(value, ast.Call):
        if isinstance(value.func, ast.Name) and value.func.id in _CONSTRUCTORS:
            return True
        return any(_is_table(argument) for argument in value.args)
    return isinstance(value, _TABLES)


def _python_blocks(text: str) -> Iterator[Block]:
    source = text.split("\n")
    for kind, name, node in _python_nodes(ast.parse(text)):
        free = _doc_lines(node)
        span = range(node.lineno, (node.end_lineno or node.lineno) + 1)
        quoted = _quoted_lines(node)
        code = [number for number in span if number not in free and (line := source[number - 1].strip())
                and (line[0] != "#" or number in quoted)]
        yield Block(kind, name, len(code), _digest(ast.dump(node)), _parts(node))


def _quoted_lines(node: ast.AST) -> set[int]:
    """The lines that start inside a string: a ``#`` there opens no comment."""
    lines: set[int] = set()
    for part in ast.walk(node):
        if isinstance(part, ast.JoinedStr) or (isinstance(part, ast.Constant) and isinstance(part.value, str)):
            lines.update(range(part.lineno + 1, (part.end_lineno or part.lineno) + 1))
    return lines


def _parts(node: ast.expr | ast.ClassDef) -> tuple[str, ...]:
    """The digest of each statement of a class; its docstring does not count."""
    if not isinstance(node, ast.ClassDef):
        return ()
    return tuple(_digest(ast.dump(item)) for item in node.body[ast.get_docstring(node, clean=False) is not None:])


def _closing_line(lines: list[str], start: int) -> int:
    """The line that closes the block opened on ``start``."""
    for number in range(start + 1, len(lines)):
        if lines[number][:1] in {"}", ")", "]"} and not _REOPENS.search(lines[number]):
            return number
    raise SyntaxError(f"line {start + 1} opens a block that no bracket at column zero closes: {lines[start].strip()!r}")


def _script_blocks(text: str) -> Iterator[Block]:
    lines = text.split("\n")
    number = 0
    while number < len(lines):
        opened = _OPENS.match(lines[number])
        if not opened:
            number += 1
            continue
        end = _closing_line(lines, number)
        code = _script_code(lines[number:end + 1])
        kind = _KINDS.get((opened["kind"] or "").rstrip("*"), "object")
        # why: a plain call opens with "(" too; an arrow, also one on that first line, or a table inside makes it a block
        if kind != "object" or not code[0].endswith("(") or _HOLDS_A_TABLE.search("\n".join(code)):
            yield Block(kind, opened["name"] or opened["bound"] or "default", len(code), _digest("\n".join(code)))
        number = end


def _script_code(block: list[str]) -> list[str]:
    """The lines that hold code: no blank line, no comment. ``/*`` opens a comment only where it starts its line and its
    own ``*/`` follows: elsewhere it can stand in a string, and in doubt a line counts."""
    lines = [raw.strip() for raw in block]
    code: list[str] = []
    number = 0
    while number < len(lines):
        line = lines[number]
        if line.startswith("/*") and (end := _comment_end(lines, number)) is not None:
            number, line = end, lines[end].partition("*/")[2].strip()
        if line and not line.startswith("//"):
            code.append(line)
        number += 1
    return code


def _comment_end(lines: list[str], start: int) -> int | None:
    """The line that closes the comment opened on ``start``; None when another one opens first, or none closes."""
    for number in range(start, len(lines)):
        if number > start and lines[number].startswith("/*"):
            return None
        if "*/" in lines[number]:
            return number
    return None


def blocks_of(path: str, text: str) -> Blocks:
    """The blocks of one file by kind and name, the longest where a name repeats. A file that does not parse raises
    ``SyntaxError``: an unread file is not a file without long blocks."""
    found: Blocks = {}
    for block in _python_blocks(text) if path.endswith(".py") else _script_blocks(text):
        known = found.get((block.kind, block.name))
        if known is None or block.lines > known.lines:
            found[block.kind, block.name] = block
    return found


def inside(path: str, text: str, block: Block) -> str:
    """The lines between the first and the last one of a block of ``text``; where a name repeats, of the longest."""
    lines = text.split("\n")
    if path.endswith(".py"):
        spans = [(node.lineno, (node.end_lineno or node.lineno) - (kind == "object"))
                 for kind, name, node in _python_nodes(ast.parse(text)) if (kind, name) == (block.kind, block.name)]
    else:
        found = [(number, _OPENS.match(line)) for number, line in enumerate(lines)]
        spans = [(number + 1, _closing_line(lines, number)) for number, opened in found
                 if opened and (opened["name"] or opened["bound"] or "default") == block.name]
    start, end = max(spans, key=lambda span: span[1] - span[0], default=(0, 0))
    return "\n".join(lines[start:end])


def _more(block: Block | None, than: Block | None) -> Counter[str]:
    """The statements ``block`` holds and ``than`` does not."""
    return Counter(block.parts if block else ()) - Counter(than.parts if than else ())


def _cut_out(old: Mapping[str, Blocks], new: Mapping[str, Blocks]) -> dict[str, list[Counter[str]]]:
    """Per class name, the statements that left a class of that name: one counter per class that lost some."""
    gone: dict[str, list[Counter[str]]] = {}
    for path, blocks in old.items():
        for key, block in blocks.items():
            if lost := _more(block, new.get(path, {}).get(key)):
                gone.setdefault(block.name, []).append(lost)
    return gone


def _claim(gained: Counter[str], sources: list[Counter[str]]) -> None:
    """Take the statements a class within its limit gained out of what left: no longer class may count them again."""
    for rest in sources:
        taken = gained & rest
        rest.subtract(taken)
        gained = gained - taken


def _moved(block: Block, left: list[Block], gone: Mapping[str, list[Counter[str]]]) -> bool:
    """Whether a block new in its file left another one: with the same code or, for a class, as statements that all left
    ONE class of the same name. One move excuses one block: a second copy is new."""
    if here := Counter(block.parts):
        source = next((rest for rest in gone.get(block.name, []) if not here - rest), None)
        if source is not None:
            source.subtract(here)
        return source is not None
    if block in left:
        left.remove(block)
        return True
    return False


def refusals(before: Mapping[str, str], after: Mapping[str, str]) -> list[Refusal]:
    """Every block that ``after`` leaves over its limit and longer than ``before`` had it. Both map a path to its text;
    a file the change adds is missing from ``before``, one it deletes from ``after``, a renamed one is under its new
    path in both. A block that left one file and stands with the same code in another is moved, not new; so is a class
    whose every statement left one class of the same name."""
    old = {path: _old_blocks(path, text) for path, text in before.items()}
    new = {path: _new_blocks(path, text) for path, text in after.items()}
    left = [block for path, blocks in old.items() for key, block in blocks.items() if key not in new.get(path, {})]
    gone = _cut_out(old, new)
    over: list[Refusal] = []
    for path, blocks in new.items():
        for key, block in blocks.items():
            known = old.get(path, {}).get(key)
            item = Refusal(path, block, known.lines if known else 0, limit_of(path))
            if block.lines > max(item.limit, item.before):
                over.append(item)
            else:
                _claim(_more(block, known), gone.get(block.name, []))
    return [item for item in over if item.before or not _moved(item.block, left, gone)]


def _old_blocks(path: str, text: str) -> Blocks:
    """The blocks of the old text; when it cannot be read, every block of the new one counts as new."""
    try:
        return blocks_of(path, text)
    except SyntaxError:
        return {}


def _new_blocks(path: str, text: str) -> Blocks:
    try:
        return blocks_of(path, text)
    except SyntaxError as error:
        named = SyntaxError(f"{path}: {error}")
        named.filename = path
        raise named from error
