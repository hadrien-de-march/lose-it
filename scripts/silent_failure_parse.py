"""What the silent-failure rule reads in a file: whether one ``subprocess.run`` result is checked, and a shell line.

* :func:`binding_is_checked` follows ONE assignment (``proc = subprocess.run(...)``) through the statements that can
  run after it, to the name's next assignment: a read of ``proc.returncode`` that belongs to another run bound to the
  same name proves nothing. Either branch of an ``if``, a handler, or the next turn of the loop counts as after it; a
  nested function or class does not.
* :func:`shell_lines` splits a shell source, line by line, into the code it executes and its comments. Quoted text is
  masked, because it executes nothing, except what does or may: a command substitution inside double quotes, the
  command given to ``trap``, ``eval`` or ``sh -c``, and a text over several lines or a here-document's body, which is
  mostly a program for another shell. A quote that nothing ends is an ordinary character.

``scripts/added_line_silent_failure.py`` holds the rule itself.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator, Mapping, Sequence

NESTED = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
LOOPS = (ast.For, ast.AsyncFor, ast.While)
#: How one path treats the binding: its exit code is read or handed on; its name is assigned again unread; the path
#: returns or raises with it unread, which only an enclosing handler or ``finally`` can still read; or it is pending.
READ, REPLACED, LEFT, OPEN = "read", "replaced", "left", "open"
Position = tuple[int, int]
HEREDOC = re.compile(r"(?<!<)<<-?[ \t]*(['\"]?)(\w+)\1(?!<)")
#: What ends just before a quoted text that a shell executes.
EXECUTES = re.compile(r"(?:^|[\s;&|({])(?:trap|eval|(?:\S*/)?(?:ba|da|z)?sh(?:\s+-\w+)*\s+-\w*c)\s+$")


def own_nodes(roots: Sequence[ast.AST]) -> Iterator[ast.AST]:
    """Every node of *roots*, the inside of nested functions, lambdas and classes excluded."""
    stack = list(roots)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, NESTED):
            stack.extend(ast.iter_child_nodes(node))


def _start(node: ast.AST) -> Position:
    return getattr(node, "lineno", -1), getattr(node, "col_offset", -1)


def _reads(node: ast.AST, name: str, after: Position) -> bool:
    """*node* reads *name*'s ``returncode``, or hands *name* on (returned, yielded, passed to a call), past *after*."""
    def named(value: ast.AST | None) -> bool:
        return isinstance(value, ast.Name) and value.id == name and _start(value) >= after

    if isinstance(node, ast.Attribute):
        return named(node.value) and node.attr in ("returncode", "check_returncode")
    if isinstance(node, ast.Return | ast.Yield):
        return named(node.value)
    return isinstance(node, ast.Call) and any(named(a) for a in [*node.args, *(k.value for k in node.keywords)])


def _plain(roots: Sequence[ast.AST], name: str, after: Position) -> str:
    """The fate of the binding over expressions or simple statements, counting only what is written past *after*."""
    nodes = list(own_nodes(roots))
    if any(_reads(n, name, after) for n in nodes):
        return READ
    stores = (n for n in nodes if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store))
    if any(_start(n) >= after for n in stores):
        return REPLACED
    return LEFT if any(isinstance(r, ast.Return | ast.Raise) for r in roots) else OPEN


def _either(fates: Sequence[str]) -> str:
    """Paths of which one runs: the fate that leaves the most to read, so a read on any of them is a read."""
    return next((fate for fate in (READ, OPEN, LEFT, REPLACED) if fate in fates), OPEN)


def _then(fates: Iterator[str]) -> str:
    """Steps that run one after the other: the first that settles it."""
    return next((f for f in fates if f != OPEN), OPEN)


def _finally(fate: str, final: str) -> str:
    """A path then its ``finally``, which runs even when the path returned or raised, and reads whatever the name
    holds by then."""
    return fate if fate in (READ, REPLACED) or final == OPEN else final


def _block(body: Sequence[ast.stmt], name: str) -> str:
    return _then(_statement(s, name) for s in body)


