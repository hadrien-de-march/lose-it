"""Is a deferred finding's code PROVEN GONE from main? The evidence rules of ``tracker_proven_gone.py``.

A finding is :data:`GONE` only when every check below holds. Anything else is :data:`LIVE` (its code is still found) or
:data:`UNPROVEN` (the sweep cannot decide), and neither ever closes a section:

1. it cites a file, and that file is readable at the section's Source SHA;
2. it quotes code: a backtick span of the finding (split at ``...``) or the cited line itself, :data:`MIN_CODE`
   non-blank characters or more, found in the cited file at the Source SHA;
3. none of that code is in ANY file on main, whitespace ignored (a shifted line, a moved block, a renamed file);
4. no function or class that enclosed the cited line or a quoted piece is still defined on main;
5. less than half the long lines of the body of each of them are on main;
6. each piece WAS inside such a function or class, with one long line at least: a constant, a setting or a line of
   prose that is gone may only have been edited, or moved AND edited when its file was deleted (a changelog fragment
   folded into the changelog), so it stays UNPROVEN, unless its whole lane was removed (``_tracker_proven_gone_lane``);
7. every text file of main was searched, whatever its kind: code moves between files and into other languages;
8. the cited file was not renamed, and one main commit that names its pull request is shown to have removed the code.

A match wrongly found leaves a finding LIVE, never GONE. No model is called: text and git only.
"""

from __future__ import annotations

import ast
import bisect
import io
import re
import tokenize
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from _deferral_ledger_lines import MIN_CODE, quoted_pieces, squash

#: A body line needs this many non-blank characters to count in check 5.
MIN_BODY_CHARS = 20
#: Names many files define: check 4 leaves one of them out where a class or function with a name of its own is around
#: it. With none around it, any definition of the common name on main keeps the finding open.
COMMON_NAMES = frozenset({
    "main", "run", "_main", "__init__", "__call__", "__post_init__", "setUp", "tearDown", "build_parser",
    "parse_args", "wrapper", "inner", "decorator", "cli", "usage", "die", "log", "fail",
})
GONE, LIVE, UNPROVEN = "GONE", "LIVE", "UNPROVEN"
_PY_DEF_RE = re.compile(r"^(\s*)(?:async\s+def|def|class)\s+([A-Za-z_]\w*)")
_SH_DEF_RE = re.compile(r"^(\s*)(?:function\s+([A-Za-z_][\w:-]*)|([A-Za-z_][\w:-]*)\s*\(\)\s*[{(]?)")
_PR_RE = re.compile(r"\(#(\d+)\)\s*$|\bMerge pull request #(\d+)\b")


@dataclass(frozen=True)
class Evidence:
    """One piece of quoted code: its exact text at the Source SHA, its squashed form and the 1-based line it is on."""

    raw: str
    norm: str
    line: int


@dataclass(frozen=True)
class Removal:
    """The main commit that removed a finding's code; ``code`` is the removed text, empty when the file was deleted."""

    sha: str
    subject: str
    code: str = ""

    @property
    def pr(self) -> int | None:
        found = _PR_RE.search(self.subject)
        return int(found.group(1) or found.group(2)) if found else None


@dataclass(frozen=True)
class Grade:
    """One finding's grade, its reason, and for GONE the commit that removed its code; ``lane`` is the removed lane
    folder the proof needed, empty when it needed none."""

    status: str
    reason: str
    removal: Removal | None = None
    lane: str = ""


@dataclass(frozen=True)
class Lane:
    """The declared lane folder a cited file sits in; ``doubt`` says why it is not proven removed, empty when it is."""

    folder: str
    doubt: str = ""


#: ``() -> the lane of the finding's file``, ``None`` when it sits in none.
LaneCheck = Callable[[], "Lane | None"]


