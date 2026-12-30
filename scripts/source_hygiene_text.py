"""Cut one file into the blocks of words ``source_hygiene.py`` judges, each word still tied to its line.

A comment wrapped over several lines is one block, so a sentence cut by the wrap is read whole. Python is read by its
own tokenizer; every other language line by line, by the comment marks of its suffix.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from prose_ratchet import UNREADABLE, docstring

COMMENT, DOCSTRING, STRING, CODE, DOC = "comment", "docstring", "string", "code", "doc"
DOC_SUFFIXES = (".md", ".mdx", ".rst", ".txt")
MARKUP_SUFFIXES = (".tsx", ".jsx", ".html", ".vue", ".svelte")
SLASH_SUFFIXES = (".ts", ".js", ".mjs", ".cjs", ".css", ".scss", ".swift", ".kt", *MARKUP_SUFFIXES)
#: Files without a suffix that are read; any other is read only when its first line names an interpreter.
NAMED = re.compile(r"(?:Dockerfile|Containerfile|Makefile)\b")
#: The block ``hstack sync`` writes into a file the repository owns; its text is judged in hstack.
MANAGED = re.compile(r"<!-- (>>>|<<<) hstack managed block ")
SENTENCE = r'"(?:[^"\\]|\\.)*"' + r"|'(?:[^'\\]|\\.)*'"
#: What opens a comment outside a quoted text, per family of languages, and what closes it (the line end when nothing).
HASH = re.compile(SENTENCE + r"|(?P<mark>(?:^|(?<=\s))#(?!!))")
#: The slashes of a web address open no comment; those right after another colon do (``case 1:// why``).
SLASH = re.compile(SENTENCE + r"|`[^`]*`|(?P<mark>/\*|(?<!http:)(?<!https:)//|<!--)")
DASH = re.compile(SENTENCE + r"|(?P<mark>/\*|--)")
JINJA = re.compile(r"\{#(.*?)#\}")
CLOSING = {"/*": "*/", "<!--": "-->"}
#: What decorates the start of a comment line: more marks, a star, a ruler.
DECORATION = re.compile(r"[#\s]*(?:[*/!-]+(?=\s|$))?\s*")
SHOWN = re.compile(SENTENCE + r"|`[^`]*`")
MARKUP_TEXT = re.compile(r"(?:^|>)([^<>{}=;]+)(?:<|\{|$)")
#: A line of text and not of code: a plain YAML value, a line of a here-document or of a multi-line string.
PLAIN = re.compile(r"\s*(?:- )?(?:[\w.-]+:\s+)?([^\W\d_][^{}=;$<>\[\]|`\\]*)$")
NEW_PARAGRAPH = re.compile(r"\s*(?:[-*+]\s|\d+[.)]\s|#+\s|\||```|$)")
LITERAL = re.compile(r"([A-Za-z]*)('''|\"\"\"|'|\")(.*)\2", re.DOTALL)
#: Tokens that may stand between two literals Python joins into one string.
BETWEEN = (tokenize.NL, tokenize.COMMENT)
F_START, F_MIDDLE, F_END = (getattr(tokenize, f"FSTRING_{name}", -1) for name in ("START", "MIDDLE", "END"))
#: Text that opens on one line and goes on below it: a here-document, a YAML block, a template literal.
SHELL_KINDS = ("", ".sh", ".bash", ".zsh")
OPENS_HERE = re.compile(r"<<[-~]?\s*[\"']?(\w+)[\"']?")
OPENS_YAML = re.compile(r"(\s*)(?:- )?[\w.\"'-]+:\s+[|>][-+\d]*\s*(?:#.*)?$")
#: Longer lines are minified code or data, not sentences; only links and paths are looked for in them.
LONGEST_LINE = 5000


class Block(NamedTuple):
    """Words that belong together: their part of the file, and each line's number and text."""

    part: str
    lines: tuple[tuple[int, str], ...]


def suffix(path: str) -> str:
    """The language suffix, empty for a named file: a template or a part is read as the file it makes."""
    name = PurePosixPath(path).name.removesuffix(".part").removesuffix(".j2")
    return "" if NAMED.match(name) else PurePosixPath(name).suffix


