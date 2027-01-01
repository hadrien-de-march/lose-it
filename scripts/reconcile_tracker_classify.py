#!/usr/bin/env python3
"""Judge ONE deferred finding against a tree: the classifier of the reconciler.

Split out of ``reconcile_deferred_trackers.py`` by RESPONSIBILITY: this module
knows how a finding is quoted and whether its quotation survives in the cited
file, and nothing about ``gh``. Three verdicts and no fourth; every uncertain
case lands in ``UNVERIFIABLE``, because a false resolution is worse than an open
tracker.

Ported from the reference consumer repository; ``#NNNN`` numbers in these
comments are that repository's issues and PRs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

#: A cited path in an agent-review finding: ``- [path/to/file.py:123] text``.
_FINDING_RE = re.compile(r"^-\s*\[([^\]\s]+?)(?::(\d+))?\]\s*(.+)$")

#: A Markdown code span: an opening backtick RUN, content, and a closing run of
#: the SAME length (CommonMark), matched left to right so every span consumes
#: both of its delimiters. A pattern that filtered by content length while
#: matching could skip a short span and then pair that span's CLOSING backtick
#: with the next span's opening one, extracting the prose between them as a
#: "spelling" — absent from the code, so a still-present finding read as a
#: resolution candidate.
_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)([^\n]+?)(?<!`)\1(?!`)")

#: Spellings long enough to be a real code quotation. Short ones (``id``,
#: ``None``) match everywhere and would make every finding look real. Applied
#: to each extracted span, never inside the span pattern.
_SPELLING_MIN, _SPELLING_MAX = 10, 120

_SHA_RE = re.compile(r"\*\*SHA:\*\*\s*`([0-9a-fA-F]{7,40})`")

_SHA_RE = re.compile(r"\A[0-9a-f]{7,40}\Z")

_DOCUMENTY = (".md", ".py", ".sh", ".json", ".yml", ".yaml", ".ts", ".tsx")


class Verdict(StrEnum):
    """What the tree says about one finding. Three states, no fourth."""

    #: A spelling the finding quoted is STILL in the cited file. Real.
    STILL_PRESENT = "still_present"

    #: Every quoted spelling is gone from the cited file. A CANDIDATE for
    #: resolution — never a resolution. Read the code before acting.
    RESOLUTION_CANDIDATE = "resolution_candidate"

    #: Nothing testable: no quoted spelling, an unreadable/absent file, or no
    #: review text. Says "I could not tell", which is not "fixed".
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class FindingCheck:
    """One finding, and what the working tree says about it."""

    tracker: int
    parent: int
    path: str
    verdict: Verdict
    evidence: str
    #: True when a cited file EXISTS but could not be read (permission, I/O,
    #: undecodable bytes): the check is incomplete and the run exits non-zero.
    incomplete: bool = False

    def render(self) -> str:
        return (
            f"#{self.tracker} (parent #{self.parent}) {self.verdict.value}: "
            f"{self.path} — {self.evidence}"
        )


def testable_spellings(text: str) -> list[str]:
    """The quoted spellings worth grepping for, in quotation order.

    Excludes bare SHAs and file paths: neither is a code spelling, and both
    would be absent from the file for reasons that say nothing about the fix.
    """
    out: list[str] = []
    for _delimiter, span in _CODE_SPAN_RE.findall(text):
        cand = span.strip()
        if not _SPELLING_MIN <= len(cand) <= _SPELLING_MAX:
            continue
        if _SHA_RE.match(cand) or cand.endswith(_DOCUMENTY):
            continue
        out.append(cand)
    return out


def _finding_of(line: str) -> tuple[str, str] | None:
    """``(path, text)`` of a finding line, else ``None``.

    A finding starts at column 0. An indented ``- [path] ...`` line is content of the finding above it
    (a line of its proposed fix), so only the end of the line is stripped.
    """
    match = _FINDING_RE.match(line.rstrip())
    return (match.group(1), match.group(3)) if match else None


def parse_findings(review_body: str) -> list[tuple[str, str]]:
    """``(path, text)`` for every MEDIUM finding line in an agent review."""
    out: list[tuple[str, str]] = []
    in_medium = False
    for line in review_body.splitlines():
        if line.startswith("### MEDIUM"):
            in_medium = True
            continue
        if line.startswith("### ") and in_medium:
            break
        if not in_medium:
            continue
        finding = _finding_of(line)
        if finding is not None:
            out.append(finding)
    return out


def parse_tracker_findings(tracker_body: str) -> list[tuple[str, str]]:
    """``(path, text)`` for every ``- [path:line] text`` finding line in a TRACKER body.

    The tracker is the record of what was deferred: the producer copies the
    verdict's finding lines into it under ``## Source MEDIUM findings``, and
    every re-stamp APPENDS its round's lines under ``## Round <k>``. Reading the
    body therefore judges exactly the findings deferred to THIS tracker, across
    every round — the parent's reviews cannot: a later round's review quotes
    different code, and a re-stamp rewrites the old Source SHA in place, so the
    earlier rounds' reviews cannot even be found again.
    """
    out: list[tuple[str, str]] = []
    for line in tracker_body.splitlines():
        finding = _finding_of(line)
        if finding is not None:
            out.append(finding)
    return out


def classify(
    *, tracker: int, parent: int, path: str, text: str, source: str | None,
) -> FindingCheck:
    """Judge ONE finding against the tree. ``source`` is the file's content.

    ``source is None`` means the file could not be read — UNVERIFIABLE, never
    a resolution candidate. A finding whose file vanished may well be fixed,
    but "the file is gone" is a different fact from "the defect is gone", and
    collapsing them is how a false resolution gets filed.
    """
    if source is None:
        return FindingCheck(
            tracker, parent, path, Verdict.UNVERIFIABLE,
            "cited file is absent or unreadable — read the finding by hand",
        )
    spellings = testable_spellings(text)
    if not spellings:
        return FindingCheck(
            tracker, parent, path, Verdict.UNVERIFIABLE,
            "the finding quotes no code spelling to test — read it by hand",
        )
    haystack = normalize(source)
    for spelling in spellings:
        if normalize(spelling) in haystack:
            return FindingCheck(
                tracker, parent, path, Verdict.STILL_PRESENT,
                f"still contains {spelling!r}",
            )
    return FindingCheck(
        tracker, parent, path, Verdict.RESOLUTION_CANDIDATE,
        f"none of {len(spellings)} quoted spelling(s) remain — VERIFY by reading",
    )


def normalize(text: str) -> str:
    """Collapse the differences that are markup, not code.

    A finding quotes prose that has already passed through markdown, so its
    spelling and the file's can differ by decoration alone. Measured on
    tracker #7809: the finding quotes ``db-1 with the new 2200m ceiling``
    while the document reads ``` `db-1` with the new 2200m ceiling ```.
    Exact substring matching called that GONE — a FALSE RESOLUTION CANDIDATE,
    the one direction this tool must not err in.

    So both sides are stripped of backticks and of ALL whitespace before
    comparison — whitespace because a quotation is prose-wrapped while the
    code it quotes is line-broken by a formatter, and neither break is
    evidence of anything.

    Erring here is deliberate and one-directional. A spelling that matches
    too eagerly yields STILL_PRESENT, which leaves a tracker open for a human
    to close. A spelling that matches too strictly yields a false CANDIDATE,
    which invites someone to retire a live defect. Given a choice this
    function takes the first, which is why whitespace goes entirely.

    It deliberately does NOT normalise case or punctuation: those carry
    meaning in code, and erasing them would start matching genuinely
    different constructs.
    """
    return "".join(text.replace("`", "").split())


def _decode_strictly(candidate: Path) -> str | None:
    """The file's text decoded STRICTLY, or ``None`` when it cannot be.

    #7820, tracker #7822: this used to decode with
    ``errors="replace"``. A file carrying invalidly encoded bytes INSIDE a
    quoted spelling would then have that spelling mangled into replacement
    characters, the spelling would look absent, and the finding would be
    reported as ``RESOLUTION_CANDIDATE`` — the one direction this tool must
    never err in.

    A decode failure is UNCERTAINTY, so it is typed as such: ``None`` is what
    ``classify`` routes to ``UNVERIFIABLE``. The CAUSE is kept by
    :func:`read_source_checked`, never discarded.
    """
    return _read_with_cause(candidate)[0]


def _read_with_cause(candidate: Path) -> tuple[str | None, str | None]:
    """``(text, None)``, or ``(None, cause)`` naming why the file could not be read."""
    try:
        return candidate.read_text(encoding="utf-8"), None
    except UnicodeDecodeError as exc:
        return None, f"{candidate} is not valid UTF-8 ({exc})"
    except OSError as exc:
        return None, f"{candidate} could not be read ({exc})"


def read_source(repo_root: Path, path: str) -> str | None:
    """The cited file's text, or ``None`` when it cannot be read.

    Findings cite bare basenames as often as repo paths, so a BARE basename is
    resolved against the tree — but only when it is UNAMBIGUOUS, and never for
    a qualified path that no longer exists. Two files
    sharing a basename would make the check read one and judge the other.
    """
    return read_source_checked(repo_root, path)[0]


def read_source_checked(repo_root: Path, path: str) -> tuple[str | None, str | None]:
    """:func:`read_source` plus the READ FAILURE, if one happened.

    ``(None, None)`` is legitimate uncertainty (no such file, or an ambiguous
    basename); ``(None, cause)`` is a file that exists and could not be read,
    which makes the whole run incomplete.
    """
    direct = repo_root / path
    if direct.is_file():
        return _read_with_cause(direct)
    if "/" in path:
        # A QUALIFIED path that is gone is absent. A unique file elsewhere with
        # the same basename is not evidence that it moved there, and judging it
        # could call the finding resolved.
        return None, None
    matches = [p for p in repo_root.rglob(path) if p.is_file()]
    if len(matches) != 1:
        return None, None
    return _read_with_cause(matches[0])


def render_report(checks: list[FindingCheck], *, tree: str = "not recorded") -> str:
    """The report. Candidates first — they are the only actionable rows."""
    order = [
        Verdict.RESOLUTION_CANDIDATE, Verdict.UNVERIFIABLE, Verdict.STILL_PRESENT,
    ]
    lines = [
        f"reconcile-deferred-trackers: {len(checks)} finding(s) checked",
        f"measured against tree: {tree}",
        "   Every verdict below describes THIS tree only. A checkout behind "
        "main reports fixed findings as still-real.",
        "",
    ]
    for verdict in order:
        rows = [c for c in checks if c.verdict is verdict]
        lines.append(f"## {verdict.value} — {len(rows)}")
        if verdict is Verdict.RESOLUTION_CANDIDATE and rows:
            lines.append(
                "   VERIFY EACH BY READING THE CODE. This tool never resolves a "
                "tracker; a false resolution is worse than an open one."
            )
        lines.extend("   " + row.render() for row in rows)
        lines.append("")
    return "\n".join(lines)