@dataclass
class Corpus:
    """Every text file of main, squashed into one searchable string; ``unsearched`` names the files left out, and
    ``lane_roots`` the folders whose direct sub-folders are lanes."""

    files: Mapping[str, str]
    unsearched: Sequence[str] = ()
    lane_roots: Sequence[str] = ()
    _paths: list[str] = field(init=False)
    _squashed: dict[str, str] = field(init=False)
    _starts: list[int] = field(init=False)
    _blob: str = field(init=False)

    def __post_init__(self) -> None:
        self._paths = sorted(self.files)
        self._squashed = {path: squash(self.files[path]) for path in self._paths}
        self._starts, position = [], 0
        for path in self._paths:
            self._starts.append(position)
            position += len(self._squashed[path]) + 1
        self._blob = "\x00".join(self._squashed[path] for path in self._paths)

    def on_main(self, path: str) -> bool:
        return path in self._squashed or path in self.unsearched

    def holder(self, norm: str, path: str | None = None) -> str | None:
        """The first file holding squashed *norm* (only *path* when given), or ``None``."""
        if path is not None:
            return path if norm in self._squashed.get(path, "\x00") else None
        found = self._blob.find(norm)
        return None if found < 0 else self._paths[bisect.bisect_right(self._starts, found) - 1]


#: ``(cited file, its evidence, still on main) -> the commit that removed it``: ``None`` when none is proven; a string
#: says why the file does not count as removed (a rename).
Finder = Callable[[str, Sequence[Evidence], bool], "Removal | str | None"]


def _located(norm: str, source: str) -> Evidence | None:
    """Squashed *norm* as *source* writes it (whitespace anywhere between its characters), or ``None``."""
    match = re.search(r"\s*".join(re.escape(char) for char in norm), source)
    return Evidence(match.group(0), norm, source.count("\n", 0, match.start()) + 1) if match else None


def evidence_of(text: str, source: str, line: int | None) -> list[Evidence]:
    """The finding's quoted code found in the cited file at the Source SHA, then its cited line, each once (check 2)."""
    found: dict[str, Evidence] = {}
    for norm in map(squash, quoted_pieces(text)):
        piece = _located(norm, source) if len(norm) >= MIN_CODE else None
        if piece is not None:
            found.setdefault(norm, piece)
    lines = source.splitlines()
    cited = lines[line - 1].strip() if line is not None and 1 <= line <= len(lines) else ""
    if line is not None and len(squash(cited)) >= MIN_CODE:
        found[squash(cited)] = Evidence(cited, squash(cited), line)
    return list(found.values())


def _kind(path: str) -> str:
    """The suffix that says what language *path* holds: ``.py`` for ``x.py`` and for its template ``x.py.j2``."""
    return PurePosixPath(path.removesuffix(".j2")).suffix


def _definition(path: str, text: str) -> tuple[int, str] | None:
    """The ``(indent, name)`` of the function or class *text* opens, in Python or shell (a shell file may embed
    Python)."""
    suffix = _kind(path)
    python = _PY_DEF_RE.match(text) if suffix in (".py", ".sh", ".bash") else None
    if python is not None:
        return len(python.group(1)), python.group(2)
    shell = _SH_DEF_RE.match(text) if suffix in (".sh", ".bash") else None
    return (len(shell.group(1)), shell.group(2) or shell.group(3)) if shell is not None else None


def _dedent(text: str, indent: int) -> int:
    """The indent a definition above *text* must be under to hold what *text*'s block holds. A blank line, a comment
    and a line that only closes or opens a bracket (the end of a signature) say nothing."""
    bare = text.strip()
    return indent if not bare or bare[0] in "#)]}{" else min(indent, len(text) - len(text.lstrip()))


def enclosing(path: str, source: str, line: int) -> list[tuple[int, str]]:
    """The ``(line index, name)`` of every function and class around *line*, the innermost first; the common names are
    left out unless all are common. A line at the margin ends the search: what stands above it does not hold what is
    under it."""
    lines = source.splitlines()
    if not 1 <= line <= len(lines):
        return []
    current = lines[line - 1]
    indent = len(current) - len(current.lstrip()) if current.strip() else len(source)
    chain: list[tuple[int, str]] = []
    for index in range(line - 1, -1, -1):
        found = _definition(path, lines[index])
        if found is not None and (found[0] < indent or index == line - 1):
            chain.append((index, found[1]))
            indent = found[0]
        elif found is None:
            indent = _dedent(lines[index], indent)
        if indent == 0:
            break
    return [item for item in chain if item[1] not in COMMON_NAMES] or chain


