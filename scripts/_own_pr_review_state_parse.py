"""Verdict BODY parsing for ``own_pr_review_state.py``: severity counts and labels.

Split out of ``own_pr_review_state.py`` (hstack#1489); that module re-exports
every name a caller or test reads from it. Everything here reads one verdict
body; which publication IS the verdict lives in
``_own_pr_review_state_locate.py``.
"""

from __future__ import annotations

import re
from typing import Any, Dict  # noqa: UP035 -- JsonObject is evaluated at import, on Python 3.8 (hstack#5520)

#: A decoded ``gh`` JSON object (a PR payload, a comment, a review).
JsonObject = Dict[str, Any]  # noqa: UP006 -- the review runner may run Python 3.8

# Headers as written by ``.github/workflows`` and the agent-review post step.
_SHA_RE = re.compile(r"\*\*SHA:\*\*\s*`([0-9a-f]+)`")
_HIGH_HEADER_RE = re.compile(r"^### HIGH \((\d+)\)", re.MULTILINE)
_MEDIUM_HEADER_RE = re.compile(r"^### MEDIUM \((\d+)\)", re.MULTILINE)
_LOW_HEADER_RE = re.compile(r"^### LOW \((\d+)\)", re.MULTILINE)
_DESIGN_CONFLICT_HEADER_RE = re.compile(
    r"^### DESIGN_CONFLICT \((\d+)\)", re.MULTILINE
)
# Any canonical severity header. Used to tell a SECTIONED body carrying other
# severities from an unsectioned cross-link, which are read differently.
_ANY_SEVERITY_HEADER_RE = re.compile(
    r"^### (?:DESIGN_CONFLICT|HIGH|MEDIUM|LOW)\b", re.MULTILINE
)
# Section headers WITHOUT the count. The counted forms above validate a
# VERDICT structure, where a missing count really is malformed. A CROSS-LINK is
# written by a producer that emits a bare severity header, and requiring the
# count there made the section unfindable: extraction fell through to the
# unsectioned path, which then saw a severity header and returned nothing -- so
# a stale cross-link carrying real findings read as INCOMPARABLE and routed to
# re-stamp instead of the repeat-deferral escalation (review round 14 on
# hstack#1585).
_MEDIUM_SECTION_RE = re.compile(r"^### MEDIUM\b", re.MULTILINE)
_LOW_SECTION_RE = re.compile(r"^### LOW\b", re.MULTILINE)
_INFRASTRUCTURE_TITLE_RE = re.compile(r"^## Agent Review . INFRASTRUCTURE")
# The ``**Verdict:** <LABEL> — findings=N`` line. The first token is the verdict
# label (PASS / FAIL / INFRASTRUCTURE), surfaced when reporting that a PR's
# latest verdict is STALE relative to its current head SHA.
_VERDICT_LABEL_RE = re.compile(r"^\*\*Verdict:\*\*\s*(\S+)", re.MULTILINE)
_VERDICT_RECORD_RE = re.compile(
    r"^\*\*Verdict:\*\*\s*\*{0,2}([A-Za-z_]+)\*{0,2}\s+[—-]\s*findings=(\d+)\b",
    re.MULTILINE,
)
_REQUIRED_FINDING_HEADERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("DESIGN_CONFLICT", _DESIGN_CONFLICT_HEADER_RE),
    ("HIGH", _HIGH_HEADER_RE),
    ("MEDIUM", _MEDIUM_HEADER_RE),
    ("LOW", _LOW_HEADER_RE),
)
# QTP publishes its automated verdict with ``gh pr review --comment`` rather
# than an issue comment. The body carries ``Reviewed SHA`` and inline severity
# tags instead of canonical section-count headers.
_AUTOMATED_REVIEW_HEADER_RE = re.compile(
    r"^Automated [\w-]+/[\w-]+ review for #\d+", re.MULTILINE
)
_AUTOMATED_REVIEW_SHA_RE = re.compile(
    r"Reviewed SHA:\s*`([0-9a-f]{7,40})`"
)
_AUTOMATED_REVIEW_VERDICT_RE = re.compile(
    r"^\s*Verdict:\s*\*\*(FAIL|PASS)\*\*", re.MULTILINE
)
_AUTOMATED_INLINE_FINDING_RE = re.compile(
    r"^\s*(?:-\s+)?\[(DESIGN[_ ]CONFLICT|HIGH|MEDIUM|LOW)\](?:\s+|$)(.*)$",
    re.IGNORECASE,
)
_TRUSTED_AGENT_REVIEW_LOGINS = {"github-actions[bot]", "github-actions"}


def is_automated_review_body(body: str) -> bool:
    """True for the automated PR-review shape (inline ``- [SEVERITY]`` tags).

    ONE predicate for every site that must pick a parser for a verdict body --
    the locator, the counts, the citations, and any tool acting on the
    verdict -- so none of them can disagree about which shape a body is.
    """
    return _AUTOMATED_REVIEW_HEADER_RE.match(body.lstrip()) is not None


def _count(pat: re.Pattern[str], body: str) -> int:
    match = pat.search(body)
    return int(match.group(1)) if match is not None else 0


def _establishes_findings(body: str) -> bool:
    """True when a verdict carries a HIGH, MEDIUM or DESIGN_CONFLICT finding.

    The classifier's unit of the hstack#1798 rule; the merge gate counts the
    same three severities with its own parser (``_verdict_blocking_counts`` in
    ``guarded-gh-pr-merge.sh``). LOW is advisory, so a LOW-only verdict
    establishes nothing a later PASS could erase. WHETHER earlier findings
    survive a later clean verdict of the same head is decided by ONE function,
    which hstack's own merge gate calls too, ``same_head_findings_survive`` in
    ``_own_pr_review_state_records.py``: they survive a re-review of the same
    PR body, and a re-review of a changed body replaces them.
    """
    counts = _review_counts(body)
    return any(counts[key] > 0 for key in ("high", "medium", "design_conflict"))


