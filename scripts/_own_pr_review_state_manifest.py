"""The deferral tracker's ORIGINALS MANIFEST (hstack#4702, round 5 of #4704).

The review grades the findings the deferral writer records in this block. It uses stable IDs
so Markdown fences, nested lists and continuation lines cannot change which findings it grades::

    <!-- hstack-deferral-originals v1
    [
    {"id": "1.1", "file": "app/retry.py", "line": 40, "text": "..."}
    ]
    -->

Each source MEDIUM gets one ``<round>.<n>`` ID. The merge gate and writer share
``_own_pr_review_state_records``. An opener count outside closed proposals or a declared count
that differs from the records refuses (hstack#4766). ``deferral_tracker_key.py --verdict-file``
writes round 1, and the canonical ``deferral_restamp.py``, where ``review.grades_originals`` is
true, APPENDS round k to a tracker that has the block (a consumer that sync-excludes that script
owns its own restamp writer); nothing renumbers. A tracker without the block (filed before it existed, or by a
path that does not write it) has no gradeable originals, so its follow-up fixes its MEDIUMs in place. A block
that is malformed, a second block or a duplicated id is a :class:`ManifestError`.

``agent-review.sh`` (its render step) mirrors :func:`parse_manifest`, and
``tests/test_followup_r5_originals_manifest.py`` runs one case table against both.

Round 7 of #4704 ends the write/read disagreement class. The block is located
ONLY as whole lines (:data:`OPENER_LINE` alone on its line at column 0, then
the first :data:`CLOSER_LINE` line), and its JSON encodes ``<``, ``>`` and
``--`` as escapes, so no finding text can open, close or fake it: a finding
that QUOTES the marker inline is just text. Every write is round-tripped
before it reaches GitHub (:func:`checked_body`): the body the writer is about
to file must parse back, through this reader, to exactly the intended
originals and fit :data:`BODY_BYTE_LIMIT`, the size the review reader seals;
otherwise the write refuses and nothing is filed. These constants are the ones
the ``agent-review.sh`` mirror carries (a test pins them equal).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import TypedDict

from _deferral_theme_sections import BODY_BYTE_LIMIT as BODY_BYTE_LIMIT  # the review size cap, re-exported
from _deferral_theme_sections import ORIGINALS_OPENER_PREFIX as _OPENER_PREFIX  # opener start, malformed if not exact
from _deferral_theme_sections import Section, ThemeSectionError, counted_sections, writer_checked_bodies
from _deferral_tracker_grammar import (
    drop_plain_proposals,
    fence_after,
    heading_kind,
    numbered_records,
    statement_before_proposal,
)
from _own_pr_review_state_citations import _severity_findings_text
from _own_pr_review_state_parse import _review_counts
from _own_pr_review_state_records import Beside, finding_record_spans, numbered_beside
from _theme_inventory_scope import SECTION_ROW_RE, section_rows

MARKER = "hstack-deferral-originals v1"
#: The whole line that opens the block, at column 0 with nothing after it.
OPENER_LINE = f"<!-- {MARKER}"
#: The whole line that closes it: the first such line after the opener.
CLOSER_LINE = "-->"
#: JSON escapes that keep every finding text off the structural lines.
_ESCAPES = (("<", "\\u003c"), (">", "\\u003e"), ("--", "-\\u002d"))
_ID_RE = re.compile(r"[1-9][0-9]{0,3}\.[1-9][0-9]{0,3}")
#: Every line that OPENS a finding (an optional bullet, then a bracket): the
#: records parsed must account for each one outside a closed fix proposal, or the write refuses.
_OPENER_LINE_RE = re.compile(r"^[ \t]*(?:-[ \t]+)?\[", re.MULTILINE)
#: The verdict fix proposal that follows a finding statement inside its record.
_DETAILS_RE = re.compile(r"(?m)^[ \t]*<details")
#: The line that closes a fix proposal, alone on its line (``_proposal_rows`` in agent-review.sh).
_PROPOSAL_CLOSER = "</details>"
#: The header ``_proposal_rows`` (agent-review.sh) renders. Snippet text passes through ``_html_inert``
#: there, so this line never appears INSIDE a fence of a rendered verdict: met in an open fence, it
#: means the block before it was cut, and it ends that block (hstack#5039).
_RENDERED_HEADER_RE = re.compile(r"[ \t]*<details><summary>Fix proposal\b")
_KEYS = {"id", "file", "line", "text"}


class ManifestError(ValueError):
    """The originals block is present but not its documented shape."""


class Original(TypedDict):
    """One deferred original, exactly as the source verdict row gave it."""

    id: str
    file: str
    line: int | None
    text: str


def _entry(raw: object, seen: set[str]) -> Original:
    """One validated entry; *seen* collects the ids so a duplicate refuses."""
    if not isinstance(raw, dict) or set(raw) != _KEYS:
        raise ManifestError(f"entry {str(raw)[:120]!r} is not an object with exactly the keys id, file, line, text")
    ident, path, line, text = raw["id"], raw["file"], raw["line"], raw["text"]
    if not isinstance(ident, str) or _ID_RE.fullmatch(ident) is None:
        raise ManifestError(f"entry id {ident!r} is not <round>.<n>")
    if ident in seen:
        raise ManifestError(f"id {ident} appears more than once")
    if not isinstance(path, str) or not path.strip() or not isinstance(text, str) or not text.strip():
        raise ManifestError(f"entry {ident} has an empty or non-string file or text")
    if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 0):
        raise ManifestError(f"entry {ident} line {line!r} is neither a non-negative integer nor null")
    seen.add(ident)
    return {"id": ident, "file": path, "line": line, "text": text}


def _block_lines(lines: list[str]) -> tuple[int, int] | None:
    """(opener index, closer index) of the block in *lines*, ``None`` when no line opens one."""
    openers = [n for n, line in enumerate(lines) if line.startswith(_OPENER_PREFIX)]
    if not openers:
        return None
    if len(openers) != 1 or lines[openers[0]] != OPENER_LINE:
        bad = [lines[n][:80] for n in openers]
        raise ManifestError(
            f"expected exactly one closed `{OPENER_LINE}` block, its opener alone on its line; found {len(openers)} "
            f"line(s) opening one: {bad!r}"
        )
    start = openers[0]
    if CLOSER_LINE not in lines[start + 1:]:
        raise ManifestError(f"expected exactly one closed `{OPENER_LINE}` block: no `{CLOSER_LINE}` line follows it")
    return start, lines.index(CLOSER_LINE, start + 1)


def parse_manifest(body: str) -> list[Original] | None:
    """The tracker's originals from its block, ``None`` when it carries none.

    Exactly one block, located by whole lines only, holding a non-empty JSON
    list of entries with distinct ids; anything else that opens the block is a
    :class:`ManifestError`. The marker quoted INSIDE a line is not structure.
    """
    lines = body.replace("\r\n", "\n").split("\n")
    span = _block_lines(lines)
    if span is None:
        return None
    try:
        raw = json.loads("\n".join(lines[span[0] + 1: span[1]]))
    except ValueError as exc:
        raise ManifestError(f"the block is not JSON: {exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise ManifestError("the block is not a non-empty JSON list")
    seen: set[str] = set()
    return [_entry(item, seen) for item in raw]


def render_manifest(entries: list[Original]) -> str:
    """The block for *entries*, one per line; ``<``, ``>`` and ``--`` JSON-escaped, so no entry forms a marker."""
    rows = ",\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries)
    for raw, escaped in _ESCAPES:
        rows = rows.replace(raw, escaped)
    return f"{OPENER_LINE}\n[\n{rows}\n]\n{CLOSER_LINE}"


def checked_body(body: str, intended: list[Original], limit: int | None = BODY_BYTE_LIMIT) -> str:
    """*body*, once it parses back to exactly *intended* and fits *limit* bytes; else :class:`ManifestError`.

    The writer's round trip (round 7 of #4704): run on the FINAL body, before
    any GitHub write, so a body the review reader would refuse is never filed.
    """
    size = len(body.encode("utf-8"))
    if limit is not None and size > limit:
        big = max(intended, key=lambda entry: len(entry["text"].encode("utf-8")))
        raise ManifestError(
            f"the tracker body would be {size} bytes, over the {BODY_BYTE_LIMIT}-byte limit the review reader "
            f"seals, so every follow-up review would be INCOMPLETE; its largest original is {big['id']} "
            f"[{citation(big)}] at {len(big['text'].encode('utf-8'))} bytes. Nothing was written: fix that "
            "finding in the parent instead of deferring it"
        )
    parsed = parse_manifest(body)
    if parsed != intended:
        got = [entry["id"] for entry in parsed or []]
        raise ManifestError(
            f"the body to write parses back to originals {got}, not the {[e['id'] for e in intended]} intended "
            "(or their file, line or text differ). Nothing was written"
        )
    return body


def citation(entry: Original) -> str:
    """``file:line`` (or the file alone), the citation the reviewer is shown."""
    return entry["file"] if entry["line"] is None else f"{entry['file']}:{entry['line']}"


def _citation_end(raw: str) -> int:
    """Index just past the ``]`` that closes the citation opening *raw*, brackets balanced; -1 when none."""
    depth = 0
    for index, char in enumerate(raw.split("\n", 1)[0]):
        depth += {"[": 1, "]": -1}.get(char, 0)
        if depth == 0:
            return index + 1
    return -1


def _original(ident: str, raw: str) -> Original:
    """One entry from one record's raw text (``[<citation>] <statement>`` and its continuation lines).

    The citation is the bracket-balanced token, so ``[app/[id]/page.tsx:2]``
    keeps its whole path; the text is the finding statement, up to its fix proposal (THE rule the item grammar
    reads, ``_deferral_tracker_grammar.PROPOSAL_START_RE``: a ``<details`` or plain ``Fix proposal:`` line), normalised.
    """
    end = _citation_end(raw)
    if end <= 2:
        raise ManifestError(f"finding record {raw[:120]!r} opens no balanced `[<file>:<line>]` citation")
    cited, rest = raw[1: end - 1], raw[end:]
    text = " ".join(statement_before_proposal(rest).split())
    if not text:
        raise ManifestError(f"finding [{cited}] carries no finding text before its fix proposal")
    path, colon, line = cited.rpartition(":")
    if colon and path and line.isdigit():
        return {"id": ident, "file": path, "line": int(line), "text": text}
    return {"id": ident, "file": cited, "line": None, "text": text}


def _opener_count(section: str) -> int:
    """The finding-opener lines of *section*, the lines of each CLOSED fix proposal left out (hstack#4766).

    A proposal carries the reviewer's code, and a multiline list opens a line with a lone ``[`` that the
    renderer leaves as written (it defuses a bracket only with its ``]`` on the same line), so counting it
    refused every tracker for that verdict (hstack#5033):

    * a proposal with no closing line is counted line by line, as every line was before;
    * inside the proposal's code fence every line is code, a ``</details>`` or bare ``<details>`` one included;
    * a new proposal header ends the block before it: a block it interrupts never closed, so its lines
      count, and the later proposal's closing line cannot discard them. Outside a fence any ``<details``
      line is a header; inside one, only the renderer's own header is (:data:`_RENDERED_HEADER_RE`), so a
      block cut INSIDE its fence is ended by the next proposal too (hstack#5039).
    """
    return sum(bool(_OPENER_LINE_RE.match(line)) for line in _outside_closed_proposals(section))


def _outside_closed_proposals(section: str) -> list[str]:
    """The lines of *section* :func:`_opener_count` counts: every line but those of a CLOSED fix proposal (a plain
    ``Fix proposal:`` line and its fence too: ``_deferral_tracker_grammar.drop_plain_proposals``, QTP #25688)."""
    kept: list[str] = []
    held: list[str] = []
    inside, fence = False, ""
    for line in drop_plain_proposals(section.split("\n")):
        header = bool(_RENDERED_HEADER_RE.match(line)) or (not fence and bool(_DETAILS_RE.match(line)))
        if inside and not fence and line.strip() == _PROPOSAL_CLOSER:
            inside, held, kept = False, [], [*kept, "Fix proposal:"]  # its lines are code; it still ends the text above
        elif header and _PROPOSAL_CLOSER not in line:
            kept, held, inside, fence = kept + held, [line], True, ""
        elif inside:
            held.append(line)
            fence = fence_after(line, fence)
        else:
            kept.append(line)
    return kept + held if inside else kept


def verdict_originals(verdict: str, round_no: int) -> list[Original]:
    """Round *round_no*'s entries: each MEDIUM record of the verdict, as the merge gate reads it.

    A record count that differs from the section's finding-opener lines or
    from its declared ``### MEDIUM (N)`` refuses: a partial inventory is never
    written.
    """
    section = _severity_findings_text(verdict, "MEDIUM")
    declared = _review_counts(verdict).get("medium", 0)
    return _record_originals(section, round_no, declared, "the verdict's MEDIUM section")


def _record_originals(section: str, round_no: int, declared: int | None, where: str,
                      beside: Beside = Beside()) -> list[Original]:
    """Entries ``<round_no>.<n>`` of *section*'s records and of the numbered findings *beside* them, as written (a
    record after the statement of the item holding it); a partial read refuses (``declared`` None: openers only)."""
    spans = finding_record_spans(section)
    if not spans:
        raise ManifestError(f"{where} carries no `[<file>:<line>] <text>` record to record")
    openers = _opener_count(section)
    declared = openers if declared is None else declared
    if openers != len(spans) or declared != len(spans):
        raise ManifestError(
            f"{where} declares {declared} finding(s) and opens {openers} line(s) with a "
            f"bracket, but {len(spans)} record(s) parse; refusing a partial originals manifest"
        )
    rows, stated = [*beside.rows], dict(beside.stated)
    for match, raw in spans:  # a record's text ends where the next item of its own starts
        end = min([match.end() + len(raw), *(at for at in beside.starts if at >= match.end())])
        found = _original("", section[match.start(1):end])
        text = f"{stated.get(match.start(1), '')} {found['text']}".strip()
        rows.append((match.start(1), found["file"], found["line"], text))
    return [{"id": f"{round_no}.{n}", "file": path, "line": line, "text": text}
            for n, (_at, path, line, text) in enumerate(sorted(rows, key=lambda row: row[0]), start=1)]


def add_round(body: str, round_no: int, verdict: str, *, create: bool) -> str:
    """*body* with the verdict's MEDIUM rows recorded as round *round_no*.

    A body with a block gets the round APPENDED (a round already recorded
    refuses). A body without one gains one only when *create* (a FIRST
    filing): re-stamping a tracker filed without it would list only the later
    rounds and hide the earlier originals, so it stays without one.
    """
    existing = parse_manifest(body)
    if existing is None and not create:
        return body
    added = verdict_originals(verdict, round_no)
    if existing is None:
        return checked_body(f"{body.rstrip()}\n\n{render_manifest(added)}\n", added)
    if any(entry["id"].split(".")[0] == str(round_no) for entry in existing):
        raise ManifestError(f"round {round_no} is already recorded in the originals block")
    lines = body.replace("\r\n", "\n").split("\n")
    span = _block_lines(lines)
    if span is None:  # unreachable: parse_manifest found exactly one
        raise ManifestError("the originals block vanished between parse and rewrite")
    start, end = span
    merged = [*existing, *added]
    rewritten = [*lines[:start], render_manifest(merged), *lines[end + 1:]]
    return checked_body("\n".join(rewritten), merged)


#: The first line of the body a THEME tracker is read as (theme-medium-trackers PR 2).
THEME_BODY_HEADING = "Counted sections of this theme tracker (before its first seal):"
_THEME_ROW_RE = SECTION_ROW_RE  # one row grammar: an unreadable section's row carries its reason
_SECTION_SHA_LINE_RE = re.compile(r"(?im)^[ \t]*\*\*Source SHA:\*\*[^\n]*$")
_THEME_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*$")


def _theme_finding_text(text: str) -> str:
    """Keep the original records from every round. A LOW block (``heading_kind``, hstack#5769) is advisory."""
    kept: list[str] = []
    low_level: int | None = None
    fence = ""
    for line in _outside_closed_proposals(text):
        heading = None if fence else _THEME_HEADING.match(line)
        if heading:
            level, kind = len(heading[1]), heading_kind(heading[2])
            if kind is False:
                if low_level is None:
                    kept.append(line)  # close the preceding record before dropping this block
                low_level = level if low_level is None else min(low_level, level)  # a nested one keeps the outer
            elif low_level is not None and (kind is True or level <= low_level):
                low_level = None
        if low_level is None:
            kept.append(line)
        fence = fence_after(line, fence)
    return "\n".join(kept)


def section_originals(section: Section, ordinal: int) -> list[Original]:
    """Section *ordinal*'s originals ``<ordinal>.<n>``: its MEDIUM records after the Source SHA line, closed fix
    proposals left out (their code is not a record), every record matching a finding-opener line or refused. A section
    of numbered items only and one mixing them with bracket records both keep every finding."""
    sha_line = _SECTION_SHA_LINE_RE.search(section.body)
    if sha_line is None:
        raise ManifestError(f"section {ordinal} (parent #{section.parent}) carries no **Source SHA:** line")
    where = f"section {ordinal} (parent #{section.parent}, Source SHA {section.source_sha[:12]})"
    findings = _theme_finding_text(section.body[sha_line.end():])
    spans = finding_record_spans(findings)
    try:  # its numbered ``N. ... `<file>[:<line>]` ...`` items, alone (QTP #23136, hstack#5769) or beside records
        beside = numbered_beside(findings, spans) if spans else Beside()
        numbered = [] if spans else numbered_records(findings, path_only=True)
    except ValueError as exc:
        raise ManifestError(f"{where}: {exc}") from exc
    return [{"id": f"{ordinal}.{n}", "file": path, "line": line, "text": text} for n, (path, line, text)
            in enumerate(numbered, start=1)] or _record_originals(findings, ordinal, None, where, beside)


def theme_tracker_body(
    comment_bodies: Sequence[str], *, limit: int | None = BODY_BYTE_LIMIT, lenient: bool = False
) -> str:
    """A theme tracker's body: its sections counted before the first seal (*comment_bodies* in posting order) and
    their originals manifest; with no counted section, no manifest (nothing to grade, so no deferral). *limit*
    ``None`` reads a whole theme tracker of any size (hstack#5669): the review limit binds a follow-up's SCOPED
    material (``_theme_inventory_scope.theme_scope``) and each section alone (the writer), never the tracker.
    *lenient* (a whole-tracker read) marks a section that cannot be read instead of refusing (``section_rows``)."""
    try:
        sections, _sealed_by = counted_sections(comment_bodies)
    except ThemeSectionError as exc:
        raise ManifestError(f"theme tracker sections refused: {exc}") from exc
    if not sections:
        return f"{THEME_BODY_HEADING}\n- none\n"
    rows, originals = section_rows(sections, section_originals, lenient=lenient)
    body = f"{THEME_BODY_HEADING}\n" + "\n".join(rows) + f"\n\n{render_manifest(originals)}\n"
    size = len(body.encode("utf-8"))
    if limit is not None and size > limit:
        raise ManifestError(f"the theme section(s) hold {len(originals)} original(s), {size} bytes, over the "
                            f"{limit}-byte review limit; split the finding records across parents or fix in place")
    return checked_body(body, originals, limit)


def theme_comments_body(comments: Sequence[Mapping[str, object]], permission_for: Callable[[str], str],
                        void: frozenset[int] = frozenset()) -> str:
    """:func:`theme_tracker_body` of ``gh issue view --json comments`` rows, writer-checked (``writer_checked_bodies``)
    and lenient (an unreadable section blocks only a scope holding it), read past the seals of the *void* PRs. Read a
    live tracker through ``_theme_void_bodies.void_checked_theme_body``, which finds them (hstack#6785)."""
    try:
        bodies = [s.body for s in counted_sections(writer_checked_bodies(comments, permission_for, void), void)[0]]
    except ThemeSectionError as exc:
        raise ManifestError(str(exc)) from exc
    return theme_tracker_body(bodies, limit=None, lenient=True)


def theme_body_parents(body: str) -> list[int]:
    """The parent PRs of a :func:`theme_tracker_body`, one per counted section, deduplicated and sorted."""
    return sorted({int(m.group(2)) for line in body.splitlines() if (m := _THEME_ROW_RE.match(line))})