def _branches(stmt: ast.stmt, name: str) -> str:
    """The fate over a compound statement's bodies, its header left out."""
    if isinstance(stmt, ast.If):
        return _either([_block(stmt.body, name), _block(stmt.orelse, name)])
    if isinstance(stmt, LOOPS):
        return _either([_block(stmt.body, name), _block(stmt.orelse, name), OPEN])  # it may run zero times
    if isinstance(stmt, ast.With | ast.AsyncWith):
        return _block(stmt.body, name)
    if isinstance(stmt, ast.Try | ast.TryStar):
        whole = _then(_block(b, name) for b in (stmt.body, stmt.orelse))
        return _finally(_either([whole, *(_block(h.body, name) for h in stmt.handlers)]), _block(stmt.finalbody, name))
    if isinstance(stmt, ast.Match):
        return _either([*(_block(c.body, name) for c in stmt.cases), OPEN])  # no case may match
    return OPEN


def _header(stmt: ast.stmt) -> list[ast.AST]:
    """What the statement evaluates itself: everything but its bodies (a handler is a body)."""
    bodies = ("body", "orelse", "finalbody", "handlers", "cases")
    inside: list[ast.AST] = [s for field in bodies for s in getattr(stmt, field, None) or []]
    return [c for c in ast.iter_child_nodes(stmt) if not any(c is s for s in inside)] if inside else [stmt]


def _statement(stmt: ast.stmt, name: str, after: Position = (0, 0)) -> str:
    """The fate over one whole statement; for the one that holds the binding, over what it writes past *after*."""
    if isinstance(stmt, NESTED):
        return OPEN
    return _then(iter([_plain(_header(stmt), name, after), _branches(stmt, name)]))


def _around(stmt: ast.AST, parent: ast.AST, name: str) -> str:
    """The fate over what can still run of *parent* once *stmt*, one of its parts, has ended."""
    field, body = next((f, b) for f, b in ast.iter_fields(parent) if isinstance(b, list) and any(s is stmt for s in b))
    at = next(i for i, s in enumerate(body) if s is stmt)
    rest = OPEN if field in ("handlers", "cases") else _block(body[at + 1:], name)
    if isinstance(parent, LOOPS) and field == "body" and rest == OPEN:
        turn = _then(iter([_plain(_header(parent), name, (0, 0)), _block(body[:at], name)]))
        return _either([turn, _block(parent.orelse, name), OPEN])
    if field == "body" and rest == OPEN and isinstance(parent, ast.Try | ast.TryStar):
        rest = _block(parent.orelse, name)
    return _caught(rest, stmt, parent, name)


def _caught(fate: str, stmt: ast.AST, parent: ast.AST, name: str) -> str:
    """*fate* once the handlers (for a statement of the body) and the ``finally`` of *parent* have run; unchanged
    when it is no ``try``."""
    if not isinstance(parent, ast.Try | ast.TryStar) or any(s is stmt for s in parent.finalbody):
        return fate
    handlers = [_block(h.body, name) for h in parent.handlers] if any(s is stmt for s in parent.body) else []
    return _finally(_either([fate, *handlers]), _block(parent.finalbody, name))


def binding_is_checked(name: str, origin: ast.AST, scope: ast.AST, parents: Mapping[ast.AST, ast.AST]) -> bool:
    """The run bound to *name* at *origin* has its ``returncode`` read, or is handed on, before *name* is rebound."""
    stmt = origin
    while not isinstance(stmt, ast.stmt):
        stmt = parents[stmt]
    past = (getattr(origin, "end_lineno", 0), getattr(origin, "end_col_offset", 0))
    fate = OPEN if stmt is origin else _statement(stmt, name, past)
    node: ast.AST = stmt
    while fate in (OPEN, LEFT) and node is not scope and node in parents:
        parent = parents[node]
        fate = _around(node, parent, name) if fate == OPEN else _caught(fate, node, parent, name)
        node = parent
    return fate == READ


def _starts_comment(text: str, at: int) -> bool:
    return text[at] == "#" and (at == 0 or text[at - 1] in " \t\n;&|()")


def _end_of_line(text: str, at: int) -> int:
    end = text.find("\n", at)
    return len(text) if end < 0 else end


