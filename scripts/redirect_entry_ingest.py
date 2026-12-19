"""The ONE ingest of REDIRECT_TO_HSTACK entries out of a verdict comment (hstack#1616).

Two programs read the reviewer-controlled values an Agent Review verdict comment
carries in its REDIRECT_TO_HSTACK section:

* ``hstack-sync-review-feedback.py`` files one upstream issue per entry; and
* ``guarded-gh-pr-merge.sh`` verifies those issues exist before it permits a
  sync merge.

Each used to carry its OWN entry parser, title-channel decoder, safe-form
encoder and issue-body matcher, held in step only by tests that compared their
source text. hstack#1616 records what that shape costs: the pairs drifted (the
dedup search read a raw title the body writer had encoded), and when they did
agree they could agree on a value neither was given (both invented the same
``<unknown>`` path). A cross-check between two readers cannot catch the second
kind, because it compares the readers to each other.

So both programs load THIS file and nothing is left to hold in step. Every
value it returns has been validated here, once:

* a malformed comment raises ``RuntimeError`` naming the offending line, and no
  reader falls back to a placeholder of its own;
* a reader never re-parses, re-encodes or re-splits a value this module handed
  it -- the entry path is the producer's encoded form, the title is the exact
  bytes of the reviewer (or the rendered cell when the producer states it could
  not carry them), and the description is the rendered rationale cell.

Stdlib only, no side effects at import. The merge gate loads it with
``importlib.util.spec_from_file_location`` from the directory the gate lives in;
the filer imports it from its own directory. Neither reads it from ``sys.path``.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass
from typing import Protocol

# Exactly what agent-review.sh writes. The merge gate also counts entries off
# this header, so the count and the parse read one pattern.
SECTION_HEADER_RE = re.compile(r"^### REDIRECT_TO_HSTACK \((\d+)\)", re.MULTILINE)
# hstack#1507 round 12: the MARKER decides a channel is PRESENT, the strict
# pattern decides only whether its payload is USABLE, so a corrupt channel
# refuses instead of masquerading as an entry that never had one. The payload
# must be non-empty: the producer emits no channel for an empty title.
TITLE_CHANNEL_MARKER_RE = re.compile(r"^<!--\s*hstack:redirect-suggested-issue-title-b64\b")
TITLE_CHANNEL_RE = re.compile(
    r"^<!--\s+hstack:redirect-suggested-issue-title-b64\s+([A-Za-z0-9+/]+={0,2})\s+-->$"
)
# hstack#1507 round 13: the producer dropped entries for size. A body carrying
# this marker does not vouch for every entry of its review; both callers refuse.
ENTRIES_OMITTED_RE = re.compile(r"^<!--\s*hstack:redirect-entries-omitted\b.*$", re.MULTILINE)
# hstack#1507 round 19: every entry is present but the exact-bytes title
# channels were dropped for size, so channel-less titles are the lossy cell.
TITLE_CHANNELS_DROPPED_RE = re.compile(
    r"^<!--\s*hstack:redirect-title-channels-dropped\b.*$", re.MULTILINE
)
# The producer statement of WHY an entry carries no channel (hstack#1507 rounds
# 21 and 25). Read from these out-of-band lines, never inferred from the cell,
# which is reviewer-controlled text describing itself.
TITLE_ABSENCE_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("withheld", re.compile(r"^<!--\s*hstack:redirect-title-withheld\s*-->$")),
    ("empty", re.compile(r"^<!--\s*hstack:redirect-title-empty\s*-->$")),
)
NO_TITLE_PLACEHOLDER = "[canonical] (no title)"
# The rendered cell is ``<rationale> — suggested issue: `<title>``` and the
# title span is ANCHORED AT THE END. agent-review.sh ``_label`` guarantees the
# title holds no backtick, so the last one-backtick span is the title and
# nothing in the rationale can end it early. The rationale is a code span of
# reviewer prose, and it can itself contain the words "— suggested issue:";
# splitting at the FIRST separator (what the merge gate used to do) cut such a
# rationale short, and the gate then refused the issue the filer had filed.
_ENTRY_TEXT_RE = re.compile(
    r"^(?P<rationale>.*?)(?:\s+(?:-|--|—)\s+suggested issue:\s+`(?P<title>[^`]+)`)?$"
)
_BULLET_RE = re.compile(r"\[([^\]]+)\]\s*(.*)$")


@dataclass(frozen=True)
class RedirectEntry:
    """One REDIRECT_TO_HSTACK entry, validated and normalised once."""

    entry_index: int
    path: str
    title: str
    description: str
    # The comment dropped the title channels for size AND this entry had one to
    # lose, so ``title`` is the lossy rendered cell (hstack#1507 round 27).
    title_from_lossy_cell: bool


class EntryFields(Protocol):
    """What the issue-body matcher reads off an entry (the filer's Finding too)."""

    @property
    def entry_index(self) -> int: ...
    @property
    def path(self) -> str: ...
    @property
    def title(self) -> str: ...
    @property
    def description(self) -> str: ...


def compact_space(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def title_channel_value(line: str) -> str | None:
    """The exact reviewer title carried on ``line``, or ``None`` when it is not a channel."""
    if TITLE_CHANNEL_MARKER_RE.match(line) is None:
        return None
    match = TITLE_CHANNEL_RE.match(line)
    if match is None:
        raise RuntimeError(
            "REDIRECT_TO_HSTACK suggested-issue title channel is present but "
            f"carries no usable base64 payload: {line!r}"
        )
    try:
        return base64.b64decode(match.group(1), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise RuntimeError(
            "REDIRECT_TO_HSTACK suggested-issue title channel is not decodable "
            f"base64 UTF-8: {line!r} ({exc})"
        ) from exc


def title_absence_reason(line: str) -> str | None:
    """Which producer marker ``line`` is, of the reasons an entry carries no channel."""
    for reason, pattern in TITLE_ABSENCE_MARKERS:
        if pattern.match(line):
            return reason
    return None


def split_entry_bullet(line: str, source: str) -> tuple[str, str]:
    """``(path, text)`` for one ``- [path] text`` bullet; the path VERBATIM.

    The path is already the body representation: agent-review.sh
    ``_encode_for_body`` encoded it, so encoding it again is the hstack#1507
    round-25 double encode. A bullet with no bracketed field is REFUSED
    (round 27): substituting a placeholder records a location no reviewer wrote.
    agent-review.sh renders the field on every entry and writes
    ``(unspecified)`` when the reviewer named no file, so nothing legitimate
    reaches the refusal.
    """
    match = _BULLET_RE.match(line[2:].strip())
    if match is None:
        raise RuntimeError(
            "a REDIRECT_TO_HSTACK entry line carries no bracketed [path] location "
            "field, so there is no location to file or verify the upstream issue "
            "against, and a placeholder would record a location the reviewer never "
            f"wrote. Offending line: {line!r}. Source: {source}. agent-review.sh "
            "renders every entry as '- [<location>] <rationale>', so this is a "
            "malformed verdict comment, and nothing is filed or verified from it."
        )
    return match.group(1), match.group(2).strip()


def split_entry_text(text: str, exact_title: str | None) -> tuple[str, str]:
    """``(rationale, title)`` for one bullet; the channel title wins when present.

    Both are whitespace-compacted: a GitHub issue title is one line, and the
    issue body stores each field on one line so the matcher can terminate it.
    """
    match = _ENTRY_TEXT_RE.match(text)
    if match is None:
        raise RuntimeError(f"a REDIRECT_TO_HSTACK entry text spans lines: {text!r}")
    rationale = compact_space(match.group("rationale") or text)
    if exact_title is not None:
        return rationale, compact_space(exact_title) or NO_TITLE_PLACEHOLDER
    return rationale, compact_space(match.group("title") or rationale or NO_TITLE_PLACEHOLDER)


@dataclass
class _EntryLine:
    """One bullet plus the ONE provenance row the producer emits after it."""

    path: str
    text: str
    exact_title: str | None = None
    absence_reason: str | None = None


def _owner(entries: list[_EntryLine], line: str, what: str) -> _EntryLine:
    """The entry a provenance row belongs to: the one before it, which has none yet.

    agent-review.sh emits EXACTLY ONE of the three rows (channel, title-withheld,
    title-empty) per entry, and the size-drop rung removes channels without
    adding any. A row with no entry before it, or a second row for one entry, is
    therefore a malformed comment and is refused rather than resolved.
    """
    if not entries:
        raise RuntimeError(f"REDIRECT_TO_HSTACK {what} appeared before any entry line: {line!r}")
    owner = entries[-1]
    if owner.exact_title is not None or owner.absence_reason is not None:
        raise RuntimeError(
            f"two REDIRECT_TO_HSTACK provenance rows for one entry; the second is a {what}: {line!r}"
        )
    return owner


def entry_lines(section: str, source: str) -> list[_EntryLine]:
    """Every entry of one section, with the provenance row that follows it."""
    entries: list[_EntryLine] = []
    for raw_line in section.splitlines():
        line = raw_line.strip()
        reason = title_absence_reason(line)
        if reason is not None:
            _owner(entries, line, f"title-{reason} marker").absence_reason = reason
            continue
        exact = title_channel_value(line)
        if exact is not None:
            _owner(entries, line, "suggested-issue title channel").exact_title = exact
            continue
        if line.startswith("- "):
            entries.append(_EntryLine(*split_entry_bullet(line, source)))
    return entries


def section_bodies(body: str) -> list[str]:
    """The text of each REDIRECT_TO_HSTACK section, header line excluded."""
    matches = list(SECTION_HEADER_RE.finditer(body))
    sections: list[str] = []
    for pos, match in enumerate(matches):
        header_end = body.find("\n", match.end())
        start = len(body) if header_end == -1 else header_end + 1
        end = matches[pos + 1].start() if pos + 1 < len(matches) else len(body)
        sections.append(body[start:end])
    return sections


def entries_omitted_marker(body: str) -> str:
    """The verbatim omission marker line, or ``""`` when the body carries every entry."""
    match = ENTRIES_OMITTED_RE.search(body)
    return match.group(0).strip() if match else ""


def title_channels_dropped_marker(body: str) -> str:
    """The verbatim channel-drop marker line, or ``""`` when no channel was dropped."""
    match = TITLE_CHANNELS_DROPPED_RE.search(body)
    return match.group(0).strip() if match else ""


def parse_redirect_entries(body: str, source: str) -> list[RedirectEntry]:
    """Every REDIRECT_TO_HSTACK entry of ``body``, numbered from 1 across sections.

    Lossiness is PER ENTRY: only an entry with no channel AND no producer-stated
    reason lost its channel to the size drop (hstack#1507 rounds 21, 25, 27).
    """
    dropped = bool(title_channels_dropped_marker(body))
    entries: list[RedirectEntry] = []
    for section in section_bodies(body):
        for line in entry_lines(section, source):
            rationale, title = split_entry_text(line.text, line.exact_title)
            stated = line.exact_title is not None or line.absence_reason is not None
            entries.append(
                RedirectEntry(
                    entry_index=len(entries) + 1,
                    path=line.path,
                    title=title,
                    description=rationale,
                    title_from_lossy_cell=dropped and not stated,
                )
            )
    return entries


# THE INVARIANT: what the matcher sees and what a human reads in the issue body
# must be the same thing. A raw title carrying ``<details><summary>`` hid the
# finding detail from every reader while a raw-bytes matcher still matched
# (hstack#1507 round 20). Percent-encoding renders as the literal characters it
# is made of, and ``%`` is in the set, so the encoding is INJECTIVE.
TITLE_BODY_UNSAFE_CHARS = "%<>&[]" + chr(96) + chr(92) + "\r\n\t"
TITLE_BODY_UNSAFE_RE = re.compile("[" + re.escape(TITLE_BODY_UNSAFE_CHARS) + "]")
# Line 0 of every issue body the filer writes, before any interpolated field:
# a position reviewer content cannot occupy (hstack#1507 rounds 23 and 24).
ISSUE_BODY_ENCODING_MARKER = "<!-- hstack:issue-body-encoding v1 -->"
ENTRY_OPENING_LINE = "Consumer-surfaced Agent Review finding from a HStack propagation PR."  # line 1 of each entry


def encode_title_for_body(raw: str) -> str:
    """The ONE safe representation of a suggested-issue title inside an issue body."""
    return TITLE_BODY_UNSAFE_RE.sub(lambda m: f"%{ord(m.group()):02X}", raw)


def issue_body_is_tagged(body: str) -> bool:
    """Whether ``body`` declares the v1 encoding, decided by POSITION, never by search."""
    return body.split("\n", 1)[0].strip() == ISSUE_BODY_ENCODING_MARKER


def issue_body_title_form(body: str, title: str) -> str:
    """How ``body`` spells a TITLE: encoded when tagged, raw when legacy.

    Scoped to the title: it is the one field that reaches a consumer RAW, on
    the base64 channel. The path arrives already encoded and is matched
    verbatim (hstack#1507 round 25).
    """
    return encode_title_for_body(title) if issue_body_is_tagged(body) else title


def issue_body_detail(entry: EntryFields) -> str:
    """The ``Finding detail`` the filer writes and every matcher looks for."""
    return entry.description or entry.title


def issue_body_carries_entry(body: str, pr_url: str, entry: EntryFields) -> bool:
    """Whether ``body`` is the upstream issue filed for ``entry`` of ``pr_url``.

    Used by the filer's dedup search AND the merge gate, so what one run files
    the next run finds and the gate accepts. Every part is TERMINATED
    (hstack#1507 round 26): a bare containment test is prefix-capable, and a
    title shortened to its own prefix matched the issue filed for the longer
    one. No stored value holds the terminator -- the rationale and title are
    compacted onto one line and the encoder covers CR, LF and TAB.
    """
    parts = [
        f"Source PR: {pr_url}\n" if pr_url else "",
        f"Redirect entry: {entry.entry_index}\n",
        f"Path: `{entry.path}`",
        f"Finding detail:\n{issue_body_detail(entry)}\n",
        f"Finding title: {issue_body_title_form(body, entry.title)}\n",
    ]
    return all(part in body for part in parts if part)


def _marker_led_blocks(text: str) -> list[str]:
    """``text`` cut at each marker line, kept, unless it is the value after ``Finding detail:`` (hstack#4912)."""
    blocks: list[list[str]] = []
    for index, line in enumerate(lines := text.split("\n")):
        if line.strip() == ISSUE_BODY_ENCODING_MARKER and (index == 0 or lines[index - 1] != "Finding detail:"):
            blocks.append([ISSUE_BODY_ENCODING_MARKER])
        elif blocks:
            blocks[-1].append(line)
    return ["\n".join(block) for block in blocks]


def issue_entry_blocks(body: str, comment_bodies: list[str]) -> list[str]:
    """Every text of one upstream issue that may hold a filed entry, one entry per text.

    The issue BODY is one text, as the per-entry issues filed before hstack#4841
    are. A release issue (hstack#4841) holds one consumer section per COMMENT
    and one entry per marker-led block inside it, so each comment is cut at its
    marker lines: the matcher then never joins the path of one entry to the
    index of another. A comment's text before its first marker (the section
    heading) holds no entry. A cut can only SHORTEN a text, so it can never
    make an entry match that the whole comment would not.
    """
    blocks = [body]
    for comment in comment_bodies:
        blocks.extend(_marker_led_blocks(comment))
    return blocks


def issue_carries_entry(blocks: list[str], pr_url: str, entry: EntryFields) -> bool:
    """Whether one block of ``issue_entry_blocks`` is the filing of ``entry`` for ``pr_url``."""
    return any(issue_body_carries_entry(block, pr_url, entry) for block in blocks)


def match_entries_to_blocks(
    blocks: list[str], pr_url: str, entries: list[EntryFields], skip: set[int]
) -> dict[int, int]:
    """Entry position -> the position of the ONE block that files it, each block used at most once.

    A release issue holds several entries of one PR, so each is matched on its
    own (hstack#4841 round 2). ``skip``: positions matched in an earlier issue.
    """
    used: set[int] = set()
    matches: dict[int, int] = {}
    for position, entry in enumerate(entries):
        if position in skip:
            continue
        for block_position, block in enumerate(blocks):
            if block_position not in used and issue_body_carries_entry(block, pr_url, entry):
                used.add(block_position)
                matches[position] = block_position
                break
    return matches


def comment_bodies_or_none(comments: object) -> list[str] | None:
    """The bodies of a ``gh ... --json comments`` list, or ``None`` when any record is unreadable.

    A record that is not an object, or whose ``body`` is missing or not a
    string, is UNREADABLE, never an empty comment (hstack#4841 round 2): read as
    empty, it hides a section the filer would then append twice, and makes the
    gate report a missing entry instead of the malformed record.
    """
    if not isinstance(comments, list):
        return None
    bodies: list[str] = []
    for item in comments:
        body = item.get("body") if isinstance(item, dict) else None
        if not isinstance(body, str):
            return None
        bodies.append(body)
    return bodies
