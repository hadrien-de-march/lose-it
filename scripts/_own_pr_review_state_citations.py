"""Where a verdict's findings of one severity live, and the ``file:line`` they cite.

Split out of ``own_pr_review_state.py`` (hstack#1489); that module re-exports
every name a caller or test reads from it. Finding IDENTITY (fingerprints)
lives in ``_own_pr_review_state_fingerprint.py``.
"""

from __future__ import annotations

import re

from _own_pr_review_state_parse import (
    _ANY_SEVERITY_HEADER_RE,
    _AUTOMATED_INLINE_FINDING_RE,
    _LOW_SECTION_RE,
    _MEDIUM_SECTION_RE,
    _automated_inline_findings,
    is_automated_review_body,
)

# Each finding line cites ``[<path>:<line>]`` — used to classify a deferred
# finding as parent-own-code vs main-resident (the caller diffs the cited
# files against origin/main...HEAD) (hstack#1141).
# A citation is ``[path]`` or ``[path:line]``. The line number is OPTIONAL: a
# finding about a whole file is written ``[Makefile]``, and requiring the line
# made BOTH sides of the deferral comparison come back empty, so a changed
# finding compared equal and the classifier re-stamped instead of escalating
# (review round 10 on #1585).
#
# The severity TAGS are excluded by name because they occupy the same
# ``[WORD]`` shape. The vocabulary is closed and is the same one
# ``_AUTOMATED_INLINE_FINDING_RE`` uses, so the two cannot drift onto different
# ideas of what a severity is.
_SEVERITY_TAGS = ("DESIGN_CONFLICT", "DESIGN CONFLICT", "HIGH", "MEDIUM", "LOW")
# NOT a subscript: the ``(?<![^\s])`` head requires the bracket to open at a
# line start or after whitespace, so ``items[0]`` in reflowed prose is an index
# rather than a citation for file ``0`` (review round 15 on #1585).
#
# NOT a markdown link: the ``(?!\()`` tail is what keeps a wrapped continuation
# like ``see [docs](url)`` from starting a new finding block and changing the
# fingerprint of a finding that never moved (review round 13 on #1585).
#
# Requiring the token to LOOK like a path (a dot or a slash) was considered and
# rejected: it would have re-broken ``[Makefile]``, which is the extension-less
# whole-file citation round 10 exists to support. A bracketed word in prose that
# is not a link and not a severity tag can still start a block, and that is the
# safe direction for this signal -- it produces a false CHANGED, which escalates,
# rather than a false unchanged, which silently re-stamps.
#
# Case-INSENSITIVE on the exclusion, matching ``_AUTOMATED_INLINE_FINDING_RE``:
# a record copied as ``[medium] [a.py:10] defect`` would otherwise fingerprint
# as ``medium|...`` on one side and ``a.py:10|...`` on the other, and two
# renderings of ONE finding would escalate as if the findings had moved
# (review round 12 on #1585).
_CITATION_RE = re.compile(
    r"(?<![^\s])\[(?!(?:" + "|".join(_SEVERITY_TAGS) + r")\])"
    r"([^\]\s]+(?::\d+)?)\](?!\()",
    re.IGNORECASE,
)


def _section_body(header: re.Pattern[str], body: str) -> str:
    """Return the text of a ``### <SEV> (n)`` section up to the next ``### ``
    header (or end of body)."""
    match = header.search(body)
    if match is None:
        return ""
    start = match.end()
    nxt = re.search(r"^### ", body[start:], re.MULTILINE)
    return body[start:start + nxt.start()] if nxt else body[start:]


#: The PUBLISHED contract: ``<path>:<line>`` only.
#
#: Deliberately NOT ``_CITATION_RE``. That one was widened in round 10 so a
#: whole-file citation could be fingerprinted, and sharing it here changed what
#: ``medium_citations`` emits — bare paths, which the pre-push scope classifier
#: splits at ``:`` and then reads as main-resident (review round 20 on #1585).
#: Fingerprinting wants every citation; this contract is defined only over the
#: ones that carry a line, so a whole-file finding is absent from it rather than
#: present in a shape its consumers cannot parse.
_CITATION_WITH_LINE_RE = re.compile(
    r"(?<![^\s])\[(?!(?:" + "|".join(_SEVERITY_TAGS) + r")\])"
    r"([^\]\s]+:\d+)\](?!\()",
    re.IGNORECASE,
)


