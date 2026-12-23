"""What a description SAYS, read from the HTML GitHub renders it to, never from its Markdown.

Whether a line is prose, an example or a quote is GitHub's own reading: fences, indented code, tabs, raw ``<pre>``
and comments are all settled by then. Only the text of paragraphs and list items is kept. Whatever else stands on a
line (code, struck text, a check box) leaves a mark on it, so "Fixes #12 `in part`" never reads as "Fixes #12". An
element not listed here is not prose: doubt keeps an issue open.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Final

#: What stands where something other than prose stood.
MARK: Final = "[not prose]"
_BLOCKS: Final = frozenset({"p", "ul", "ol", "li", "div"})
#: The blocks whose text is prose; text standing directly in another one (a bare ``<div>``) is not.
_PROSE: Final = frozenset({"p", "li"})
_INLINE: Final = frozenset({"a", "span", "strong", "b", "em", "i"})
#: Elements without an end tag that may stand among prose.
_VOID: Final = frozenset({"input", "img", "hr", "wbr"})
_BLANKS: Final = re.compile(r"[ \t\r\n]+")


class _Prose(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._open: list[str] = []  # the blocks that are open, the innermost last
        self._skipped, self._depth = "", 0  # the outermost element that is not prose, and how many of its name are open

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skipped:
            self._depth += tag == self._skipped
        elif tag == "br" or tag in _BLOCKS:
            self._open += [tag] if tag in _BLOCKS else []
            self.parts.append("\n")
        elif tag not in _INLINE:
            self.parts.append(MARK)
            if tag not in _VOID:
                self._skipped, self._depth = tag, 1

    def handle_endtag(self, tag: str) -> None:
        if self._skipped:
            self._depth -= tag == self._skipped
            if self._depth == 0:
                self._skipped = ""
        elif tag in _BLOCKS:
            while tag in self._open and self._open.pop() != tag:  # it also ends the blocks left open in it
                pass
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        prose = not self._skipped and self._open and self._open[-1] in _PROSE
        if prose:  # a line break of the page source is a blank: a real one is a `<br>`
            self.parts.append(_BLANKS.sub(" ", data))


def prose_lines(html: str) -> list[str]:
    """The lines of prose of a rendered description, the empty ones left out."""
    reader = _Prose()
    reader.feed(html)
    reader.close()
    return [line.strip(" ") for line in "".join(reader.parts).split("\n") if line.strip(" ")]
