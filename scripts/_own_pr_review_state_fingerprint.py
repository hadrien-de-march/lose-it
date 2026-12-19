"""Finding IDENTITY for ``own_pr_review_state.py``: fingerprints and record shape.

Split out of ``own_pr_review_state.py`` (hstack#1489); that module re-exports
every name a caller or test reads from it.
"""

from __future__ import annotations

import re
from collections import Counter

from _own_pr_review_state_citations import (
    _CITATION_RE,
    _SEVERITY_TAGS,
    _indent_of,
    _severity_findings_text,
)

#: How a renderer spells a list item. ONE definition, shared by the lead
#: stripper and the record-shape yardstick: when the two restated it
#: separately they drifted, and the yardstick's copy omitted the ordered
#: markers ``_record_lead`` accepts, so a cross-link written ``1. [a.py:1]``
#: was fingerprinted as a finding while counting as ZERO openers -- and an
#: unchanged/incomparable verdict recommended RE-STAMP where a repeat-deferral
#: escalation was due (review round 29 on #1585).
_LIST_MARKER = r"(?:[-*+]|\d+[.)])"
_LIST_MARKER_RE = re.compile(r"^\s*" + _LIST_MARKER + r"?\s*")
_LEADING_SEVERITY_RE = re.compile(
    r"^\s*\[(?:" + "|".join(_SEVERITY_TAGS) + r")\]\s*", re.IGNORECASE
)


def _record_lead(text: str) -> str:
    """What a record says before its citation, minus the rendering furniture.

    The bullet marker and a leading ``[MEDIUM]`` tag are how a renderer spells
    the record, not what the record SAYS -- and round 12 established that the
    two renderings of one finding must not compare as two. They are stripped so
    that only prose survives, which is why folding the lead into the identity
    does not reopen that case: for ``[medium] [a.py:10] defect`` this returns
    the empty string and nothing is added at all.
    """

    lead = _LIST_MARKER_RE.sub("", text, count=1)
    while True:
        stripped = _LEADING_SEVERITY_RE.sub("", lead, count=1)
        if stripped == lead:
            return lead.strip()
        lead = stripped



def _finding_blocks(section: str) -> list[tuple[str, str]]:
    """``(citation, text)`` per finding, where a finding may span several lines.

    INDENTATION decides what continues a finding, because the characters cannot:
    a bracketed token is a citation on the bullet line and prose on a
    continuation, and bold text is an attribution footer at column 0 and part of
    the description when indented. Three review rounds each moved one character
    from one list to the other and broke the previous round; markdown already
    answers the question structurally (rounds 15, 16 and 17 on #1585).

    A finding opens on a line carrying a citation. Every following line INDENTED
    past that line continues it, whatever it contains. A line at or below that
    indent closes the block, and opens a new one only if it carries a citation
    of its own -- so an attribution footer ends the findings and a wrapped
    ``[src/other.py]`` stays part of the description that mentions it.
    """

    blocks: list[tuple[str, str]] = []
    open_indent: int | None = None
    for line in section.splitlines():
        if not line.strip():
            continue
        indent = _indent_of(line)
        if open_indent is not None and indent > open_indent:
            citation, rest = blocks[-1]
            blocks[-1] = (citation, rest + " " + line)
            continue
        match = _CITATION_RE.search(line)
        if match is not None:
            # What the record says BEFORE its citation belongs to the identity.
            # ``search`` accepts a citation anywhere on the line and only the
            # tail was kept, so ``- OLD [a.py:10] same tail`` and
            # ``- NEW [a.py:10] same tail`` fingerprinted identically: the
            # classifier reported unchanged findings and recommended RE-STAMP
            # over a finding that had in fact moved (review round 28 on #1585).
            lead = _record_lead(line[: match.start()])
            tail = line[match.end():]
            blocks.append((match.group(1), (lead + " " + tail) if lead else tail))
            open_indent = indent
        else:
            open_indent = None
    return blocks


def _moved_findings(deferred: Counter[str], current: Counter[str]) -> str:
    """Which findings the two sides disagree about, as text an operator can act on.

    Citations alone were printed before, so two DIFFERENT findings at one
    ``file:line`` produced two identical lists and the reader could not tell
    which one moved -- on exactly the case the identity fix exists for (review
    round 10 on #1585). The fingerprint carries the description, so it is what
    gets shown.
    """

    gone = sorted((deferred - current).elements())
    arrived = sorted((current - deferred).elements())
    return f"no longer deferred: {gone or 'none'}; new on this head: {arrived or 'none'}"




#: Markdown wrappers, longest first so ``**`` is tried before ``*`` and
#: ``` `` ``` before `` ` ``.
_DESCRIPTION_WRAPPERS = ("``", "**", "`", "*", "_")