def _parse_citations(section: str) -> list[str]:
    """Extract ``<path>:<line>`` citations from a findings section, de-duped
    in order of appearance."""
    seen: list[str] = []
    for match in _CITATION_WITH_LINE_RE.finditer(section):
        cite = match.group(1)
        if cite not in seen:
            seen.append(cite)
    return seen



def _severity_findings_text(
    body: str, severity: str, *, unsectioned_is_all: bool = False
) -> str:
    """The part of ``body`` carrying ``severity`` findings, in EITHER format.

    One extractor, because the two callers below were reading the two sides of
    the same comparison with different rules: the current review through the
    canonical ``### MEDIUM`` section and the cross-link raw. That asymmetry made
    a QTP inline review yield nothing on one side and everything on the other,
    so unchanged deferrals reported as changed (review round 9 HIGH on #1585).

    ``unsectioned_is_all`` is the ONE deliberate difference and it belongs to
    the cross-link: a verdict always carries severity headers, so a body with
    none is a cross-link, whose whole text is the deferred set by protocol.
    Applying that fallback to a verdict would read a MEDIUM-free review as if
    every finding in it were MEDIUM.
    """

    if is_automated_review_body(body):
        return "\n".join(
            finding
            for finding_severity, finding in _automated_inline_findings(body)
            if finding_severity == severity
        )
    header = _MEDIUM_SECTION_RE if severity == "MEDIUM" else _LOW_SECTION_RE
    if header.search(body) is not None:
        return _section_body(header, body)
    if not unsectioned_is_all:
        return ""
    if _ANY_SEVERITY_HEADER_RE.search(body) is not None:
        # Sectioned, but not for THIS severity: the deferred set for it is empty.
        return ""
    # A cross-link, whose deferred findings are quoted as plain bullets. Lines
    # tagged with ANOTHER severity are dropped: a producer that also tracked the
    # LOWs would otherwise put them on one side of a MEDIUM-to-MEDIUM
    # comparison and report an unchanged deferral as changed.
    return "\n".join(_lines_for_severity(body, severity))


def _lines_for_severity(body: str, severity: str) -> list[str]:
    """``body`` without the records tagged with a DIFFERENT severity.

    A record is its opener AND every line indented past it. Dropping the opener
    alone left the continuation behind, and a continuation attaches to whatever
    record precedes it -- so an unchanged stale MEDIUM followed by a wrapped
    LOW fingerprinted as CHANGED and raised a spurious USER DECISION escalation
    (review round 29 on #1585). Indentation decides what a record covers here
    for the same reason it does in ``_finding_blocks``: the characters cannot.
    """

    kept: list[str] = []
    dropped_indent: int | None = None
    for line in body.splitlines():
        if not line.strip():
            kept.append(line)
            continue
        indent = _indent_of(line)
        if dropped_indent is not None and indent > dropped_indent:
            continue
        dropped_indent = None
        if _line_severity_tag(line) not in (None, severity):
            dropped_indent = indent
            continue
        kept.append(line)
    return kept


def _line_severity_tag(line: str) -> str | None:
    """The inline ``[SEVERITY]`` tag on ``line``, if it carries one."""

    match = _AUTOMATED_INLINE_FINDING_RE.match(line)
    if match is None:
        return None
    return match.group(1).upper().replace(" ", "_")


def _indent_of(line: str) -> int:
    """Columns of leading whitespace, with a tab counted as one column."""

    return len(line) - len(line.lstrip())



def _finding_citations(body: str, severity: str) -> list[str]:
    """Extract citations from canonical sections or QTP inline findings."""
    return _parse_citations(_severity_findings_text(body, severity))