def _past(text: str, at: int, closer: str) -> int:
    """The index past the *closer* that ends the quoted text or substitution whose inside starts at *at*, over as
    many lines as it takes; -1 when nothing ends it."""
    if closer == "'":
        return text.find("'", at) + 1 or -1
    while 0 <= at < len(text):
        char = text[at]
        if char == closer:
            return at + 1
        if char == "\\":
            at += 2
        elif text.startswith("$(", at) or char == "`":
            at = _past(text, at + (2 if char == "$" else 1), ")" if char == "$" else "`")
        elif closer == '"':
            at += 1
        elif char in ("'", '"', "("):
            at = _past(text, at + 1, ")" if char == "(" else char)
        elif opened := HEREDOC.match(text, at):  # its body is no code of this shell
            body = re.compile(rf"\n[ \t]*{opened.group(2)}[ \t]*(?=\n|$)").search(text, opened.end())
            at = body.end() if body else opened.end()
        else:
            at = _end_of_line(text, at) if _starts_comment(text, at) else at + 1
    return -1


class _Script:
    """A shell source beside two copies of it, position for position: the code it executes, everything else masked,
    and its comments alone."""

    def __init__(self, text: str) -> None:
        self.text, self.code = text, list(text)
        self.comments = [c if c.isspace() else " " for c in text]
        self._run(0, len(text), noted=True)

    def _hide(self, at: int, end: int, by: str = "x") -> None:
        self.code[at:end] = [c if c.isspace() else by for c in self.text[at:end]]

    def _comment(self, at: int, end: int, noted: bool) -> int:
        stop = min(_end_of_line(self.text, at), end)
        if noted:
            self.comments[at:stop] = self.text[at:stop]
        self._hide(at, stop, " ")
        return stop

    def _run(self, at: int, end: int, noted: bool) -> None:
        """The code from *at* to *end*; its comments are kept only when *noted*: one inside a text given to a shell
        is no reason for the line."""
        bodies: list[str] = []
        while at < end:
            char = self.text[at]
            if _starts_comment(self.text, at):
                stop = self._comment(at, end, noted)
            elif char == "\\":
                stop = min(at + 2, end)
                self._hide(at, stop)
            elif char in ("'", '"'):
                stop = self._quote(at, end)
            elif char == "\n" and bodies:
                stop = self._program(at + 1, end, bodies.pop(0))
            else:
                opened = HEREDOC.match(self.text, at)
                bodies += [opened.group(2)] if opened else []
                stop = opened.end() if opened else at + 1
            at = stop

    def _program(self, at: int, end: int, word: str | None = None) -> int:
        """A program for another shell, up to the line *word* of a here-document: its quotes pair on one line only,
        and a comment is a reason only on a line that is all its own."""
        while at < end:
            stop = min(_end_of_line(self.text, at), end)
            if self.text[at:stop].strip() == word:
                return stop
            self._run(at, stop, noted=stop < end or word is not None)
            at = stop + 1
        return end

    def _quote(self, at: int, end: int) -> int:
        """A quoted text: masked, but for what a shell executes in it, or may; one nothing ends is an ordinary
        character."""
        char, stop = self.text[at], _past(self.text, at + 1, self.text[at])
        if not at < stop <= end:
            return at + 1
        line = self.text.rfind("\n", 0, at) + 1
        if EXECUTES.search("".join(self.code[line:at])):
            self.code[at] = self.code[stop - 1] = " "
            self._run(at + 1, stop - 1, noted=False)
        elif char == '"':
            self._expand(at, stop, masked="\n" not in self.text[at:stop])
        elif "\n" in self.text[at:stop]:
            self._program(at + 1, stop - 1)
        else:
            self._hide(at, stop)
        return stop

    def _expand(self, at: int, end: int, masked: bool) -> None:
        """A double-quoted text: its command substitutions are code, and the rest is *masked*, or left as it stands
        but for its comment lines."""
        while at < end:
            if not masked and self.text[at] == "#" and not self.text[self.text.rfind("\n", 0, at) + 1:at].strip():
                at = self._comment(at, end, noted=_end_of_line(self.text, at) < end)
                continue
            wide = 2 if self.text.startswith("$(", at) else 1 if self.text[at] == "`" else 0
            stop = _past(self.text, at + wide, ")" if wide == 2 else "`") if wide else -1
            if at < stop < end:
                self._run(at + wide, stop - 1, noted=True)
                at = stop
            else:
                stop = min(at + (2 if self.text[at] == "\\" else 1), end)
                if masked:
                    self._hide(at, stop)
                at = stop


def shell_lines(text: str) -> list[tuple[str, str]]:
    """Per line of a shell source: (the code it executes, quoted text masked; its comment, blank when it has none)."""
    script = _Script(text)
    return list(zip("".join(script.code).split("\n"), "".join(script.comments).split("\n"), strict=True))
