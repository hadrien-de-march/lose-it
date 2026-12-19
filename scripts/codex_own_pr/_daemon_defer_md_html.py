# Source part of ``_daemon_orchestrate_defer``: HTML blocks, owned raw-text tags and paragraph state.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_md_containers import _item_interrupts_paragraph
    from codex_own_pr._daemon_defer_md_fences import _markdown_lines
    from codex_own_pr._daemon_defer_md_visible import _LIST_ITEM_LINE_RE, _CodeBlockStripper

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


# A raw HTML BLOCK, as CommonMark defines it (spec section "HTML blocks"): seven
# start conditions, each with its own end condition. GitHub renders the lines of
# such a block as raw HTML -- Markdown inside it is NOT processed, so a
# ``## Source MEDIUM findings`` written inside ``<div>`` ... ``</div>`` is
# literal text to the reader and no heading. Hiding ``<pre>``/``<code>`` only
# (round-10 and round-15 of hstack#1566) was a tag list, and the round-22 review
# named the next tag the list lacked. The spec is finite where a list is not:
# kinds 1-5 are opened by a fixed prefix, kind 6 by one of the block-level tag
# names below, and kind 7 by ANY other complete tag standing alone on its line.
# Nothing is left to enumerate.
#
# The cost asymmetry every remover in this file shares: a block recognised
# where GitHub would not recognise one hides real prose and costs a duplicate
# tracker; a block missed lets a stranger issue be overwritten. So kind 7 is
# honoured wherever it appears (the spec says it cannot interrupt a paragraph;
# this reader does not model paragraphs and takes the over-hiding side), and an
# unclosed block hides everything after it.
_HTML_BLOCK_KIND6_TAGS = frozenset((
    "address", "article", "aside", "base", "basefont", "blockquote", "body",
    "caption", "center", "col", "colgroup", "dd", "details", "dialog", "dir",
    "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form",
    "frame", "frameset", "h1", "h2", "h3", "h4", "h5", "h6", "head", "header", "hgroup",
    "hr", "html", "iframe", "legend", "li", "link", "main", "menu", "menuitem",
    "nav", "noframes", "ol", "optgroup", "option", "p", "param", "search",
    "section", "source", "summary", "table", "tbody", "td", "tfoot", "th", "thead",
    "title", "tr", "track", "ul",
))
# The UNION of GFM's type-6 list (``source``, what GitHub renders -- the list
# operator_signoff verified against the renderer) and CommonMark 0.31's
# (``search``, which replaced it): hiding is the safe direction, and a tag in
# either spec is a block to some renderer. Omitting ``source`` let a multiline
# ``<source ...>`` opener hide the tracker shape (round-35 review of
# hstack#1566); a test pins every name in operator_signoff's list.
# Kind 1 here covers script/style/textarea ONLY. ``<pre>`` (and the inline
# ``<code>``) stay with the nesting-aware parser below: the spec ends a kind-1
# block at the FIRST closing tag, but the rendered DOM NESTS, and the round-13
# case -- ``<pre>outer<pre>inner</pre>`` followed by a heading and ``</pre>`` --
# really shows that heading as code. The counter models the DOM; the spec
# boundary would under-hide it.
_HTML_BLOCK_KIND1_START_RE = re.compile(r"<(?P<tag>pre|script|style|textarea)(?=[ \t>]|$)", re.IGNORECASE)
_HTML_BLOCK_KIND4_START_RE = re.compile(r"<![A-Za-z]")
_HTML_BLOCK_TAG_NAME_RE = re.compile(r"</?([A-Za-z][A-Za-z0-9-]*)(?=[ \t/>]|$)")
# A COMPLETE open tag (name, attributes, optional /) or closing tag, alone on
# the line but for trailing blanks: the spec's kind-7 start condition.
_HTML_BLOCK_KIND7_RE = re.compile(
    r"^(?:<[A-Za-z][A-Za-z0-9-]*"
    r"(?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*(?:[ \t]*=[ \t]*(?:[^ \t\"'=<>`]+|'[^']*'|\"[^\"]*\"))?)*"
    r"[ \t]*/?>|</[A-Za-z][A-Za-z0-9-]*[ \t]*>)[ \t]*$"
)


