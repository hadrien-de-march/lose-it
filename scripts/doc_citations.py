"""Find the repo-relative documentation citations a governance file makes, and which of them dangle (hstack#4331).

The pure half of ``check_doc_citations.py``: text in, citations out, no git. Port of lose-it's
"Dangling documentation references" rule (#7114): a rule whose cited authority does not exist is unenforceable,
because the author who follows the citation finds nothing and invents the rule.

WHAT IS A CITATION
==================
A ``docs/<path>.md`` path, with or without a ``#fragment`` (only the file is checked, never the anchor). Left
alone on purpose:

* a URL: the path must not follow ``/``, ``.``, ``-`` or a word character, so ``https://host/docs/x.md`` and
  ``../docs/x.md`` are other trees, not this one;
* a fenced code block (backticks or tildes): an example is not an authority;
* a placeholder or glob: ``docs/<name>.md``, ``docs/*.md`` and ``docs/{a,b}.md`` hold characters outside the
  path alphabet, so no match forms.

Inline code IS read: that is where citations normally sit.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import NamedTuple

CITATION_RE = re.compile(r"(?<![\w/.-])docs/[A-Za-z0-9_./-]*\.md\b")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


class Citation(NamedTuple):
    """A cited path and the 1-based line it appears on."""

    line: int
    target: str


def outside_fences(text: str) -> list[tuple[int, str]]:
    """``(line number, line)`` for each line outside a fenced code block (fence lines dropped)."""
    kept: list[tuple[int, str]] = []
    marker = ""
    for number, line in enumerate(text.split("\n"), start=1):
        fence = _FENCE_RE.match(line)
        if marker:
            if fence and fence.group(1)[0] == marker[0] and len(fence.group(1)) >= len(marker):
                marker = ""
        elif fence:
            marker = fence.group(1)
        else:
            kept.append((number, line))
    return kept


def citations(text: str) -> list[Citation]:
    """Every doc citation in ``text``, in order, one entry per occurrence."""
    return [Citation(number, target) for number, line in outside_fences(text) for target in CITATION_RE.findall(line)]


def surface_pattern(entry: str) -> re.Pattern[str]:
    """The regex for one ``quality.doc_citation_surfaces`` entry: a literal path, ``*`` within one segment."""
    return re.compile("".join("[^/]*" if char == "*" else re.escape(char) for char in entry))


def is_surface(path: str, patterns: list[re.Pattern[str]]) -> bool:
    return any(pattern.fullmatch(path) for pattern in patterns)


def dangling(found: list[Citation], tracked: frozenset[str]) -> list[Citation]:
    """The citations whose file is not tracked."""
    return [citation for citation in found if citation.target not in tracked]


def added_dangling(head: list[Citation], base: list[Citation]) -> list[Citation]:
    """The head citations no base citation of the same dangling target accounts for.

    Counted, not set-wise: a file that already cited a missing doc once and now cites it twice added one.
    A line that only moved is not added.
    """
    spare = Counter(citation.target for citation in base)
    added: list[Citation] = []
    for citation in head:
        if spare[citation.target] > 0:
            spare[citation.target] -= 1
        else:
            added.append(citation)
    return added