def has_language(path: str, text: str) -> bool:
    """Whether a file without a suffix says what it is: by its name, or by its first line."""
    return bool(suffix(path) or text.startswith("#!") or NAMED.match(PurePosixPath(path).name))


def one_line_end(text: str) -> str:
    """The text without its byte order mark, every line end written the same way."""
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _joined(part: str, lines: Iterable[tuple[int, str]]) -> Iterator[Block]:
    """One block per run of lines that follow each other."""
    run: list[tuple[int, str]] = []
    for number, text in lines:
        if run and number > run[-1][0] + 1:
            yield Block(part, tuple(run))
            run = []
        run.append((number, text))
    if run:
        yield Block(part, tuple(run))


def _code(text: str) -> list[Block]:
    """Every line as it stands: a path or a link is residue in any part of a file."""
    return [Block(CODE, ((number, line),)) for number, line in enumerate(text.split("\n"), 1) if line.strip()]


def _literal(token: tokenize.TokenInfo) -> list[tuple[int, str]]:
    """The lines of one literal without its quotes; none for a raw one, which is a pattern and not a sentence."""
    found = LITERAL.fullmatch(token.string)
    prefix, body = (found.group(1), found.group(3)) if found else ("", token.string)
    if "r" in prefix.lower():
        return []
    body = body.replace('\\"', '"').replace("\\'", "'").replace("\\n", "  ")
    return [(token.start[0] + at, line) for at, line in enumerate(body.split("\n"))]


def _strings(tokens: list[tokenize.TokenInfo], docs: set[int]) -> Iterator[Block]:
    """One block per string, the literals Python joins taken together; ``docs`` holds the first lines of docstrings."""
    lines: list[tuple[int, str]] = []
    depth, first = 0, 0
    for token in tokens:
        depth += (token.type == F_START) - (token.type == F_END)
        if token.type in (tokenize.STRING, F_MIDDLE, F_START, F_END):
            first = first or token.start[0]
            if token.type == tokenize.STRING and first in docs:
                yield Block(DOCSTRING, tuple(_doc_lines(token)))
            elif token.type in (tokenize.STRING, F_MIDDLE):
                lines += _literal(token)
        elif not depth and token.type not in BETWEEN:
            if lines:
                yield Block(STRING, tuple(lines))
            lines, first = [], 0


def _doc_lines(token: tokenize.TokenInfo) -> list[tuple[int, str]]:
    found = LITERAL.fullmatch(token.string)
    body = found.group(3) if found else token.string
    return [(token.start[0] + at, line) for at, line in enumerate(body.split("\n"))]


def _tokens(text: str) -> list[tokenize.TokenInfo]:
    return list(tokenize.generate_tokens(io.StringIO(text).readline))


def _python(text: str) -> list[Block]:
    tree, tokens = ast.parse(text), _tokens(text)
    docs = {doc.lineno for node in ast.walk(tree) if (doc := docstring(node)) is not None}
    comments = [(token.start[0], token.string.lstrip("#: ")) for token in tokens if token.type == tokenize.COMMENT]
    return [*_joined(COMMENT, comments), *_strings(tokens, docs), *_code(text)]


def _paragraphs(text: str) -> Iterator[Block]:
    run: list[tuple[int, str]] = []
    for number, line in enumerate(text.split("\n"), 1):
        if run and NEW_PARAGRAPH.match(line):
            yield Block(DOC, tuple(run))
            run = []
        if line.strip():
            run.append((number, line.lstrip("> ")))
    if run:
        yield Block(DOC, tuple(run))


def _marks(kind: str) -> re.Pattern[str]:
    if kind == ".sql":
        return DASH
    return SLASH if kind in SLASH_SUFFIXES else HASH


def _cut(line: str, marks: re.Pattern[str], inside: str) -> tuple[str, list[str], str]:
    """The code of one line, its comments, and the mark that still has to close the last one."""
    code, words, at = "", [], 0
    while at < len(line) or (inside and not words):
        if not inside:
            found = next((match for match in marks.finditer(line, at) if match["mark"]), None)
            code += line[at:found.start()] if found else line[at:]
            if not found:
                break
            at, inside = found.end(), CLOSING.get(found["mark"], "\n")
        end = line.find(inside, at)
        words.append(line[at:] if end < 0 else line[at:end])
        if end < 0:
            return code, words, "" if inside == "\n" else inside
        at, inside = end + len(inside), ""
    return code, words, inside