def _python_body(source: str, start: int) -> list[str]:
    """The lines of the statements of the Python definition at index *start*, its signature left out (also when the
    first statement is on the signature's own line); none when Python cannot parse the file."""
    try:
        nodes = list(ast.walk(ast.parse(source)))
    except (SyntaxError, ValueError):
        return []
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.lineno == start + 1:
            first, *others = source.splitlines()[node.body[0].lineno - 1: node.end_lineno]
            return [first.encode()[node.body[0].col_offset:].decode(errors="replace"), *others]  # an offset in bytes
    return []


def _signature_end(lines: Sequence[str], start: int) -> int:
    """The index of the last line of the signature opening at *start*. A shell one ends on its own line, where a last
    ``(`` opens the body; Python's tokenizer skips quotes and comments, and raises its own error (``TokenError``,
    ``SyntaxError``) on a template mark or a quote it cannot read: such a signature has no end."""
    if _PY_DEF_RE.match(lines[start]) is None:
        return start
    for token in tokenize.generate_tokens(io.StringIO("\n".join(lines[start:]) + "\n").readline):
        if token.type == tokenize.NEWLINE:
            return start + token.start[0] - 1
    raise tokenize.TokenError("no line of code ends there")


def _unread(path: str, source: str, start: int) -> str | None:
    """Why the definition at index *start* of *path* cannot be read, in the words of Python's parser (a Python file) or
    tokenizer (a template's signature); ``None`` when it can."""
    try:
        if path.endswith(".py"):
            ast.parse(source)
        else:
            _signature_end(source.splitlines(), start)
    except tokenize.TokenError as exc:  # its second argument counts lines from the signature, not from the file
        return f"its signature has no end the sweep can read in `{path}` at the Source SHA (TokenError: {exc.args[0]})"
    except (SyntaxError, ValueError) as exc:
        return f"Python does not parse `{path}` at the Source SHA ({type(exc).__name__}: {exc})"
    return None


def _indented_body(source: str, start: int) -> list[str]:
    """The lines under the definition at index *start* of a shell file or a template, which no parser reads: from the
    end of its signature to the first line that is not deeper than it; none when that end is not found
    (:func:`_unread` says why)."""
    lines = source.splitlines()
    try:
        end = _signature_end(lines, start)
    except (tokenize.TokenError, SyntaxError):
        return []
    indent = len(lines[start]) - len(lines[start].lstrip())
    body: list[str] = []
    for text in lines[end + 1:]:
        if text.strip() and len(text) - len(text.lstrip()) <= indent:
            break
        body.append(text)
    return body


def _body(path: str, source: str, start: int) -> list[str]:
    """The squashed long lines of the definition opening at index *start* of *path*. None: it cannot be recognised."""
    body = _python_body(source, start) if path.endswith(".py") else _indented_body(source, start)
    return [squash(text) for text in body if len(squash(text)) >= MIN_BODY_CHARS]


def _defined_in(corpus: Corpus, name: str) -> str | None:
    """The file on main that still defines *name*, or ``None``."""
    forms = (f"def{name}(", f"def{name}[", f"class{name}(", f"class{name}:", f"class{name}[", f"{name}()",
             f"function{name}")
    return next((holder for form in forms if (holder := corpus.holder(form)) is not None), None)


def _still_stands(corpus: Corpus, path: str, source: str, opener: tuple[int, str]) -> str | None:
    """Checks 4 and 5 on one enclosing definition: why it still stands on main."""
    start, name = opener
    holder = _defined_in(corpus, name)
    if holder is not None:
        return f"`{name}`, which held its code, is still defined in `{holder}`"
    body = _body(path, source, start)
    held = sum(1 for line in body if corpus.holder(line) is not None)
    return f"{held} of the {len(body)} long lines of `{name}` are still on main" if held * 2 >= len(body) > 0 else None