def _html_block_end_condition(
    line: str, *, paragraph_open: bool = False
) -> tuple[Callable[[str], bool], bool] | None:
    """The end condition of the HTML block ``line`` opens, or None.

    ``paragraph_open`` says whether the line CONTINUES a paragraph: kinds 1-6
    interrupt one, kind 7 cannot (CommonMark 4.6) -- ``Preamble`` + a custom
    tag alone on the next line + a heading renders the heading (measured with
    the /markdown API, 2026-08-21), and reading the tag as a block hid a real
    tracker's heading and filed a duplicate beside it (round-49 review of
    hstack#1566).

    Returns ``(ends, inclusive)``: ``ends`` is a predicate over a line, true on
    the line that ends the block; ``inclusive`` says whether that ending line
    belongs to the block (kinds 1-5: yes, the closing delimiter is on it) or is
    the blank line AFTER it (kinds 6-7: no). Up to three leading spaces are
    allowed by the spec; four would be an indented code block, which the
    line-anchored field patterns never match anyway.
    """
    indent = len(line) - len(line.lstrip(" "))
    if indent > 3:
        return None
    rest = line[indent:]
    kind1 = _HTML_BLOCK_KIND1_START_RE.match(rest)
    if kind1 is not None:
        # The block ends at the closing tag of the tag that OPENED it -- the
        # spec end condition is per tag, and a single any-of-three pattern let
        # ``<script>`` ... ``</style>`` expose the rest of the script block
        # early (round-25 review of hstack#1566).
        closer = re.compile(r"</" + re.escape(kind1.group("tag")) + r">", re.IGNORECASE)
        return (lambda candidate: bool(closer.search(candidate))), True
    if rest.startswith("<!--"):
        return (lambda candidate: "-->" in candidate), True
    if rest.startswith("<?"):
        return (lambda candidate: "?>" in candidate), True
    if rest.startswith("<![CDATA["):
        return (lambda candidate: "]]>" in candidate), True
    if _HTML_BLOCK_KIND4_START_RE.match(rest):
        return (lambda candidate: ">" in candidate), True
    named = _HTML_BLOCK_TAG_NAME_RE.match(rest)
    if named is not None and named.group(1).lower() in _HTML_BLOCK_KIND6_TAGS:
        return (lambda candidate: not candidate.strip()), False
    # A CLOSING owned tag is left to the pairing below (paired: the nesting
    # parser's; stray: a kind-7 opener). Every other complete tag alone on
    # its line opens a kind-7 block, the open ``<code>`` included: GitHub
    # renders the lines after it as raw text up to the blank line, the
    # ``</code>`` and a heading among them (measured with the /markdown API,
    # 2026-08-21: round-38 review of hstack#1566 for ``<code/>``, round-44
    # for ``<code>``). ``<pre>`` is kind 1 above and ends at its closer.
    if paragraph_open:
        return None
    if named is not None and _HTML_BLOCK_KIND7_RE.match(rest) and not _owned_tag(rest, named.group(1)):
        return (lambda candidate: not candidate.strip()), False
    return None


_OWNED_OPEN_TAGS = frozenset(("pre", "code", "script", "style", "textarea"))
_OWNED_TAG_RE = re.compile(
    r"<(?P<close>/?)(?P<name>pre|code|script|style|textarea)(?:[ \t\n][^<>]*?)?(?P<self>/?)>", re.IGNORECASE
)
_BARE_CLOSING_OWNED_RE = re.compile(r"^ {0,3}</(?P<name>pre|code|script|style|textarea)[ \t]*>[ \t]*$", re.IGNORECASE)


