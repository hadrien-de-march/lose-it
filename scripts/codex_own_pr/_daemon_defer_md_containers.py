# Source part of ``_daemon_orchestrate_defer``: list items, block quotes and lazy continuation lines.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_md_fences import _fence_opener, _markdown_lines
    from codex_own_pr._daemon_defer_md_html import _EMPTY_LIST_MARKER_RE, _TABLE_DELIMITER_ROW_RE, _paragraph_text_line
    from codex_own_pr._daemon_defer_md_visible import _BLOCKQUOTE_LINE_RE, _LIST_ITEM_LINE_RE, _PARAGRAPH_INTERRUPT_RE

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


def _container_opens_paragraph(content: str) -> bool:
    """Whether a list item or blockquote whose first line holds ``content`` opens a paragraph to continue.

    ``- # Metadata`` and ``> # Metadata`` open a heading, ``- ```` `` and
    ``> ```` `` a fence, ``- ---`` a thematic break, ``>     code`` indented
    code: an unindented line after each of those is a NEW paragraph outside
    the container, not a lazy continuation (measured 2026-08-21; round-54 and
    round-56 reviews of hstack#1566 -- the field after a heading item, then
    after a heading quote, was blanked as a continuation and the tracker
    missed). ``- > quote``, ``> - item`` and ``> > inner`` open a paragraph the
    next line DOES continue (measured), as does prose.
    """
    # A nested container is judged by ITS content, all the way down: ``> > #
    # Metadata`` is a heading two quotes deep and the unindented line after
    # it is outside (measured 2026-08-21; round-57 review of hstack#1566).
    quote = _BLOCKQUOTE_LINE_RE.match(content)
    if quote is not None:
        return _container_opens_paragraph(_quote_content(quote))
    item = _LIST_ITEM_LINE_RE.match(content)
    if item is not None:
        return _container_opens_paragraph(_item_content(item))
    return _paragraph_text_line(content) and _fence_opener(content) is None


def _item_interrupts_paragraph(item: re.Match[str]) -> bool:
    """Whether this list-item line can INTERRUPT an open paragraph: a bullet, or an ordered item starting at 1.

    GFM lets only an ordered list that starts at 1 interrupt a paragraph, so
    ``Example:`` + ``2. # copied heading`` + a field is ONE paragraph and the
    field is not standalone (measured 2026-08-21; round-59 review of
    hstack#1566 -- the item was read as a block and the field exposed).
    """
    marker = item.group("marker")
    if marker in "-+*":
        return True
    return int(marker[:-1]) == 1


def _quote_content(quote: re.Match[str]) -> str:
    """The content of a blockquote line: the ``>`` consumes ONE optional space (or one column of a tab) after it.

    ``>`` + four spaces + text is a paragraph (three spaces remain), ``>`` +
    five spaces + text is indented code (four remain) -- measured 2026-08-21;
    round-58 review of hstack#1566: passing the raw padding through read the
    four-space paragraph as code and left the field after it standing.
    """
    rest = quote.group("quote")
    if rest.startswith(" "):
        return rest[1:]
    if rest.startswith("\t"):
        # The ``>`` sits at column 0, so the tab after it advances to the stop
        # at column 4 and leaves three columns of content indent.
        return _expand_tabs(rest, 1)[1:]
    return rest


def _item_content(item: re.Match[str]) -> str:
    """The content of a list item line: five or more spaces after the marker = one separator + indented code.

    ``-`` + five spaces + text is a code block inside the item and the next
    unindented line is outside it; ``-`` + four spaces + text is a paragraph
    (measured 2026-08-21; round-58 review of hstack#1566).
    """
    gap = _item_gap_columns(item)
    text = item.group("item")
    return text if gap <= 4 else " " * (gap - 1) + text


def _item_content_offset(item: re.Match[str]) -> int:
    # CommonMark: the content of a list item starts after the marker and one to
    # four spaces; five or more mean one space (the rest is code in the item).
    gap = _item_gap_columns(item)
    return len(item.group("indent")) + len(item.group("marker")) + (gap if gap <= 4 else 1)


def _item_gap_columns(item: re.Match[str]) -> int:
    """The columns between a list marker and its content, tabs taken to the next stop from the marker's end."""
    marker_end = len(item.group("indent")) + len(item.group("marker"))
    return len(_expand_tabs(item.group("gap"), marker_end))


# CommonMark counts a tab as advancing to the next FOUR-COLUMN TAB STOP, not as
# four columns: in ``- <space><tab>text`` the gap is three columns, so the item
# holds a paragraph and the line after it is its lazy continuation -- expanding
# the tab to four made the gap five, read the content as indented code and
# exposed the field (measured 2026-08-21; round-66 review of hstack#1566).
_TAB_STOP = 4


def _expand_tabs(text: str, start: int = 0) -> str:
    """``text`` with each tab expanded to the next four-column tab stop, counting from column ``start``."""
    out: list[str] = []
    column = start
    for char in text:
        if char == "\t":
            width = _TAB_STOP - (column % _TAB_STOP)
            out.append(" " * width)
            column += width
            continue
        out.append(char)
        column += 1
    return "".join(out)


def _dedented(line: str, columns: int) -> str:
    """``line`` with up to ``columns`` leading columns removed (tabs expanded), for judging a container's content."""
    expanded = _expand_tabs(line)
    indent = len(expanded) - len(expanded.lstrip(" "))
    return expanded[min(columns, indent):]


def _leading_columns(line: str) -> int:
    expanded = _expand_tabs(line)
    return len(expanded) - len(expanded.lstrip(" "))