def still_live(corpus: Corpus, path: str, source: str, evidence: Sequence[Evidence]) -> str | None:
    """Checks 3 to 5: why the finding's code still stands on main, or ``None``."""
    for item in evidence:  # the cited file first: the cheap read decides most findings
        holder = corpus.holder(item.norm, path) or corpus.holder(item.norm)
        if holder is not None:
            return f"its code `{one_line(item.raw)}` is still in `{holder}`"
    openers = {opener for item in evidence for opener in enclosing(path, source, item.line)}
    reasons = (_still_stands(corpus, path, source, opener) for opener in sorted(openers, reverse=True))
    return next((reason for reason in reasons if reason is not None), None)


def _unsearched(corpus: Corpus, path: str) -> str | None:
    """Check 7: the file that was not searched and may hold the code, or ``None``."""
    if path in corpus.unsearched:
        return f"`{path}` is on main but too large, or not text, to search"
    if corpus.unsearched:
        return f"`{corpus.unsearched[0]}` was not searched (too large, or not text): it may hold the code"
    return None


def _unrecognised(path: str, source: str, evidence: Sequence[Evidence]) -> str | None:
    """Check 6: why code that is not found may only have been edited, or ``None``."""
    openers = [next(iter(enclosing(path, source, item.line)), None) for item in evidence]
    if None in openers:
        return f"its code in `{path}` was in no function or class the sweep reads, so it may only have been edited"
    short = next((opener for opener in openers if opener is not None and not _body(path, source, opener[0])), None)
    if short is None:
        return None
    start, name = short
    fault = _unread(path, source, start)
    return (f"`{name}`, which held its code, is unread: {fault}" if fault else
            f"`{name}`, which held its code, is too short to recognise under another name")


def one_line(text: str, limit: int = 90) -> str:
    flat = " ".join(text.split()).replace("`", "'")
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _removed_lane(doubt: str | None, find_lane: LaneCheck) -> tuple[str | None, str]:
    """``(the doubt of check 6 that is left, the removed lane that answered it)``; the lane is read only on a doubt."""
    lane = find_lane() if doubt is not None else None
    if lane is None:
        return doubt, ""
    return (f"{doubt}; {lane.doubt}", "") if lane.doubt else (None, lane.folder)


def grade(original: Mapping[str, object], source: str | None, corpus: Corpus, find_removal: Finder,
          find_lane: LaneCheck = lambda: None) -> Grade:
    """One original (``file``, ``line``, ``text``) graded by the checks above; *source* is its cited file at the
    section's Source SHA, ``None`` when that cannot be read."""
    path, cited, text = str(original.get("file") or ""), original.get("line"), str(original.get("text") or "")
    if not path or re.search(r"[\s:]", path):
        return Grade(UNPROVEN, "it cites no file a ledger line can name")
    if source is None:
        return Grade(UNPROVEN, f"`{path}` cannot be read at the Source SHA")
    evidence = evidence_of(text, source, cited if isinstance(cited, int) else None)
    if not evidence:
        return Grade(UNPROVEN, f"it quotes no code of {MIN_CODE} characters or more that `{path}` held")
    live = still_live(corpus, path, source, evidence)
    if live is not None:
        return Grade(LIVE, live)
    doubt, lane = _unsearched(corpus, path), ""
    if doubt is None:
        doubt, lane = _removed_lane(_unrecognised(path, source, evidence), find_lane)
    if doubt is not None:
        return Grade(UNPROVEN, doubt)
    removal = find_removal(path, evidence, corpus.on_main(path))
    if isinstance(removal, str):
        return Grade(UNPROVEN, removal)
    if removal is None or removal.pr is None:
        return Grade(UNPROVEN, "its code is gone, but no main commit naming a pull request is shown to remove it")
    how = "its code is gone from every file" if removal.code else "its file was deleted and its code is in no other"
    return Grade(GONE, f"its whole lane `{lane}` was removed and its code is in no file" if lane else how, removal,
                 lane)
