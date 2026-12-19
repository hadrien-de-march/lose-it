"""Reading the latest Agent Review verdict into REDIRECT_TO_HSTACK findings.

Split out of ``hstack-sync-review-feedback.py``, which re-exports every name
here. Parsing, channel decoding and per-entry lossiness live in
``redirect_entry_ingest`` (hstack#1616), the one ingest the merge gate reads
too; this module adds only what is the filer's own: choosing the latest verdict
for the head, refusing an incomplete body, and warning about lossy titles.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass

from redirect_entry_ingest import (
    RedirectEntry,
    entries_omitted_marker,
    parse_redirect_entries,
    title_channels_dropped_marker,
)

REVIEW_SHA_RE = re.compile(r"^\*\*SHA:\*\*\s*`([0-9a-f]+)`$", re.MULTILINE)
AGENT_REVIEW_BOT_LOGINS = {"github-actions[bot]", "github-actions"}


@dataclass(frozen=True)
class Finding:
    severity: str
    entry_index: int
    path: str
    title: str
    description: str
    source: str
    # True when the verdict comment dropped the exact-bytes title channels, so
    # ``title`` came from the lossy rendered cell rather than the reviewer bytes.
    title_from_lossy_cell: bool = False


def lossy_title_warning(findings: list[Finding], marker: str, source: str) -> str | None:
    """The stderr line for a body that dropped title channels, or ``None``.

    hstack#1507 round 26 MEDIUM. The drop marker is BODY-WIDE, so this used to
    say "every title filed from it is the LOSSY rendered cell" and "each issue
    created by this run records that" -- both false on a MIXED body. An entry
    whose title was empty, or one the per-title bound withheld, carries no
    exact-bytes channel for its OWN stated reason; ``title_from_lossy_cell`` is
    deliberately false for it and its issue deliberately omits the disclosure.
    Blaming the aggregate sizing for those entries names the wrong cause on the
    operator's console, exactly as it did in the issue body two rounds ago.

    So the counts come from the per-entry provenance the producer stated, not
    from the presence of the body-wide marker. When every entry has a stated
    reason of its own, NO title was recovered lossily and there is nothing to
    warn about -- the marker alone is not a warning.
    """
    affected = [finding.entry_index for finding in findings if finding.title_from_lossy_cell]
    if not affected:
        return None
    exempt = len(findings) - len(affected)
    scope = (
        f"{len(affected)} of {len(findings)} entries (entry "
        + ", ".join(str(index) for index in affected)
        + ")"
    )
    exemption = (
        ""
        if not exempt
        else (
            f" The other {exempt} carry no exact-bytes channel for their own "
            "producer-stated reason -- an empty reviewer title, or one the "
            "per-title bound withheld -- so their titles are NOT affected by "
            "the size drop and their issues deliberately omit the disclosure."
        )
    )
    return (
        "hstack-sync-review-feedback: WARNING: the Agent Review body of this "
        f"head dropped the exact-bytes suggested-issue title channels for size ({marker}), "
        f"so the titles of {scope} are the LOSSY rendered cell and may differ "
        f"from what the reviewer wrote. Those issues record it.{exemption} "
        f"Source: {source}."
    )


def refuse_omitted_entries(body: str, source: str) -> None:
    """Raise if the verdict comment admits it does not carry every entry.

    Raised BEFORE a single Finding is built, so no issue is created and no audit
    comment is posted from an incomplete body (hstack#1507 round 13): the audit
    comment is what the merge gate reads as proof that every redirect was filed.
    """
    omitted = entries_omitted_marker(body)
    if not omitted:
        return
    raise RuntimeError(
        "the Agent Review body of this head omits REDIRECT_TO_HSTACK entries "
        "because the assembled verdict comment exceeded the GitHub comment "
        f"limit ({omitted}), so it does NOT carry every "
        "canonical candidate of this review. Filing from it would create "
        "issues for a SUBSET and post an audit comment claiming the whole "
        f"set was filed. Nothing was filed. Source: {source}. Every omitted "
        "entry is in the runner log of that review, one line each."
    )


def _finding(entry: RedirectEntry, source: str) -> Finding:
    return Finding(
        severity="REDIRECT_TO_HSTACK",
        entry_index=entry.entry_index,
        path=entry.path,
        title=entry.title,
        description=entry.description,
        source=source,
        title_from_lossy_cell=entry.title_from_lossy_cell,
    )


def parse_redirect_findings(body: str, source: str) -> list[Finding]:
    """The findings to file, read through the ONE ingest the merge gate reads too.

    Parsing, channel decoding and per-entry lossiness all live in
    ``redirect_entry_ingest.parse_redirect_entries`` (hstack#1616); this adds
    only what is the filer's own: the refusal of an incomplete body and the
    runner-log warning about lossy titles.
    """
    refuse_omitted_entries(body, source)
    findings = [_finding(entry, source) for entry in parse_redirect_entries(body, source)]
    # Not a refusal: every entry is present, so the set is complete. It is the
    # FIDELITY of each title that degraded, and that is disclosed rather than
    # made fatal (hstack#1507 round 19). AFTER the entries are built, because the
    # warning names WHICH of them the drop affected (round 26).
    dropped = title_channels_dropped_marker(body)
    if dropped:
        warning = lossy_title_warning(findings, dropped, source)
        if warning is not None:
            print(warning, file=sys.stderr)
    return findings


def body_targets_head_sha(body: str, head_sha: str) -> bool:
    if not head_sha:
        return True
    match = REVIEW_SHA_RE.search(body)
    return match is not None and match.group(1) == head_sha


def comment_author_login(item: dict[str, object]) -> str:
    user = item.get("user")
    if isinstance(user, dict):
        login = user.get("login")
        if isinstance(login, str):
            return login
    author = item.get("author")
    if isinstance(author, dict):
        login = author.get("login")
        if isinstance(login, str):
            return login
    return ""


def is_agent_review_feedback(item: dict[str, object], body: str) -> bool:
    return (
        body.lstrip().startswith("## Agent Review")
        and comment_author_login(item) in AGENT_REVIEW_BOT_LOGINS
    )


def flatten_issue_comment_pages(payload: object) -> list[dict[str, object]]:
    comments: list[dict[str, object]] = []
    if not isinstance(payload, list):
        return comments
    for page in payload:
        if isinstance(page, list):
            for item in page:
                if isinstance(item, dict):
                    comments.append(item)
        elif isinstance(page, dict):
            comments.append(page)
    return comments


def _candidate_timestamp(item: dict[str, object], *keys: str) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def extract_findings(pr: dict[str, object], include_low: bool) -> list[Finding]:
    head_sha = str(pr.get("headRefOid") or "")
    bodies: list[tuple[str, int, str, str]] = []
    source_index = 0
    for review in pr.get("latestReviews") or []:
        if not isinstance(review, dict):
            continue
        body = str(review.get("body") or "")
        if is_agent_review_feedback(review, body) and body_targets_head_sha(body, head_sha):
            submitted_at = _candidate_timestamp(review, "submittedAt")
            source = f"review submitted {submitted_at or '<unknown time>'}"
            bodies.append((submitted_at, source_index, body, source))
            source_index += 1
    for comment in pr.get("comments") or []:
        if not isinstance(comment, dict):
            continue
        body = str(comment.get("body") or "")
        if is_agent_review_feedback(comment, body) and body_targets_head_sha(body, head_sha):
            created_at = _candidate_timestamp(comment, "createdAt", "created_at")
            source = f"comment created {created_at or '<unknown time>'}"
            bodies.append((created_at, source_index, body, source))
            source_index += 1

    if not bodies:
        return []
    bodies.sort(key=lambda record: (record[0], record[1]))
    _timestamp, _index, latest_body, latest_source = bodies[-1]

    return parse_redirect_findings(latest_body, latest_source)
