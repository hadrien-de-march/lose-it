"""THE finding-record extraction of a verdict section, shared by the merge gate and the originals manifest.

#4704, hstack#4702: the deferral tracker's originals manifest
(``_own_pr_review_state_manifest``) used its own row pattern and silently
dropped a MEDIUM whose path holds a ``]`` (``app/[id]/page.tsx:2``), while the
merge gate's verbatim filing check read both records. So the record boundaries
live in ONE place: ``guarded-gh-pr-merge.sh`` loads this file from beside
itself (``VERDICT_FINDING_RECORDS_PY``) for its filing check, and the manifest
writers import it. The regexes and :func:`extract_finding_records` are the
gate's own, moved here verbatim (hstack#1428, hstack#3375).

It also holds :func:`same_head_findings_survive`, the one rule for which
same-head verdict counts, for the same reason: hstack's own gate and the
classifier both load this file, so the rule cannot drift between them.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from typing import NamedTuple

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
#: How a numbered item that is a finding opens: a bold title, or a severity label (``[HIGH]``, ``MEDIUM:``).
_TITLED_RE = re.compile(r"\*\*|[_\[(]*(?:MEDIUM|HIGH)\b")
#: A severity label that opens a title or a statement (``MEDIUM``, ``[HIGH]``, ``MEDIUM:``): it names no defect.
_LABEL_RE = re.compile(r"\A[\W_]*(?:MEDIUM|HIGH)(?:\s*\Z|\s*[:\])*—-][\W_]*)")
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


def _restates(item_text: str, cited: tuple[str, int | None], spans: list[tuple[re.Match[str], str]]) -> bool:
    """Whether a numbered item says again what a bracket record of the same place says (its bold title, else its whole
    text, is in that record): one finding written twice is one original. A severity label is no title, and one or two
    words prove nothing: such an item is its own finding."""
    bold = re.search(r"\*\*(.+?)\*\*", item_text)
    title = _LABEL_RE.sub("", bold.group(1)) if bold else ""
    title = " ".join((title or _LABEL_RE.sub("", item_text)).split()).strip(" .:")
    place = f"[{cited[0]}]" if cited[1] is None else f"[{cited[0]}:{cited[1]}]"
    return len(title.split()) > 2 and any(m.group(1) == place and title in " ".join(raw.split()) for m, raw in spans)


class Beside(NamedTuple):
    """What the numbered items of a section that also holds bracket records add to them (:func:`numbered_beside`)."""

    #: Each numbered finding of its own, as ``(offset, file, line, text)``.
    rows: tuple[tuple[int, str, int | None, str], ...] = ()
    #: ``(citation offset, statement)`` of each bracket record nested in an item that cites no place of its own.
    stated: tuple[tuple[int, str], ...] = ()
    #: Where each numbered finding, and each item that holds a record so, starts: the record above it ends there.
    starts: tuple[int, ...] = ()


def _held_records(section: str, first: str, at: int, end: int, spans: list[tuple[re.Match[str], str]]) -> list[int]:
    """The citation offsets of the bracket records nested in the numbered item that spans *at* to *end* and whose first
    line reads *first*: a record it holds stands at the column of its text or further."""
    column = section.index(first, at) - at
    return [m.start(1) for m, _ in spans
            if at < m.start() < end and len(m.group()) - len(m.group().lstrip()) >= column]


def numbered_beside(section: str, spans: list[tuple[re.Match[str], str]]) -> Beside:
    """The numbered findings of a *section* that also holds bracket records (*spans*), each place read as in a section
    of numbered items only (``item_citation``). An item nested in a bracket record is that record's text, and one that
    repeats a record is that record. One that cites no place takes it from the bracket records it holds: its statement
    opens the text of each (``stated``). Holding none, it is prose when it has neither a bold title nor a severity
    label (a fix step: ``In `mod.attr`, bound the loop``); a titled or labelled one raises ``ValueError`` naming it, so
    no finding is dropped unsaid."""
    from _deferral_tracker_grammar import clear_citation, item_citation, numbered_items  # noqa: PLC0415

    items = numbered_items(section)
    tops = [i.at for i in items if i.indent < 2]
    own = [(m, section[m.end():min([m.end() + len(raw), *(at for at in tops if at >= m.end())])]) for m, raw in spans]
    found: list[tuple[int, str, int | None, str]] = []
    stated: list[tuple[int, str]] = []
    starts: list[int] = []
    for item, end in zip(items, [*(i.at for i in items[1:]), len(section)]):
        if item.indent >= 2 and any(m.end() <= item.at < m.end() + len(raw) for m, raw in spans):
            continue
        titled = _TITLED_RE.match(item.first) is not None
        held = _held_records(section, item.first, item.at, end, spans)
        path, line = "", None
        try:
            path, line = item_citation(item.first, True)
        except ValueError:
            if titled and not held:
                raise
        a_call = line is None and "/" not in path and clear_citation(item.first) is None  # `mod.attr`, no file
        # An untitled step right under a record of the same place is that record's text; a titled finding is its own.
        if not path or (a_call and not titled):
            stated += [(at, item.statement) for at in held]
            starts += [item.at] if held else []
        elif not _restates(item.statement, (path, line), own if titled else spans):
            found.append((item.at, path, line, item.statement))
            starts.append(item.at)
    return Beside(tuple(found), tuple(stated), tuple(starts))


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


#: How long a changed pull request text holds a deferral. The re-review it starts takes a few minutes; past this the
#: deferral is filed as before, so a repository where an edit starts no review never waits for one.
REREVIEW_WAIT = timedelta(minutes=15)


def rereview_due(verdict: str, text: str, edited_at: str | None, now: datetime) -> bool:
    """Whether a re-review of the same head is coming, because *text* changed after *verdict* read it.

    ``agent-review-on-body-edit.yml`` reviews the head again for an edited text, and the same finding comes back in
    other words. A tracker filed in between carries the old words, so the merge gate refuses it until someone repairs it
    by hand: TravelVibeManager#450 was edited 14 s before its tracker was filed, and waited 24 min.
    """
    judged = verdict_body_sha256(verdict)
    if judged is None or edited_at is None or judged == hashlib.sha256(text.encode("utf-8")).hexdigest():
        return False
    return now - datetime.fromisoformat(edited_at) < REREVIEW_WAIT


#: How many rounds a tracker may gain at ONE head. ``defer_round`` counts only earlier heads, so without this every
#: edit of a pull request's text could add one more.
MAX_ROUNDS_AT_ONE_HEAD = 2


def rounds_at(body: str, head: str) -> int:
    """How many ``## Round <k> — <head>`` sections a tracker's *body* carries for *head*."""
    return len(re.findall(rf"(?m)^## Round \d+ — {re.escape(head)}$", body))


def last_round_is(body: str, head: str, block: str) -> bool:
    """Whether the LAST round section of a tracker's *body* is *block*, recorded for *head*."""
    rounds = len(re.findall(r"(?m)^## Round ", body))
    return rounds > 0 and body.rstrip().endswith(f"## Round {rounds + 1} — {head}\n\n{block.strip()}")


def same_head_findings_survive(
    clean_body: str,
    clean_key: tuple[str, int],
    finding_body: str,
    finding_key: tuple[str, int],
) -> bool:
    """True when a same-head verdict with findings still governs over a clean one.

    THE rule for which same-head verdict counts, shared by hstack's own merge gate
    (``guarded-gh-pr-merge.sh``, loaded beside it as ``VERDICT_FINDING_RECORDS_PY``)
    and the classifier (``_own_pr_review_state_locate``), so the two cannot
    disagree again (QuantTradingPoule#24668: the gate merged on the clean
    re-review while the classifier read the older FAIL forever). A repository that
    replaces that script with a gate of its own shares the rule only when its gate
    calls this function: the classifier does not check it.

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