class _OwnedTagPairing:
    # How many open owned tags of each name are pending on the lines walked so
    # far, so a closing tag alone on a line can be told PAIRED (left to the
    # nesting parser) from STRAY (a kind-7 block opener).
    def __init__(self) -> None:
        self.pending: dict[str, int] = {}
        self.in_comment = False

    def outside_comments(self, line: str) -> str:
        # A tag inside an HTML comment opens and closes nothing -- the inline
        # parser ignores it too -- and a comment may run on across lines
        # (round-40 review of hstack#1566).
        out: list[str] = []
        cursor = 0
        while True:
            if self.in_comment:
                end = line.find("-->", cursor)
                if end < 0:
                    return "".join(out)
                self.in_comment, cursor = False, end + 3
            start = line.find("<!--", cursor)
            if start < 0:
                out.append(line[cursor:])
                return "".join(out)
            out.append(line[cursor:start])
            self.in_comment, cursor = True, start + 4

    def note(self, line: str, *, paragraph_open: bool = False) -> None:
        visible = self.outside_comments(line)
        if paragraph_open:
            # A tag on a line that CONTINUES a paragraph is inline content: kind 7
            # cannot interrupt a paragraph, so it opens no block and pairs with
            # nothing. ``Preamble`` then ``<code>`` then a bare ``</code>`` still
            # starts the block at the CLOSER, which makes the heading after it
            # literal (measured 2026-08-21; round-76 review of hstack#1566). The
            # comment state above is still updated, because a comment opened here
            # runs on into later lines.
            return
        if _OWNED_TAG_RE.fullmatch(visible.strip()) is None:
            # Only a tag ALONE on its line takes part in the BLOCK grammar. An
            # inline opener never pairs with a block-level closer: GitHub reads
            # ``\\\\<code>`` -- an escaped backslash then a real tag -- as a
            # paragraph, and still starts a type-7 block at the later bare
            # ``</code>`` (measured 2026-08-21; round-73 review of hstack#1566).
            return
        for tag in _OWNED_TAG_RE.finditer(visible):
            if tag.group("self"):
                continue
            name = tag.group("name").lower()
            delta = -1 if tag.group("close") else 1
            self.pending[name] = max(0, self.pending.get(name, 0) + delta)

    def stray_closer(self, line: str) -> bool:
        if self.in_comment:
            return False
        bare = _BARE_CLOSING_OWNED_RE.match(line)
        return bare is not None and self.pending.get(bare.group("name").lower(), 0) == 0


def _owned_tag(rest: str, name: str) -> bool:
    """Whether ``rest`` is a CLOSING owned tag, which the pairing reads (an open or self-closing one opens a block)."""
    return name.lower() in _OWNED_OPEN_TAGS and rest.startswith("</")


def _outside_html_blocks(body: str) -> str:
    """``body`` with every raw HTML block removed, per the CommonMark spec.

    Applied AFTER fences (a block opener inside a fence is literal text) and
    BEFORE the inline parser (what remains is inline raw HTML, which the parser
    strips span by span). Each removed block leaves one EMPTY line behind, so
    the text on either side of it cannot fuse into a line neither side held.
    """
    lines = _markdown_lines(body)
    kept: list[str] = []
    pairing = _OwnedTagPairing()
    paragraph = _ParagraphState()
    index = 0
    while index < len(lines):
        condition = _html_block_end_condition(lines[index], paragraph_open=paragraph.open)
        if condition is None and not paragraph.open and pairing.stray_closer(lines[index]):
            # A closing owned tag alone on its line with NO open tag pending
            # pairs with nothing: CommonMark starts a kind-7 block there and
            # GitHub renders the lines up to the blank one as raw text (measured
            # 2026-08-21; round-39 review of hstack#1566). A paired closer stays
            # with the nesting parser that pairs it.
            condition = (lambda candidate: not candidate.strip()), False
        if condition is None:
            pairing.note(lines[index], paragraph_open=paragraph.open)
            kept.append(lines[index])
            paragraph.note(lines[index])
            index += 1
            continue
        ends, inclusive = condition
        cursor = index if inclusive else index + 1
        while cursor < len(lines) and not ends(lines[cursor]):
            cursor += 1
        # An unclosed block runs to the end of the body: the safe direction.
        end = cursor + 1 if inclusive else cursor
        kept.append(_unclosed_owned_openers(lines[index:end]))
        paragraph.block_removed()
        index = end
    return "\n".join(kept)


# A line that is NOT paragraph text for the kind-7 rule: blank, indented code,
# an ATX heading, a blockquote, a list item or a thematic break -- after each
# of these GitHub starts a kind-7 block on the next line (measured 2026-08-21).
# A bare ``-`` or ``1.`` is an EMPTY list item and closes the paragraph the
# same way (measured; round-51 review of hstack#1566).
_NOT_PARAGRAPH_TEXT_RE = re.compile(
    r"^(?:[ \t]*$| {4,}|\t| {0,3}(?:#{1,6}(?:[ \t]|$)|>|[-*+](?:[ \t]|$)|\d{1,9}[.)](?:[ \t]|$)"
    r"|(?:-[ \t]*){3,}$|(?:\*[ \t]*){3,}$|(?:_[ \t]*){3,}$))"
)


def _paragraph_text_line(line: str) -> bool:
    """Whether ``line`` leaves a paragraph open for the next line to continue (kind 7 cannot interrupt it)."""
    return _NOT_PARAGRAPH_TEXT_RE.match(line) is None


