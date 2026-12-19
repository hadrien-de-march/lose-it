# Source part of ``_daemon_orchestrate_defer``: the text GitHub renders visibly -- what the identity fields
# are read from.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_md_containers import _outside_lazy_continuation_lines
    from codex_own_pr._daemon_defer_md_fences import (
        _defang_escaped_tags,
        _defang_tags_in_code_spans,
        _outside_code_fences,
    )
    from codex_own_pr._daemon_defer_md_html import _HTML_COMMENT_RE, _outside_html_blocks
    from codex_own_pr._daemon_defer_md_spans import (
        _outside_display_math,
        _outside_multiline_code_spans,
        _outside_setext_headings,
    )
    from codex_own_pr._daemon_defer_signoff import _SIGNOFF_PARAGRAPH_INTERRUPT_BODY

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


# A raw HTML pre/code block. GitHub renders its CONTENTS as code, exactly like a
# fenced block: a ``## Source MEDIUM findings`` inside one is a demonstration of
# the tracker shape, not a claim to be one. The Markdown fence stripper does not
# see it because it is not a fence, so an issue could show the heading as code
# and still satisfy the heading clause (round-10 review HIGH). Unclosed opener
# hides the rest, the same safe direction as the fence and the comment: the
# issue is simply not adopted.
class _CodeBlockStripper(HTMLParser):
    """Drop the text inside raw ``<pre>``/``<code>`` blocks, nesting included.

    A regex cannot do this. Non-greedy stopped at the FIRST closing tag, so a
    nested block left the remainder of the outer one readable and a heading
    sitting there was taken as a declaration although GitHub still renders it as
    code (round-13 review of hstack#1566). Greedy is worse, not better: with the
    unclosed-opener fallback it matches to end of body, so one code sample would
    strip everything after it and no tracker with an example would ever be
    adopted again.

    Balanced nesting wants a counter, which is what this is -- the same
    ``pre_depth`` shape the pre-push escalation reader already uses. An UNCLOSED
    opener therefore hides everything after it, which is the safe direction:
    text wrongly removed means the issue is not adopted, costing a duplicate
    tracker, while text wrongly KEPT makes a stranger issue look like our
    tracker and gets it overwritten.

    This parser sees INLINE raw HTML only: whole raw-HTML BLOCKS -- ``<div>``,
    ``<details>``, any tag alone on its line -- are removed before it runs by
    ``_outside_html_blocks``, per the CommonMark spec rather than per a tag
    list, which is what closes the question the PR thread escalated.
    """

    _HIDDEN = frozenset(("pre", "code"))

    def __init__(self) -> None:
        # convert_charrefs=FALSE. Decoding turned ``&#35;&#35;`` into ``##`` and
        # ``&#42;&#42;Source SHA:&#42;&#42;`` into the canonical field, so an
        # unrelated issue was adopted and overwritten on markers it never
        # contained -- GitHub renders those entities as literal demonstration
        # text, and a reader that decodes them is inventing structure the
        # author did not write (round-15 review of hstack#1566).
        #
        # With decoding off, entities arrive as their own callbacks and are
        # dropped like any other markup, each leaving a boundary so the text
        # around them cannot fuse either.
        super().__init__(convert_charrefs=False)
        # PER TAG. One shared counter let a stray ``</code>`` close a ``<pre>``:
        # in ``<pre>example</code>\n## heading\n</pre>`` the mismatched closer
        # dropped the depth to zero and exposed a heading that GitHub still
        # renders inside the ``<pre>`` (round-15 review of hstack#1566). A
        # closer only ever ends a block of its OWN name.
        self.depths: dict[str, int] = {tag: 0 for tag in self._HIDDEN}
        self.kept: list[str] = []

    @property
    def hidden(self) -> bool:
        """Whether any code block is currently open."""
        return any(self.depths.values())

    # EVERY boundary emits a separator, not just the hidden ones. This reader
    # keeps only character data, so any dropped markup joined the text on
    # either side of it -- and joined text can spell a marker neither side
    # contained. ``**Source <code>x</code>SHA:**`` became the canonical
    # ``**Source SHA:**``, so an unrelated issue satisfied the Source-SHA
    # clause and had its body overwritten: the sanitizer manufacturing the
    # evidence it exists to check (round-14 review of hstack#1566).
    #
    # A separator per boundary rather than per HIDDEN boundary, because the
    # same fusion happens across ``<b></b>`` or a comment, which are dropped
    # by this parser just as silently. Text an author separated with markup
    # was never contiguous, and this reader must not make it so.
    def _boundary(self) -> None:
        if not self.hidden:
            # A SPACE: it separates the sides and starts no line. The newline
            # this used to emit manufactured line starts, and the field
            # patterns are line-anchored (round-23 review of hstack#1566).
            self.kept.append(" ")

    def handle_starttag(self, tag: str, attrs: object) -> None:
        name = tag.lower()
        self._boundary()
        if name in self._HIDDEN:
            self.depths[name] += 1

    def handle_startendtag(self, tag: str, attrs: object) -> None:
        self._boundary()

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in self._HIDDEN and self.depths[name]:
            self.depths[name] -= 1
        self._boundary()

    def handle_comment(self, data: str) -> None:
        # A comment renders as NOTHING, so its text stays out -- but the gap it
        # leaves is still a boundary.
        self._boundary()

    def handle_decl(self, decl: str) -> None:
        self._boundary()

    def handle_pi(self, data: str) -> None:
        self._boundary()

    def unknown_decl(self, data: str) -> None:
        # ``<![CDATA[...]]>`` arrives here, the one callback this class did
        # not cover, so the section vanished WITHOUT a boundary and the text
        # on either side fused into a field the author never wrote
        # (round-26 review HIGH on hstack#1566).
        self._boundary()

    def handle_entityref(self, name: str) -> None:
        # An entity is NOT the character it names, for structure purposes: GitHub
        # renders ``&#35;`` as a literal ``#`` in the output, which never opens a
        # heading in the source.
        self._boundary()

    def handle_charref(self, name: str) -> None:
        self._boundary()

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.kept.append(data)


