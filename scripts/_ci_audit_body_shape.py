"""Whether a fragment BODY can be folded, and the markdown rules that decide.

Split out of ``_ci_audit_helpers`` when that file crossed the 400-line
budget (round-26 review of hstack#1604). The seam is the one validation
already works in two steps: a fragment is a FILE with a name and bytes,
and then it is a BODY with a markdown shape. This module is the second
step and imports nothing from the first, so the dependency runs one way
and the section metadata the shape rules are written against lives beside
them.

The section constants live here because every rule in this file is
expressed in terms of them: which sections fold into a table, what the
first line of each must look like, and which heading each lands under.
``_ci_audit_helpers`` re-exports them, so its callers are unchanged.

NOT a public API: the only supported call site is
``ci_audit_fragments.py``. Tests import that script and reach through its
re-exports.
"""

from __future__ import annotations

import hashlib
import importlib.util
import pathlib
import re
from collections.abc import Iterator

# Fragment section -> the ``## `` heading its body is folded under.
# ``finding`` carries its own ``## `` heading and is appended at the end
# of the document, so it anchors to no existing heading.
SECTION_HEADINGS: dict[str, str] = {
    "bottleneck": "Known bottlenecks",
    "tried": "Tried & measured",
    "dropped": "Dropped during review",
    "finding": "",
}

VALID_SECTIONS: tuple[str, ...] = tuple(SECTION_HEADINGS)

# Sections whose body is appended to a markdown TABLE rather than to
# prose. A blank line between rows would end the table, so these are
# spliced in without a separator and their bodies must be table rows.
TABLE_SECTIONS: tuple[str, ...] = ("bottleneck", "dropped")
# Deliberately NO per-section column count here. GFM DISCARDS cells past the
# header width, so an over-wide row (an unescaped pipe, usually) loses its
# last cell silently. Round 28 refused that against a constant describing
# hstack's OWN audit -- but every consumer keeps its own, and a two-column
# landmine table let a three-cell row through and deleted the fragment
# (round-29 review). The width can only be read from the table, so
# ``over_wide_row_reason`` takes it as an argument and the fold supplies it
# from the live destination header.

# Order fragments are folded in, so a --collect run reads top-to-bottom
# the way the audit document itself does.
SECTION_COLLECT_ORDER: tuple[str, ...] = ("bottleneck", "tried", "dropped", "finding")

# What the first non-empty body line must look like, per section.
SECTION_BODY_PREFIX: dict[str, str] = {
    "bottleneck": "|",
    "dropped": "|",
    "tried": "### ",
    "finding": "## ",
}

# CommonMark fences: up to three leading spaces, three or more backticks or
# tildes, and an optional info string on the OPENING fence only. Matching a
# bare ``^```-`` would miss an indented example block, and ignoring the marker
# would let a ``~~~`` line close a backtick fence -- either way the scanner
# resumes inside a code block and treats example rows as live content.
# The negative lookahead is CommonMark's rule for BACKTICK fences only: their
# info string may not contain a backtick (a tilde fence's may). Without it a
# line like ```` ```js`x ```` was read as a fence opener, so a fragment could
# hide a live ``##`` behind something that is not a fence at all -- and its
# later closing fence then became a real unclosed opener, swallowing the audit
# sections after it (review of hstack#1604).
_FENCE_RE = re.compile(r"^ {0,3}(?P<marker>`{3,}(?![^`]*`)|~{3,})(?P<info>.*)$")
# Up to three leading spaces, exactly as CommonMark defines an ATX heading.
# ``^## `` recognised only a column-zero one, so a fragment carrying
# ``   ## Dropped during review`` passed the stray-heading check, was
# collected, and rendered a SECOND level-two section -- every later
# collection then targeting the malformed copy. The check and the section
# finder must read a heading the same way the renderer does (review of
# hstack#1604).
# The character AFTER the hashes may be a space OR A TAB: CommonMark requires
# whitespace, not U+0020 specifically. Matching only the space meant a fragment
# carrying a tab-separated ``##`` heading passed --check, was collected, and
# rendered the SECOND level-two section this pattern exists to prevent -- the
# identical defect the leading-indent clause above already fixed once, wearing
# a different whitespace character (round-28 review).
# The `(?:[ \t]|$)` alternative is not decoration: a bare ``##`` is a VALID
# empty ATX h2. Verified against the reference implementation (markdown-it-py
# in commonmark mode): ``##`` and ``  ##`` parse as h2, ``##x`` as a
# paragraph, ``###`` as h3. Requiring a space missed the empty one, so a
# ``tried`` body such as ``### Pass\n\n##\n\nEvidence`` passed validation and
# --collect then created an empty level-two section and deleted the fragment,
# leaving the evidence outside the section it belonged to (review of
# hstack#1604). The `#` after `##` is what still excludes `###`.
_H2_RE = re.compile(r"^ {0,3}##(?:[ \t]|$)")
# A SETEXT underline: the line of dashes (level 2) or equals (level 1) that
# turns the paragraph line ABOVE it into a heading. Measured against
# markdown-it in GitHub-flavoured mode rather than assumed, because the
# discriminators are not obvious: a BLANK line before the dashes makes them a
# thematic break instead, a run of any length counts, up to three leading
# spaces are allowed, and a real table is immune because its delimiter row
# carries pipes.
_SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}(?:-+|=+)[ \t]*$")