def _verdict_label(body: str) -> str:
    """Extract the verdict label (first token after ``**Verdict:**``)."""
    match = _VERDICT_LABEL_RE.search(body)
    if match is None:
        match = _AUTOMATED_REVIEW_VERDICT_RE.search(body)
    return match.group(1) if match is not None else "UNKNOWN"


def _automated_inline_findings(body: str) -> list[tuple[str, str]]:
    """Parse QTP findings whose severity is the structured leading tag.

    Severity-looking tokens inside the description are ordinary prose and
    cannot change own-pr routing. The normalized tuple is shared by count and
    citation extraction so those two policy inputs cannot disagree.
    """

    findings: list[tuple[str, str]] = []
    for line in body.splitlines():
        tagged = _AUTOMATED_INLINE_FINDING_RE.match(line)
        if tagged is None:
            continue
        severity = tagged.group(1).upper().replace(" ", "_")
        findings.append((severity, tagged.group(2).strip()))
    return findings


def _inline_counts(findings: list[tuple[str, str]]) -> dict[str, int]:
    """Per-severity tally of parsed inline ``[SEVERITY]`` findings."""
    return {
        "high": sum(severity == "HIGH" for severity, _ in findings),
        "medium": sum(severity == "MEDIUM" for severity, _ in findings),
        "low": sum(severity == "LOW" for severity, _ in findings),
        "design_conflict": sum(
            severity == "DESIGN_CONFLICT" for severity, _ in findings
        ),
    }


def _review_counts(body: str) -> dict[str, int]:
    if is_automated_review_body(body):
        return _inline_counts(_automated_inline_findings(body))
    return {
        "high": _count(_HIGH_HEADER_RE, body),
        "medium": _count(_MEDIUM_HEADER_RE, body),
        "low": _count(_LOW_HEADER_RE, body),
        "design_conflict": _count(_DESIGN_CONFLICT_HEADER_RE, body),
    }


def _structured_current_review_counts(body: str, head_sha: str) -> dict[str, int]:
    """Parse a current-head verdict without treating truncation as a clean pass."""

    if is_automated_review_body(body):
        return _inline_counts(_validated_automated_findings(body, head_sha))

    verdict = _validated_verdict_record(body, head_sha)
    counts = _validated_section_counts(body, head_sha)
    expected_total = int(verdict.group(2))
    observed_total = sum(counts.values())
    if expected_total != observed_total:
        raise ValueError(
            f"current-head Agent Review for HEAD {head_sha[:12]} is malformed: "
            f"**Verdict:** declares findings={expected_total}, but severity "
            f"headers sum to {observed_total}"
        )
    return counts


def _validated_automated_findings(body: str, head_sha: str) -> list[tuple[str, str]]:
    """The inline findings of an automated review, or ``ValueError`` naming the malformation."""
    verdicts = list(_AUTOMATED_REVIEW_VERDICT_RE.finditer(body))
    if len(verdicts) != 1:
        qualifier = "missing" if not verdicts else "duplicate"
        raise ValueError(
            f"current-head automated review for HEAD {head_sha[:12]} is "
            f"malformed: {qualifier} `Verdict: **PASS|FAIL**` record "
            f"(found {len(verdicts)}, expected exactly 1)"
        )
    verdict = verdicts[0]
    findings = _automated_inline_findings(body)
    empty_severities = [severity for severity, finding in findings if not finding]
    if empty_severities:
        raise ValueError(
            f"current-head automated review for HEAD {head_sha[:12]} is "
            "malformed: empty structured finding record(s) for "
            + ", ".join(empty_severities)
        )
    if verdict.group(1) == "FAIL" and not findings:
        raise ValueError(
            f"current-head automated review for HEAD {head_sha[:12]} is "
            "malformed: FAIL verdict with no structured finding records"
        )
    return findings


def _validated_verdict_record(body: str, head_sha: str) -> re.Match[str]:
    """The canonical ``**Verdict:** <LABEL> — findings=N`` record, or ``ValueError``."""
    verdict = _VERDICT_RECORD_RE.search(body)
    if verdict is None:
        raise ValueError(
            f"current-head Agent Review for HEAD {head_sha[:12]} is malformed: "
            "missing **Verdict:** <PASS|FAIL|INFRASTRUCTURE> — findings=N"
        )
    verdict_label = verdict.group(1).upper()
    if verdict_label not in {"PASS", "FAIL", "INFRASTRUCTURE"}:
        raise ValueError(
            f"current-head Agent Review for HEAD {head_sha[:12]} is malformed: "
            f"unsupported verdict label {verdict.group(1)!r}"
        )
    return verdict


def _validated_section_counts(body: str, head_sha: str) -> dict[str, int]:
    """Exactly one counted header per severity, or ``ValueError`` naming each bad one."""
    malformed_headers: list[str] = []
    counts: dict[str, int] = {}
    for section, pattern in _REQUIRED_FINDING_HEADERS:
        matches = pattern.findall(body)
        if len(matches) != 1:
            qualifier = "missing" if not matches else "duplicate"
            malformed_headers.append(f"{qualifier} {section}")
            continue
        key = "design_conflict" if section == "DESIGN_CONFLICT" else section.lower()
        counts[key] = int(matches[0])
    if malformed_headers:
        raise ValueError(
            f"current-head Agent Review for HEAD {head_sha[:12]} is malformed: "
            "required severity headers are invalid ("
            + ", ".join(malformed_headers)
            + ")"
        )
    return counts
