"""The LINES of the fixed-on-main ledger (``_deferral_original_main_fix``): their grammar, the proof of a ``gone`` one.

A line names one deferred original, the main commit that settled it and the evidence, in one of two shapes::

    - FIXED ON MAIN <owner/repo#T.S.K> (section #<parent>): `<sha>` (PR #<n>) <path>:<line>: <evidence>
    - FIXED ON MAIN <owner/repo#T.S.K> (section #<parent>): `<sha>` (PR #<n>) <path>:gone: <evidence>

The first shows the fix at a line of today's code. The second (loseit-reference-2026-12 row n13) is for a finding whose
code no longer exists, so that no line can show it: *path* is the original's own cited file, and either the commit
deleted it, or the evidence OPENS with the removed code as a JSON string (``"def old(x):" is gone, ...``).
:func:`gone_problem` proves it from the files themselves: the code belonged to the finding at its section's Source SHA,
the named commit removed it, and the PR head does not hold it. Whitespace is ignored in every comparison, so a
reformatted line still counts as held. Whether the DEFECT survives elsewhere stays the reviewer's judgement.

Stdlib only, Python 3.8 (the review runner's interpreter)."""

from __future__ import annotations

import json
import re
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple  # noqa: UP035 -- runtime aliases, Python 3.8

from _deferral_original_dismissal import _diff_target

MARKER = "- FIXED ON MAIN "
LINE_RE = re.compile(
    r"^- FIXED ON MAIN ([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+\.\d+\.\d+) \(section #(\d+)\): "
    r"`([0-9a-f]{7,40})` \(PR #(\d+)\) ([^\s:]+):(\d+|gone): (\S.*)$")
#: The fewest non-blank characters of removed code a ``gone`` line may quote: a shorter piece matches anywhere.
MIN_CODE = 12
_SPAN_RE = re.compile(r"``([^`\n]+?)``|`([^`\n]+)`")
_ELLIPSIS_RE = re.compile(r"\.\.\.|…")
#: ``(path, ref) -> the file's text``, ``None`` when that commit holds no such file; raises when it cannot tell.
FileAt = Callable[[str, str], Optional[str]]  # noqa: UP045


class Entry(NamedTuple):
    """One ledger line: the original, its section's parent PR, the main commit and its PR, the evidence."""

    ident: str
    parent: int
    sha: str
    pr: int
    path: str
    line: Optional[int]  # noqa: UP045 -- None: a `gone` line
    text: str
    at: str  # the ledger file:line the PR adds

    @property
    def place(self) -> str:
        """``<path>:<line>``, or ``<path>:gone``."""
        return f"{self.path}:{'gone' if self.line is None else self.line}"


def _hunk_start(line: str) -> int:
    match = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
    return int(match.group(1)) if match is not None else 0


def added_lines(diff: str, directory: str) -> List[Tuple[str, int, str]]:  # noqa: UP006
    """``(path, head line, text)`` of every ``- FIXED ON MAIN`` line the unified *diff* ADDS to a Markdown file
    under *directory*."""
    found: List[Tuple[str, int, str]] = []  # noqa: UP006
    path, line_no, in_hunk = None, 0, False
    for raw in (diff or "").split("\n"):  # Git ends a diff line at LF only
        text = raw[:-1] if raw.endswith("\r") else raw
        if text.startswith("diff --git "):
            path, in_hunk = None, False
        elif not in_hunk and text.startswith("+++ "):
            path = _diff_target(text)
        elif text.startswith("@@"):
            in_hunk, line_no = True, _hunk_start(text)
        elif in_hunk and text.startswith("+"):
            if path and path.startswith(directory) and path.lower().endswith(".md") and text[1:].startswith(MARKER):
                found.append((path, line_no, text[1:].rstrip()))
            line_no += 1
        elif in_hunk and not text.startswith("-") and not text.startswith("\\"):
            line_no += 1
    return found