# A Setext level-1 underline: it CLOSES the paragraph above it as a heading,
# and a kind-7 tag on the next line starts a block; alone, with no paragraph
# open, the same line IS a paragraph (both measured 2026-08-21; round-50
# review of hstack#1566). The level-2 underline is a thematic-break shape and
# already not paragraph text.
_SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}[=-]+[ \t]*$")
# An EMPTY list marker cannot interrupt an open paragraph: ``Preamble`` then
# ``1.`` (or ``*``/``+``) is one paragraph and the line after it is still in it
# (measured 2026-08-21; round-68 review of hstack#1566). With NO paragraph open
# the same line opens an empty list item, which the interrupter grammar already
# says. ``-`` is NOT here: alone under a paragraph it is a Setext underline
# (measured), which closes the paragraph as a heading.
_EMPTY_LIST_MARKER_RE = re.compile(r"^ {0,3}(?:[*+]|\d{1,9}[.)])[ \t]*$")
# A GFM table delimiter row under a paragraph line turns that paragraph into a
# table; the rows absorb following non-blank lines, but a kind-7 tag after a
# row starts a block all the same (measured 2026-08-21).
# The PIPE is required: a bare ``---`` under a paragraph line is a SETEXT
# underline, not a one-column table (measured 2026-08-21), and reading it as a
# table swallowed the following line as a row.
_TABLE_DELIMITER_ROW_RE = re.compile(
    r"^ {0,3}(?=[^|\r\n]*\|)\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$"
)


class _ParagraphState:
    # Whether a paragraph is open for the kind-7 rule, read line by line on
    # the lines the HTML-block walk keeps.
    def __init__(self) -> None:
        self.open = False
        self.in_table = False

    def block_removed(self) -> None:
        self.open, self.in_table = False, False

    def note(self, line: str) -> None:
        if self.in_table and line.strip():
            return
        item = _LIST_ITEM_LINE_RE.match(line)
        if self.open and item is not None and not _item_interrupts_paragraph(item):
            return
        if self.open and _TABLE_DELIMITER_ROW_RE.match(line):
            self.open, self.in_table = False, True
            return
        if self.open and _SETEXT_UNDERLINE_RE.match(line):
            self.open = False
            return
        if self.open and _EMPTY_LIST_MARKER_RE.match(line):
            return
        self.in_table = False
        self.open = _paragraph_text_line(line)


def _unclosed_owned_openers(block: list[str]) -> str:
    """The ``<pre>``/``<code>`` tags a removed raw block leaves unbalanced, one tag each, for the nesting parser.

    A raw HTML block passes through to the DOM verbatim, so an opener it does
    not close keeps rendering what FOLLOWS the block as code: ``<pre>``,
    ``outer``, ``<pre>inner</pre>`` is one kind-1 block (it ends at the first
    closer line) and GitHub shows the heading after it inside the outer
    ``<pre>`` (measured 2026-08-21; the round-13 nesting case). The block is
    gone from the text, so its net openers stand in for it on the line it
    leaves behind, and the nesting parser hides the rest as it does for any
    unclosed opener. A block that CLOSES more than it opens -- a stray
    ``</pre>`` line after such an opener -- leaves its net closers the same
    way, so the parser sees the DOM close too. A balanced block leaves the
    empty line.
    """
    # Counted over the block's JOINED text: an open tag may span lines --
    # ``<pre``, newline, ``class="x">`` is one tag, and the kind-1 block it
    # starts ends at the first closer line, leaving the outer ``<pre>`` open
    # in the DOM (measured 2026-08-21; round-51 review of hstack#1566) -- so
    # a line-by-line count missed it and exposed the heading after the block.
    text = _HTML_COMMENT_RE.sub(" ", "\n".join(block))
    pending: dict[str, int] = {}
    for tag in _OWNED_TAG_RE.finditer(text):
        name = tag.group("name").lower()
        if tag.group("self") or name not in _CodeBlockStripper._HIDDEN:
            continue
        delta = -1 if tag.group("close") else 1
        pending[name] = pending.get(name, 0) + delta
    return "".join(
        f"<{name}>" * count if count > 0 else f"</{name}>" * -count for name, count in sorted(pending.items())
    )


# An HTML comment. GitHub renders NOTHING of it, so every byte between the
# delimiters is invisible to a reader -- and text a reader cannot see must not
# be able to make an issue claim to be a tracker. The closing delimiter is
# OPTIONAL in this pattern, so a stray opener hides everything after it. That
# is the SAFE direction, exactly as for an unclosed fence: the issue is simply
# not adopted, which costs a duplicate tracker rather than destroying writing
# that belongs to someone else (hstack#1566 review HIGH, round 2).
_HTML_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