def _shown(number: int, code: str, markup: bool) -> Iterator[Block]:
    """Each text one line of code quotes or shows."""
    found = [quoted[1:-1] for quoted in SHOWN.findall(code)] + (MARKUP_TEXT.findall(code) if markup else [])
    for words in found:
        yield Block(STRING, ((number, words.replace('\\"', '"')),))


def _by_line(path: str, text: str) -> list[Block]:
    kind = suffix(path)
    marks, markup, inside = _marks(kind), kind in MARKUP_SUFFIXES, ""
    comments: list[tuple[int, str]] = []
    plain: list[tuple[int, str]] = []
    shown: list[Block] = []
    for number, line in enumerate(text.split("\n"), 1):
        if len(line) > LONGEST_LINE:
            continue
        if path.endswith((".j2", ".part")):
            comments += [(number, words) for words in JINJA.findall(line)]
        code, words, inside = _cut(line, marks, inside)
        comments += [(number, DECORATION.sub("", part, count=1)) for part in words]
        if found := PLAIN.match(code):
            plain.append((number, found.group(1)))
        elif code.strip():
            shown += _shown(number, code, markup)
    return [*_joined(COMMENT, comments), *_joined(STRING, plain), *shown, *_code(text)]


def _is_python(path: str, text: str) -> bool:
    kind = suffix(path)
    return kind == ".py" or (not kind and "python" in text.split("\n", 1)[0])


def blocks(path: str, text: str) -> tuple[list[Block], str | None]:
    """The blocks of one file, and why it had to be read line by line when Python could not parse it."""
    text = one_line_end(text)
    if suffix(path) in DOC_SUFFIXES:
        return _outside_managed(list(_paragraphs(text)), text), None
    if _is_python(path, text):
        try:
            return _python(text), None
        except (*UNREADABLE, RecursionError) as error:
            return _by_line(path, text), None if path.endswith((".j2", ".part")) else str(error)
    return _outside_managed(_by_line(path, text), text), None


def _outside_managed(found: list[Block], text: str) -> list[Block]:
    """The blocks without the lines of the managed block; one that goes over its edge keeps its other lines."""
    edges = [number for number, line in enumerate(text.split("\n"), 1) if MANAGED.match(line)]
    if len(edges) != 2:
        return found
    return [part for block in found
            for part in _joined(block.part, (line for line in block.lines if not edges[0] <= line[0] <= edges[1]))]


def text_starts(path: str, text: str) -> dict[int, int]:
    """For each line of a text that goes over several lines, the line that text starts on."""
    text = one_line_end(text)
    if _is_python(path, text):
        try:
            return {line: start for start, end in _long_strings(_tokens(text)) for line in range(start, end + 1)}
        except UNREADABLE:
            return {}
    lines, found = text.split("\n"), {}
    for number in range(1, len(lines) + 1):
        if number not in found:
            found.update(dict.fromkeys(range(number, _text_end(suffix(path), lines, number) + 1), number))
    return found


def _long_strings(tokens: list[tokenize.TokenInfo]) -> Iterator[tuple[int, int]]:
    """The first and last line of each string, the literals Python joins taken together."""
    depth, first, last = 0, 0, 0
    for token in tokens:
        depth += (token.type == F_START) - (token.type == F_END)
        if depth or token.type in (tokenize.STRING, F_END):
            first, last = first or token.start[0], token.end[0]
        elif token.type not in BETWEEN and first:
            yield first, last
            first = 0


def _text_end(kind: str, lines: list[str], number: int) -> int:
    """The last line of the here-document, YAML block or template literal this line opens; the line itself if none."""
    line, before = lines[number - 1], 0
    if kind in (".yml", ".yaml") and (block := OPENS_YAML.match(line)):
        closing, before = rf"\s{{0,{len(block[1])}}}\S", 1
    elif kind in SHELL_KINDS and (here := OPENS_HERE.search(line)):
        closing = rf"\s*{here[1]}\s*$"
    elif kind in SLASH_SUFFIXES and line.count("`") % 2:
        closing = r"[^`]*`"
    else:
        return number
    closed = next((at for at in range(number, len(lines)) if re.match(closing, lines[at])), None)
    if closed is None:
        return len(lines) if before else number
    return closed + 1 - before