def parse(lines: List[Tuple[str, int, str]]) -> Tuple[Dict[str, Entry], Dict[str, Tuple[str, str]]]:  # noqa: UP006
    """The well-formed entries by original id, and ``{key: (ledger file:line, why)}`` for every refused line: a
    malformed one (keyed by its location) or an id named by two different lines (ambiguous, both refused)."""
    entries: Dict[str, Entry] = {}  # noqa: UP006
    refused: Dict[str, Tuple[str, str]] = {}  # noqa: UP006
    for path, line_no, text in lines:
        at, match = f"{path}:{line_no}", LINE_RE.match(text)
        if match is None:
            refused[at] = (at, "malformed: a ledger line reads `- FIXED ON MAIN <owner/repo#T.S.K> (section "
                               "#<parent>): `<sha>` (PR #<n>) <path>:<line, or gone>: <evidence>`")
            continue
        ident, parent, sha, pr, ev_path, ev_line, evidence = match.groups()
        entry = Entry(ident.lower(), int(parent), sha, int(pr), ev_path,
                      None if ev_line == "gone" else int(ev_line), evidence, at)
        if entry.ident in refused or (entry.ident in entries and entries[entry.ident][:7] != entry[:7]):
            refused[entry.ident] = (at, f"{entry.ident} is named by two different ledger lines: ambiguous")
            entries.pop(entry.ident, None)
        else:
            entries.setdefault(entry.ident, entry)
    return entries, refused


def squash(text: str) -> str:
    """*text* without any whitespace: the form every comparison of removed code uses."""
    return "".join(text.split())


def quoted_pieces(text: str) -> List[str]:  # noqa: UP006
    """The code a finding quotes: each backtick span of *text*, split where ``...`` leaves something out. Its prose is
    never code."""
    return [piece for match in _SPAN_RE.finditer(text)
            for piece in _ELLIPSIS_RE.split(match.group(1) or match.group(2))]


def removed_code(evidence: str) -> str:
    """The code a ``gone`` line's evidence opens with (a JSON string), else ``""``."""
    try:
        code, _end = json.JSONDecoder().raw_decode(evidence)
    except ValueError:
        return ""
    return code if isinstance(code, str) else ""


def _belongs(code: str, text: str, cited: Optional[int], source: Optional[str]) -> bool:  # noqa: UP045
    """Whether squashed *code* is the finding's: in the *source* it was written against, and one whole piece its *text*
    quotes or the very line it cites. A part of either, or a word of its prose, is not."""
    lines = (source or "").splitlines()
    line = squash(lines[cited - 1]) if cited is not None and 1 <= cited <= len(lines) else ""
    return code in squash(source or "") and (code == line or code in map(squash, quoted_pieces(text)))


def gone_problem(entry: Entry, original_file: str, finding: Tuple[str, Optional[int], str],  # noqa: UP006, UP045
                 head: str, file_at: FileAt) -> Tuple[Optional[str], str]:  # noqa: UP006, UP045
    """``(why the `gone` line is refused or None, what the runner proved)``; *finding* is the original's text, cited
    line and section's Source SHA. A file it cannot read raises ``RuntimeError``."""
    path, (text, cited, source_sha) = entry.path, finding
    if path != original_file:
        return f"a `gone` line names the original's own file {original_file}, not {path}", ""
    before, after, now = (file_at(path, ref) for ref in (f"{entry.sha}^", entry.sha, head))
    if before is None:
        return f"{path} did not exist before commit {entry.sha}, so it removed nothing there", ""
    if now is None:
        why = None if after is None else f"commit {entry.sha} did not delete {path}: the file is still there after it"
        return why, f"{path} does not exist: this commit deleted it"
    code = squash(removed_code(entry.text))
    if len(code) < MIN_CODE:
        return (f"{path} exists at the PR head, so the evidence must open with the removed code as a JSON string of "
                f"{MIN_CODE} non-blank characters or more"), ""
    if not _belongs(code, text, cited, file_at(path, source_sha)):
        return f"the quoted code is not the finding's: no whole piece its text quotes, nor its line, in {path}", ""
    if code not in squash(before) or (after is not None and code in squash(after)):
        return f"commit {entry.sha} did not remove the quoted code from {path}", ""
    return (f"the quoted code is still in {path} at the PR head" if code in squash(now) else None,
            f"{path} no longer holds the quoted code: this commit removed it")
