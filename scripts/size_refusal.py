"""The words of a size refusal: how many lines are too many, and which parts could move.

Every size limit ends its line with :func:`advice`. The parts are found by indentation alone, so one reader serves
every language; it only names candidates, and never decides what is over a limit.
"""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import _walk_functions  # noqa: E402

#: A line that ends, continues or explains the part above it instead of opening one.
_CONTINUES = re.compile(r"[)\]}#*/]|(?:fi|done|esac|else|elif|then|do|except|finally|catch)\b")
_HEADING = re.compile(r"#{1,6} ")
_LABEL_CHARS = 60
NO_SIZE = "; no size is known"


class Unmeasured(str):
    """A refusal of what could not be read: no size is known, so ``Size deferred:`` does not cover it. It ends with
    ``NO_SIZE``, by which ``size_main_check.py`` knows it in the printed answer."""

    def __new__(cls, text: str) -> Unmeasured:
        return super().__new__(cls, text + NO_SIZE)


class Part(NamedTuple):
    line: int  #: counted from 1
    label: str
    lines: int


def _starts(lines: list[str], document: bool) -> list[int]:
    """The lines that open a part: those at the smallest indentation, or the headings of a document."""
    if document:
        return [number for number, line in enumerate(lines) if _HEADING.match(line)]
    filled = [line for line in lines if line.strip()]
    edge = min((len(line) - len(line.lstrip()) for line in filled), default=0)
    return [number for number, line in enumerate(lines)
            if line[edge:edge + 1].strip() and not line[:edge].strip() and not _CONTINUES.match(line[edge:])]


def longest_parts(text: str, *, document: bool = False, count: int = 2) -> list[Part]:
    """The longest parts of ``text`` that hold more than one line, the longest first. ``document``: Markdown."""
    lines = text.split("\n")
    starts = _starts(lines, document)
    parts: list[Part] = []
    if not starts:  # a document without a heading
        return parts
    for start, end in zip(starts, [*starts[1:], len(lines)], strict=True):
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        label = lines[start].strip().rstrip(" {([:=;")
        parts.append(Part(start + 1, label[:_LABEL_CHARS], end - start))
    return sorted((part for part in parts if part.lines > 1), key=lambda part: -part.lines)[:count]


def python_body(text: str, qualname: str) -> str:
    """The lines under the ``def`` of the longest function called ``qualname``; ``""`` when there is none."""
    found = [node for name, node in _walk_functions(ast.parse(text), prefix="") if name == qualname]
    if not found:
        return ""
    node = max(found, key=lambda item: (item.end_lineno or 0) - item.lineno)
    body = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
    return "\n".join(text.split("\n")[body[0].lineno - 1:node.end_lineno]) if body else ""


def advice(excess: int, where: str, parts: Iterable[Part], *, numbered: bool = True) -> str:
    """``; 5 lines too many: move 5 or more to ...``, with the parts that could go. ``numbered``: their line numbers are
    those of the file."""
    named = ", ".join(f"`{part.label}` ({f'line {part.line}, ' if numbered else ''}{part.lines} lines)"
                      for part in parts)
    return (f"; {excess} line{'s' * (excess != 1)} too many: move {excess} or more to {where}"
            + (f". Its longest parts: {named}" if named else ""))
