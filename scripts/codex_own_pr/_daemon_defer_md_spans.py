# Source part of ``_daemon_orchestrate_defer``: paragraph ids, setext headings, display math and multi-line
# code spans.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_md_fences import _markdown_lines
    from codex_own_pr._daemon_defer_md_visible import _BACKTICK_RUN_RE, _PARAGRAPH_INTERRUPT_RE

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


# A block that is exactly ONE line -- an ATX heading, a thematic break, a
# Setext underline, a table delimiter row: the line after it is a NEW block,
# so a backtick run on it never pairs with one on the heading. ``## Metadata
# `draft`` + newline + a Source-SHA field renders the field (measured
# 2026-08-21); sharing the heading's paragraph paired the heading's stray
# backtick across the boundary and dropped the field (round-54 review of
# hstack#1566). A list item or a blockquote line, by contrast, OPENS a
# paragraph the next line continues, so those keep sharing.
_SINGLE_LINE_BLOCK_RE = re.compile(
    r"^ {0,3}(?:#{1,6}(?:[ \t]|$)|(?:\*[ \t]*){3,}$|(?:-[ \t]*){3,}$|(?:_[ \t]*){3,}$|=+[ \t]*$"
    r"|\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$)"
)


def _paragraph_ids(text: str) -> list[int]:
    """Per character offset, the paragraph its line belongs to: a blank line or an interrupter starts a new one."""
    ids: list[int] = []
    paragraph = 0
    for line in _markdown_lines(text, keepends=True):
        single = _SINGLE_LINE_BLOCK_RE.match(line) is not None
        if single or not line.strip() or _PARAGRAPH_INTERRUPT_RE.match(line):
            paragraph += 1
        ids.extend([paragraph] * len(line))
        if single:
            paragraph += 1
    return ids


def _closing_run(runs: list[tuple[int, int]], opener: int, ids: list[int]) -> int:
    """Index of the run that closes ``runs[opener]`` -- same length, same paragraph -- or -1."""
    start, end = runs[opener]
    length, paragraph = end - start, ids[start]
    for j in range(opener + 1, len(runs)):
        j_start, j_end = runs[j]
        if ids[j_start] != paragraph:
            return -1
        if j_end - j_start == length:
            return j
    return -1


# A Setext underline: ``=`` or ``-`` runs alone on a line. It turns the WHOLE
# paragraph above it into a heading, so a ``**Source SHA:**`` line underlined
# that way is a HEADING, not this deferral's field -- and reading it as a field
# let an unrelated issue satisfy the tracker predicate and be refreshed
# (measured 2026-08-21; round-66 review of hstack#1566).
_SETEXT_UNDERLINE_LINE_RE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")


# A GitHub display-math block: a line that is exactly ``$$``, its contents, and
# a closing ``$$`` line. Content there renders as MATH, so a heading or a
# Source-SHA line inside one is not a marker a reader sees (round-75 review of
# hstack#1566).
#
# HONEST LIMIT: the /markdown API this module's other rules were measured
# against does NOT process ``$$`` -- it renders those lines literally -- so the
# oracle cannot observe the feature, while GitHub's issue view does render it.
# The direction is therefore chosen, not measured: HIDING costs a duplicate
# tracker if we are wrong, whereas exposing markers a reader never saw would let
# an unrelated issue be adopted and overwritten. Fenced ``math`` blocks need no
# rule -- the fence stripper already removes any fenced block.
_DISPLAY_MATH_DELIMITER_RE = re.compile(r"^ {0,3}\$\$[ \t]*$")


def _outside_display_math(text: str) -> str:
    """``text`` with every ``$$`` display-math block, delimiters included, replaced by blank lines."""
    lines = _markdown_lines(text)
    kept: list[str] = []
    inside = False
    for line in lines:
        if _DISPLAY_MATH_DELIMITER_RE.match(line):
            inside = not inside
            kept.append(" ")
            continue
        kept.append(" " if inside else line)
    return "\n".join(kept)


def _outside_setext_headings(text: str) -> str:
    """``text`` with every Setext-underlined paragraph -- and its underline -- replaced by blank lines."""
    lines = _markdown_lines(text)
    keep = [True] * len(lines)
    for index, line in enumerate(lines):
        if index == 0 or not _SETEXT_UNDERLINE_LINE_RE.match(line):
            continue
        cursor = index - 1
        if not _underlinable(lines[cursor]):
            continue
        keep[index] = False
        while cursor >= 0 and _underlinable(lines[cursor]):
            keep[cursor] = False
            cursor -= 1
    return "\n".join(line if kept else " " for line, kept in zip(lines, keep))


def _underlinable(line: str) -> bool:
    """Whether ``line`` is paragraph text a Setext underline below it would absorb into the heading."""
    return bool(line.strip()) and _PARAGRAPH_INTERRUPT_RE.match(line) is None


def _outside_multiline_code_spans(text: str) -> str:
    """``text`` with every code span that crosses a line ending replaced by one space.

    Backtick runs pair the CommonMark way: a run opens a span that the next run
    of exactly its length closes, within one paragraph; a run with no closer is
    literal. A length with no closer left in its paragraph is not searched
    again, so the walk stays linear in the runs.
    """
    out: list[str] = []
    cursor = 0
    for start, span_end in _code_span_ranges(text):
        if "\n" in text[start:span_end] or "\r" in text[start:span_end]:
            out.append(text[cursor:start])
            out.append(" ")
            cursor = span_end
    out.append(text[cursor:])
    return "".join(out)


def _code_span_ranges(text: str) -> list[tuple[int, int]]:
    """Every code span in ``text`` as ``(start, end)`` offsets, delimiters included, paired the CommonMark way."""
    runs = [(m.start(), m.end()) for m in _BACKTICK_RUN_RE.finditer(text)]
    if not runs:
        return []
    ids = _paragraph_ids(text)
    ranges: list[tuple[int, int]] = []
    unclosed: set[tuple[int, int]] = set()
    i = 0
    while i < len(runs):
        start, end = runs[i]
        key = (end - start, ids[start])
        closer = -1 if key in unclosed else _closing_run(runs, i, ids)
        if closer < 0:
            unclosed.add(key)
            i += 1
            continue
        ranges.append((start, runs[closer][1]))
        i = closer + 1
    return ranges
