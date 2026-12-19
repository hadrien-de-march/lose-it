"""THE finding-record extraction of a verdict section, shared by the merge gate and the originals manifest.

Round 6 of #4704 (hstack#4702): the deferral tracker's originals manifest
(``_own_pr_review_state_manifest``) used its own row pattern and silently
dropped a MEDIUM whose path holds a ``]`` (``app/[id]/page.tsx:2``), while the
merge gate's verbatim filing check read both records. So the record boundaries
live in ONE place: ``guarded-gh-pr-merge.sh`` loads this file from beside
itself (``VERDICT_FINDING_RECORDS_PY``) for its filing check, and the manifest
writers import it. The regexes and :func:`extract_finding_records` are the
gate's own, moved here verbatim (hstack#1428, hstack#3375).

It also holds :func:`same_head_findings_survive`, the one rule for which
same-head verdict counts, for the same reason: the gate and the classifier
both load this file, so the rule cannot drift between them.
"""

from __future__ import annotations

import re

# The finding citation is the bracketed token that OPENS a finding line: an
# optional ``- `` bullet and an optional ``[SEVERITY]`` tag, then the
# ``[file:line]`` bracket. Canonical ``- [file:line] desc`` and QTP
# ``[MEDIUM] [file:line] desc`` both match; ``### MEDIUM (N)`` / ``_None._`` do
# not open with a bracket and are skipped. Anchoring to the line START is
# load-bearing: a bracket that appears LATER on the line (inside the free-text
# description) or on a WRAPPED continuation line of a multi-line description is
# not mistaken for a citation (a false citation would block a legitimate
# deferral). The whole ``[...]`` token is captured (bounded by ``]``, so the
# match is LINEAR, no catastrophic backtracking) and kept WITH its brackets,
# so the membership test is exact: ``[foo.py:10]`` cannot match inside
# ``[foo.py:100]`` (trailing) or ``[old/foo.py:10]`` (leading) (hstack#1428).
FINDING_CITATION_RE = re.compile(
    r"^[ \t]*(?:-[ \t]+)?"
    r"(?:\[(?:HIGH|MEDIUM|LOW|DESIGN[ _]CONFLICT)\][ \t]+)?"
    r"(\[[^\]\n]*\])",
    re.IGNORECASE | re.MULTILINE,
)
# The captured leading bracket is a citation UNLESS it is itself a bare severity
# tag (which slips through when the optional severity-prefix group above matches
# zero-width). Rejecting by this DENYLIST, rather than an allowlist of
# path-shaped tokens, is load-bearing: a valid finding on a root-level
# extensionless file (``[Makefile]``, ``[Dockerfile]``, ``line: null``) has no
# ``/`` and no ``.<ext>``, so a path-shaped allowlist dropped it (hstack#1428).
SEVERITY_TOKEN_RE = re.compile(r"^\[(?:HIGH|MEDIUM|LOW|DESIGN[ _]CONFLICT)\]$", re.IGNORECASE)
_HEADING_RE = re.compile(r"(?m)^#{1,6}[ \t]+")
_PARAGRAPH_END_RE = re.compile(r"\n[ \t]*\n(?=\S)")


def extract_finding_citations(section: str) -> list[str]:
    """Every finding citation token of *section*, brackets included."""
    return [m.group(1) for m in FINDING_CITATION_RE.finditer(section) if not SEVERITY_TOKEN_RE.match(m.group(1))]


def finding_record_spans(section: str) -> list[tuple[re.Match[str], str]]:
    """Each finding opener and the RAW text of its record, before whitespace normalisation.

    Description continuations belong to the preceding finding until the next
    finding or section header. Any Markdown heading closes the current record
    (a tracker follows its findings with ``## Source review``), and so does a
    blank line followed by an UNINDENTED line (hstack#3375: closing prose after
    the last finding); an INDENTED line after a blank line (a verdict
    ``<details>`` fix proposal, a wrapped continuation) still belongs to it.
    """
    matches = [m for m in FINDING_CITATION_RE.finditer(section) if not SEVERITY_TOKEN_RE.match(m.group(1))]
    spans: list[tuple[re.Match[str], str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(section)
        description = section[match.end():end]
        next_header = _HEADING_RE.search(description)
        if next_header:
            description = description[:next_header.start()]
        paragraph_end = _PARAGRAPH_END_RE.search(description)
        if paragraph_end:
            description = description[:paragraph_end.start()]
        spans.append((match, description))
    return spans


def extract_finding_records(section: str) -> list[tuple[str, str]]:
    """Each finding citation and its complete normalised description; a record with none is dropped."""
    records: list[tuple[str, str]] = []
    for match, description in finding_record_spans(section):
        normalized = " ".join(description.split())
        if normalized:
            records.append((match.group(1), normalized))
    return records


# The ``**Body SHA256:**`` line agent-review.sh stamps on every verdict: the
# hash of the exact PR body that review read. The same pattern as the
# flip-flop guard and agent-review-on-body-edit.yml read.
BODY_SHA256_RE = re.compile(r"^\*\*Body SHA256:\*\*\s*`?([0-9a-f]{64})`?", re.MULTILINE)


def verdict_body_sha256(body: str) -> str | None:
    """The PR-body hash a verdict records, or ``None`` for a legacy verdict without one."""
    match = BODY_SHA256_RE.search(body)
    return match.group(1) if match else None


def same_head_findings_survive(
    clean_body: str,
    clean_key: tuple[str, int],
    finding_body: str,
    finding_key: tuple[str, int],
) -> bool:
    """True when a same-head verdict with findings still governs over a clean one.

    THE rule for which same-head verdict counts, shared by the merge gate
    (``guarded-gh-pr-merge.sh``, loaded beside it as ``VERDICT_FINDING_RECORDS_PY``)
    and the classifier (``_own_pr_review_state_locate``), so the two cannot
    disagree again (lose-it#24668: the gate merged on the clean
    re-review while the classifier read the older FAIL forever).

    hstack#1798: a re-review of an unchanged head is a retry, not a second
    opinion, so a later clean verdict does not erase findings. But the reviewer
    also reads the PR BODY: a clean re-review whose ``**Body SHA256:**``
    differs from the finding verdict's judged different input, so it replaces
    those findings. The findings survive when they are newer than the clean
    verdict, or when either hash is missing (a legacy verdict is never proof
    the body changed), or when both hashes are equal. Keys are
    ``(created_at, position)``, immutable to edits.
    """
    if finding_key > clean_key:
        return True
    clean_hash = verdict_body_sha256(clean_body)
    finding_hash = verdict_body_sha256(finding_body)
    return clean_hash is None or finding_hash is None or clean_hash == finding_hash