class _ContainerWalk:
    # The paragraph state of the lazy-continuation walk: which container
    # paragraph is open (blockquote, list item, ordinary prose), the content
    # offset of an open list item, and whether the previous line was blank.
    def __init__(self) -> None:
        self.paragraph_open = False
        self.prose_open = False
        self.item_offset = -1
        self.after_blank = False
        self.in_table = False

    def _container_line(self, bare: str) -> bool | None:
        # A list-item, blockquote or blank line, judged: the walk's answer for
        # it, or None when ``bare`` is none of the three.
        item = _LIST_ITEM_LINE_RE.match(bare)
        if item is not None:
            if (self.paragraph_open or self.prose_open) and not _item_interrupts_paragraph(item):
                # An ordered item not starting at 1 cannot interrupt a paragraph:
                # the line is a lazy continuation (measured; round-59 review).
                return True
            self.paragraph_open = _container_opens_paragraph(_item_content(item))
            self.item_offset = _item_content_offset(item)
            self.after_blank, self.prose_open, self.in_table = False, False, False
            return False
        quote = _BLOCKQUOTE_LINE_RE.match(bare)
        if quote is not None:
            self.paragraph_open = _container_opens_paragraph(_quote_content(quote))
            self.item_offset, self.after_blank, self.prose_open = -1, False, False
            self.in_table = False
            return False
        if not bare.strip():
            self.paragraph_open, self.after_blank, self.prose_open = False, self.item_offset >= 0, False
            self.in_table = False
            return False
        return None

    def _resumes_the_item(self, bare: str) -> bool:
        # The line after a blank INSIDE a list item: True when it stays in the
        # item (the block its dedented content opens decides -- prose resumes
        # the paragraph, a heading or a fence opens a block whose next
        # unindented line is OUTSIDE, measured 2026-08-21, round-63 review of
        # hstack#1566). Otherwise the item is closed and the line is judged as
        # an ORDINARY one by the caller, so ``- item`` + blank +
        # ``Example metadata:`` opens a prose paragraph whose next line is a
        # continuation (round-41 review of hstack#1566).
        self.after_blank = False
        if _leading_columns(bare) >= self.item_offset:
            self.paragraph_open = _container_opens_paragraph(_dedented(bare, self.item_offset))
            self.prose_open = False
            return True
        self.paragraph_open, self.item_offset = False, -1
        return False

    def continues(self, bare: str) -> bool:
        # True when ``bare`` is a LAZY continuation of an open paragraph.
        if self.in_table and bare.strip():
            # A GFM table absorbs a following ordinary line as a ROW, so a
            # ``**Source SHA:**`` line under a delimiter row is a cell, not this
            # deferral's field (measured 2026-08-21; round-67 review of
            # hstack#1566 -- it was left standing as a field). A BLOCK START
            # breaks the table instead (GFM: the table ends at a blank line or
            # the beginning of another block-level structure -- a heading after
            # a header-only table renders as a heading, measured round 42).
            if _PARAGRAPH_INTERRUPT_RE.match(bare) is None:
                return True
            self.in_table = False
        container = self._container_line(bare)
        if container is not None:
            return container
        if self.after_blank and self._resumes_the_item(bare):
            return False
        if (self.paragraph_open or self.prose_open) and _EMPTY_LIST_MARKER_RE.match(bare):
            return True
        if _PARAGRAPH_INTERRUPT_RE.match(bare):
            if (self.paragraph_open or self.prose_open) and _TABLE_DELIMITER_ROW_RE.match(bare):
                self.in_table = True
            self.paragraph_open, self.item_offset, self.prose_open = False, -1, False
            return False
        if self.paragraph_open or self.prose_open:
            return True
        # A plain line opens an ordinary paragraph; the lines after it are its
        # continuation until a blank line or a block start. An INDENTED CODE
        # line opens none: the unindented line after it is a new paragraph,
        # not a continuation (measured 2026-08-21; round-55 review of
        # hstack#1566 -- a field after a code sample was erased as one and the
        # tracker duplicated).
        self.prose_open = _paragraph_text_line(bare)
        return False


def _outside_lazy_continuation_lines(text: str) -> str:
    """``text`` with every LAZY container continuation line replaced by a space.

    A paragraph opened inside a container -- a ``>`` line, or a list item with
    content -- continues on the next line even without the marker, so
    ``> copied stamp`` or ``- copied stamp`` + newline + ``**Source SHA:** ...``
    renders the field INSIDE the quote or the item while the raw line stands
    at column zero and matched the line-anchored field regex (round-33 and
    round-34 reviews of hstack#1566). The paragraph ends at a blank line, at an
    empty ``>`` line, or at a block interrupter -- operator_signoff's grammar
    again, so a heading after a quote or an item stays the heading GitHub
    renders. An ORDINARY paragraph continues the same way: a non-blank line
    after a plain prose line is part of that paragraph, so ``Example
    metadata:`` + newline + ``**Source SHA:** ...`` renders the stamp inside
    the prose (round-37 review of hstack#1566) -- the canonical fields each
    stand as their own paragraph, after a blank line or a heading. A list
    ITEM survives a blank line when the next paragraph is
    indented to its content offset (``- second`` + blank + two-space-indented
    paragraph, whose unindented next line is again inside the item; one
    space, or none, is outside -- GitHub rendering measured with the
    /markdown API, 2026-08-21; round-36 review of hstack#1566). Marker lines
    and indented lines are left alone: they are already off the line start the
    field regexes anchor to.
    """
    walk = _ContainerWalk()
    out: list[str] = []
    for line in _markdown_lines(text, keepends=True):
        bare = line.rstrip("\r\n")
        out.append(" " + line[len(bare):] if walk.continues(bare) else line)
    return "".join(out)