def _without_html_code_blocks(body: str) -> str:
    """``body`` with every raw code block removed, nesting counted."""
    stripper = _CodeBlockStripper()
    stripper.feed(body)
    stripper.close()
    return "".join(stripper.kept)


def _visible_identity_text(body: str) -> str:
    """``body`` reduced to the text a READER of the rendered issue can see.

    The identity predicate adopts an issue -- and the caller then OVERWRITES
    its body -- so the evidence it reads has to be evidence the author actually
    published. Two constructs hide text from a reader while leaving it in the
    raw Markdown: a fenced code block, which renders as a DEMONSTRATION rather
    than a declaration, and an HTML comment, which renders as nothing at all. A
    ``codex:fix`` bug report carrying ``## Source MEDIUM findings`` and this
    deferral Source SHA inside an HTML comment satisfied every clause and was
    body-overwritten (hstack#1566 review HIGH, round 2).

    A DENYLIST of hiding constructs, never an allowlist of prose-looking lines:
    an allowlist silently adopts whatever construct it forgot to enumerate,
    while a denylist that over-strips merely fails to adopt, costing one
    duplicate tracker.

    A raw ``<pre>`` or ``<code>`` block is a THIRD such construct, and the one
    round 10 found: GitHub renders its contents as code just as a fence does, so
    a heading inside one is a demonstration, but the fence stripper cannot see
    it because it is not a fence.

    A raw HTML BLOCK -- ``<div>``, ``<details>``, a custom tag alone on its line,
    every form the CommonMark spec defines -- is a FOURTH such construct, and
    the one round 22 found: Markdown inside a block is not processed, so a
    heading written there is literal text to the reader. ``_outside_html_blocks``
    removes them by the spec's seven start conditions, so there is no next tag
    for a review to name.

    Fences are stripped FIRST. Inside a fenced block an HTML comment is
    literal text, not a comment, so removing comments first let an opener in a
    fenced EXAMPLE swallow the closing fence and the real prose below it. Both
    orders fail safe -- the cost is a duplicate tracker either way -- but this
    one matches how the issue actually renders.
    """
    # Each remover leaves a boundary behind, never an empty string, so deleting a
    # span cannot JOIN the text on either side of it into a marker neither side
    # held (round-14 review of hstack#1566). The boundary is a SPACE, not a
    # newline: a newline manufactures a LINE START, and the field patterns are
    # line-anchored -- ``<span>## Source MEDIUM findings</span>``, which GitHub
    # shows as literal text inside a paragraph, became a heading to the
    # predicate the moment the tags were replaced by newlines. A space keeps the
    # sides apart and invents no structure (round-23 review of hstack#1566).
    defanged = _defang_escaped_tags(_defang_tags_in_code_spans(_outside_code_fences(body)))
    blocks = _outside_html_blocks(defanged)
    inline = _HTML_COMMENT_RE.sub(" ", _without_html_code_blocks(blocks))
    spans = _outside_multiline_code_spans(_outside_lazy_continuation_lines(inline))
    return _outside_display_math(_outside_setext_headings(spans))


# A code span that crosses a line ending hides every line inside it from a
# reader the way a fence does; one that stays on its line leaves the line
# visibly marked by its backticks and is kept (the canonical ``**Source SHA:**``
# field carries its value in one). CommonMark parses block structure FIRST, so
# a span never crosses a blank line or a line that starts a block: that is why
# a heading line cannot be hidden this way -- GitHub renders ``\`a`` + newline +
# ``## Source MEDIUM findings`` + newline + ``b\``` as the h2 (measured with the
# /markdown API, 2026-08-21) -- while a ``**Source SHA:**`` line can (round-30
# review of hstack#1566). The interrupter grammar is operator_signoff's, the one
# verified against GitHub's renderer there; it is imported, not copied.
_PARAGRAPH_INTERRUPT_RE = re.compile(r" {0,3}(?:" + _SIGNOFF_PARAGRAPH_INTERRUPT_BODY + r")")
_BACKTICK_RUN_RE = re.compile(r"`+")


# Container lines that open a paragraph lazy lines continue: a ``>`` with
# content, or a list item (bullet or ordered) with content.
_LIST_ITEM_LINE_RE = re.compile(r"^(?P<indent> {0,3})(?P<marker>[-+*]|\d{1,9}[.)])(?P<gap>[ \t]+)(?P<item>\S.*)$")
_BLOCKQUOTE_LINE_RE = re.compile(r"^ {0,3}>(?P<quote>.*)$")