def _unwrap_description(text: str) -> str:
    """Shed PAIRED markdown decoration, and nothing else.

    ``strip("`* ")`` removed those characters wherever they sat, so a trailing
    asterisk that is part of the finding — a glob, a footnote marker, a regex
    quantifier — vanished, and ``reject foo*`` fingerprinted equal to
    ``reject foo``. Two different findings comparing equal sets
    ``deferred_findings_changed=false`` and routes a changed repeat deferral to
    RE-STAMP instead of escalation (review round 23 on #1585).
    """

    stripped = text.strip()
    trimming = True
    while trimming:
        trimming = False
        for wrapper in _DESCRIPTION_WRAPPERS:
            span = len(wrapper)
            if (
                len(stripped) > 2 * span
                and stripped.startswith(wrapper)
                and stripped.endswith(wrapper)
            ):
                stripped = stripped[span:-span].strip()
                trimming = True
                break
    return stripped


#: A record opens on a list marker, or on a bracketed token at the base indent
#: -- ``[MEDIUM] [a.py:1] ...`` and ``[a.py:1] ...`` are both spellings a
#: cross-link may use. Deliberately NOT ``_CITATION_RE``: see
#: :func:`_finding_opener_count` for why this yardstick must stay independent
#: of the rule that parses findings (review round 24 on #1585). It is NOT
#: independent of what counts as a list marker, though -- that is ``_LIST_MARKER``
#: above, and restating it here is what dropped ordered markers.
_RECORD_BULLET_RE = re.compile(_LIST_MARKER + r"\s")


def _is_record_shaped(line: str) -> bool:
    """Whether ``line`` has the SHAPE of a finding record.

    Shape only. Whether it is an opener or a continuation is decided by
    indentation in :func:`_finding_opener_count`, never by these characters --
    that is the lesson ``_finding_blocks`` records from rounds 15, 16 and 17.
    """

    stripped = line.lstrip()
    return bool(stripped) and (bool(_RECORD_BULLET_RE.match(stripped)) or stripped.startswith("["))


def _finding_opener_count(text: str, severity: str, *, unsectioned_is_all: bool = False) -> int:
    """How many finding BULLETS a section opens, parseable or not.

    The completeness yardstick for a body that declares no count of its own — a
    deferral cross-link. ``_finding_blocks`` yields a block only for a line that
    carries a citation, so comparing this against the fingerprint total is what
    separates "read every finding" from "read the ones that happened to parse".
    """

    section = _severity_findings_text(text, severity, unsectioned_is_all=unsectioned_is_all)
    count = 0
    open_indent: int | None = None
    for line in section.splitlines():
        if not line.strip():
            continue
        indent = _indent_of(line)
        if open_indent is not None and indent > open_indent:
            # A continuation, whatever it contains: a nested bullet, a wrapped
            # ``[src/other.py]``, prose. Counting these made one finding with a
            # sub-list read as several (review round 25 on #1585).
            continue
        if _is_record_shaped(line):
            count += 1
            open_indent = indent
        else:
            open_indent = None
    return count


def _finding_fingerprints(
    text: str, severity: str, *, unsectioned_is_all: bool = False
) -> Counter[str]:
    """Finding IDENTITIES in ``text``: citation PLUS a normalised description.

    A location alone is not an identity -- two different findings can occupy the
    same ``file:line``, and the merge gate keys on citation+description. Keying
    on the location alone let a stale cross-link citing an OLD defect at
    ``a.py:10`` compare equal to a current review carrying a NEW defect at
    ``a.py:10`` (review round 8 on #1585).

    A COUNTER, not a set. Two co-located findings that normalise identically are
    two findings; collapsing them made one deferred record compare equal to two
    current ones, so a review that GREW reported as unchanged and was routed to
    re-stamping instead of the repeat-deferral brake (round 9 HIGH).

    The description is whitespace-collapsed and case-folded, which is what
    absorbs the difference between the two renderings: the cross-link body
    reflows the text and the verdict does not. It is NOT truncated -- a bound
    made two findings sharing a citation and a long common prefix compare equal
    on exactly the surface where descriptions are long, which is the opposite of
    an identity (round 9 HIGH).
    """

    section = _severity_findings_text(text, severity, unsectioned_is_all=unsectioned_is_all)
    fingerprints: Counter[str] = Counter()
    for citation, rest in _finding_blocks(section):
        # Whitespace-collapsed but NOT case-folded. Reflow changes whitespace and
        # never case, so folding absorbed nothing the collapse did not already
        # absorb -- while making ``Use PATH`` and ``Use Path`` one finding, which
        # is two distinct findings at one citation compared equal (round 10).
        description = _unwrap_description(" ".join(rest.split()))
        fingerprints[citation + "|" + description] += 1
    return fingerprints