def _load_table_shape() -> object:
    """Load the table rules by PATH, never by a process-global module name.

    Same reason as every sibling here: a plain import would let the first
    checkout to run bind the global name, defeating the per-checkout
    isolation the suite pins.
    """

    module_path = pathlib.Path(__file__).resolve().with_name("_ci_audit_table_shape.py")
    suffix = hashlib.sha256(str(module_path).encode("utf-8")).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(f"_ci_audit_table_shape_{suffix}", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"_ci_audit_body_shape: could not load {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_TABLE_SHAPE = _load_table_shape()
_CODE_BLOCK_INDENT = _TABLE_SHAPE._CODE_BLOCK_INDENT
is_table_delimiter = _TABLE_SHAPE.is_table_delimiter
is_table_row = _TABLE_SHAPE.is_table_row
table_cell_count = _TABLE_SHAPE.table_cell_count
over_wide_row_reason = _TABLE_SHAPE.over_wide_row_reason
_table_body_reason = _TABLE_SHAPE._table_body_reason


_SETEXT_H2_UNDERLINE_RE = re.compile(r"^ {0,3}-+[ \t]*$")
# Level ONE as well as level two. A fragment carrying ``# New root`` was
# accepted, and folding it REPARENTED every section of the audit under a
# new h1 while the fragment was deleted (agent-review HIGH on #1604). The
# rule a fragment is held to is deliberately blunt -- nothing above ``### ``
# -- because DETECTING which heading is stray is what kept producing these:
# ATX vs setext, one text line vs several, h1 vs h2. Refusing the whole
# class needs no markdown subtleties and cannot be narrowly wrong.
_ATX_H1_OR_H2_RE = re.compile(r"^ {0,3}#{1,2}(?:[ \t]|$)")


def opens_h2(lines: list[str], index: int) -> tuple[bool, str]:
    """Whether ``lines[index]`` STARTS a level-2 heading, and its title text.

    The ONE definition, because there are two spellings and they drifted: the
    fragment scanner learned setext while the document scanners stayed
    ATX-only, so a setext ``## `` in the audit was invisible to ``find_heading``
    and ``section_end``. A tried fragment was then appended past that
    unrecognised section boundary and its source deleted (agent-review HIGH on
    #1604).

    A setext heading STARTS at its TEXT line -- the dashes underneath are what
    make it one -- so that is the index reported, which is what a section
    boundary means. Only dashes make an h2; ``=`` makes an h1 and is a
    different corruption, reported by ``_stray_h2`` rather than treated as a
    section here.
    """

    line = lines[index]
    match = _H2_RE.match(line)
    if match is not None:
        return True, line[match.end():].strip()
    if not line.strip() or _SETEXT_UNDERLINE_RE.match(line):
        return False, ""
    if index and lines[index - 1].strip():
        # Not the FIRST line of its paragraph, so it does not open anything.
        # A setext heading may span several lines -- ``Release\nnotes\n---``
        # is ONE h2 whose text is both lines (verified against markdown-it in
        # GitHub-flavoured mode) -- and reporting the boundary at the LAST line
        # put a fold between the two halves of a heading (agent-review HIGH on
        # #1604). A blank line ends the paragraph, which is what bounds this.
        return False, ""
    end = index
    while end + 1 < len(lines) and lines[end + 1].strip() and not _SETEXT_UNDERLINE_RE.match(
        lines[end + 1]
    ):
        end += 1
    underlined = end + 1 < len(lines) and _SETEXT_H2_UNDERLINE_RE.match(lines[end + 1])
    if not underlined:
        return False, ""
    return True, " ".join(lines[i].strip() for i in range(index, end + 1))


def _stray_h2(lines: list[str], allow_leading: bool) -> str | None:
    """The first surplus ``## `` heading in ``lines``, if any.

    A fragment that smuggles in a second level-2 heading creates a
    DUPLICATE audit section, and later collections target that malformed
    copy instead of the real one. Fenced code is skipped so an example
    heading in a fence stays an example.
    """
    allowed = 1 if allow_leading else 0
    for index, line in _outside_fences(lines):
        if not _ATX_H1_OR_H2_RE.match(line) and not _underlines_a_heading(lines, index):
            continue
        if allowed and _H2_RE.match(line):
            # The one permitted leading heading is a ``## `` one. An h1 is
            # never it, whatever position it sits in.
            allowed -= 1
            continue
        return line
    return None


def _underlines_a_heading(lines: list[str], index: int) -> bool:
    """True when ``lines[index]`` is a SETEXT underline, not a thematic break.

    The scanner was ATX-only, so a body ending ``Dropped during review`` /
    ``---`` passed --check and then rendered as a real ``<h2>`` -- a duplicate
    audit section that later collections target, with the fragment already
    deleted (agent-review HIGH on #1604).

    What separates the two is the line ABOVE: dashes after a paragraph line are
    an underline, dashes after a blank are a thematic break. Verified against
    markdown-it in GitHub-flavoured mode, which is what renders this document.
    A table is not affected -- its delimiter row carries pipes, so it does not
    match an underline in the first place.
    """

    if index == 0 or not _SETEXT_UNDERLINE_RE.match(lines[index]):
        return False
    return bool(lines[index - 1].strip())


def body_shape_reason(section: str, body: str) -> str | None:
    """Why ``body`` cannot be folded under ``section``; ``None`` when it can.

    The shape is validated rather than assumed: prose appended to one of
    the audit's markdown tables ends the table silently, and a ``tried``
    body that is not a ``### `` block would flatten the section nesting.
    """
    if section in TABLE_SECTIONS:
        return _table_body_reason(section, body)
    lines = body.splitlines()
    first = next((line for line in lines if line.strip()), "")
    prefix = SECTION_BODY_PREFIX[section]
    opening = _opening_line_reason(section, first, prefix)
    if opening is not None:
        return opening
    open_fence = unclosed_fence(lines)
    if open_fence is not None:
        return (
            f"a code fence opened with {open_fence!r} is never closed, so folding this "
            f"fragment would put every heading below it inside a code block and hide "
            f"that part of the audit; close the fence"
        )
    stray = _stray_h2(lines, allow_leading=prefix == "## ")
    if stray is not None:
        return (
            f"a '{section}' fragment must not add another '## ' heading — it would "
            "create a duplicate audit section that later collections target instead "
            f"of the real one; use '### ' for subsections. Got {stray!r}"
        )
    return None


def _closes_fence(marker: str, opener: str, info: str) -> bool:
    """Whether a fence line closes the block opened by ``opener``.

    A closing fence uses the SAME character, is at least as long, and
    carries no info string.
    """
    return marker[0] == opener[0] and len(marker) >= len(opener) and not info.strip()


def heading_names(heading: str, title: str) -> bool:
    """Whether a heading is THIS section rather than one that merely starts alike.

    Prefix matching exists so a dated heading resolves from its stable leading
    words. A bare startswith also accepted a LONGER word: with a "Dropped
    during reviewer notes" section above the canonical "Dropped during review"
    one, a table-row fragment was folded into the wrong table and its source
    file deleted (round-5 review). The title must therefore be the whole
    heading or end at a word boundary.

    Lives HERE, not in the folding module, because validation needs the same
    question the folding pass asks -- "does this heading name a real audit
    section?" -- and two spellings of that comparison is how a fragment gets
    accepted by one and mis-targeted by the other (round-15 review).
    """
    if heading == title:
        return True
    return heading.startswith(title) and not heading[len(title):][:1].isalnum()


def unclosed_fence(lines: list[str]) -> str | None:
    """The opener of a code fence that never closes, if there is one.

    An unterminated fence is not a stylistic problem: --check walked the body
    with the fence still open and simply ran out of lines, so nothing was
    reported, and --collect then inserted the fragment ahead of a later
    heading -- which the open fence swallowed. The section vanished from the
    rendered document, the source fragment was deleted, and the run reported
    success (round-15 review).
    """
    opener: str | None = None
    for line in lines:
        match = _FENCE_RE.match(line)
        if match is None:
            continue
        if opener is None:
            opener = match.group("marker")
        elif _closes_fence(match.group("marker"), opener, match.group("info")):
            opener = None
    return opener


def _outside_fences(lines: list[str]) -> Iterator[tuple[int, str]]:
    """Yield ``(index, line)`` for every line outside a fenced code block."""
    opener: str | None = None
    for index, line in enumerate(lines):
        match = _FENCE_RE.match(line)
        if opener is not None:
            if match is not None and _closes_fence(
                match.group("marker"), opener, match.group("info")
            ):
                opener = None
            continue
        if match is not None:
            opener = match.group("marker")
            continue
        yield index, line


def _opening_line_reason(section: str, first: str, prefix: str) -> str | None:
    """Why the first non-empty line cannot open this section; ``None`` when it can.

    Two rules, both about the same line. It must carry the prefix its section
    nests under -- and, for a section that opens with its OWN ``## `` heading,
    that heading must not name one the audit already has: such a fragment
    folded in as a SECOND section by that name, and the next collection
    targeted the copy (round-15 review).
    """

    if not first.startswith(prefix):
        anchor = SECTION_HEADINGS[section] or "the end of the document"
        return (
            f"a '{section}' fragment must open with a {prefix!r} heading so it nests "
            f"correctly under {anchor!r}; got {first!r}"
        )
    if prefix != "## ":
        return None
    title = first[first.index("## ") + len("## "):].strip()
    clash = next(
        (
            heading
            for heading in SECTION_HEADINGS.values()
            if heading and heading_names(title, heading)
        ),
        None,
    )
    if clash is None:
        return None
    return (
        f"a '{section}' fragment must not open with a heading that names the "
        f"audit's own {clash!r} section: folding it would create a SECOND "
        f"section by that name, and the next collection would target the copy. "
        f"Got {first.strip()!r}"
    )
