"""Whether an external party answered a PR escalation (split out of snapshots, which re-exports every
name here; #1489).
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from codex_own_pr.snapshots import PRSnapshot



def _decision_headline_from_first_line(body: str) -> tuple[str, bool] | None:
    """Return ``(headline, malformed)`` for a decision marker on line 1."""
    for raw_line in body.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        malformed = False
        if stripped.startswith(">"):
            malformed = True
            stripped = stripped[1:].strip()
        stripped = re.sub(r"^[*_]{1,2}\s*", "", stripped)
        if not stripped.startswith("USER DECISION REQUIRED"):
            return None
        rest = stripped[len("USER DECISION REQUIRED"):].lstrip()
        rest = re.sub(r"^[*_]{1,2}", "", rest).lstrip()
        if not rest.startswith(":"):
            return None
        rest = rest[1:].strip()
        rest = re.sub(r"^[*_]{1,2}", "", rest).strip()
        rest = re.sub(r"[*_]{1,2}$", "", rest).strip()
        return rest or "(no headline)", malformed
    return None


def _is_quote_only_malformed_decision_body(body: str) -> bool:
    marker = _decision_headline_from_first_line(body)
    if marker is None:
        return False
    _headline, malformed = marker
    if not malformed:
        return False
    return all(
        not line.strip() or line.strip().startswith(">")
        for line in body.splitlines()
    )


def _strip_malformed_quote_prefix(line: str, *, malformed: bool) -> str:
    if not malformed:
        return line
    stripped = line.lstrip()
    if stripped.startswith(">"):
        return stripped[1:].lstrip()
    return line


def _comment_published_at(comment: dict[str, str]) -> str:
    return comment.get("publishedAt", "") or comment.get("updatedAt", "")


def _has_external_response_between(
    snapshot: PRSnapshot,
    after_timestamp: str,
    before_timestamp: str,
) -> bool:
    window_comments = [c for c in snapshot.comments if after_timestamp < _comment_published_at(c) < before_timestamp]
    window_reviews = [r for r in snapshot.reviews if after_timestamp < r.get("submittedAt", "") < before_timestamp]
    window_review_comments = [
        c
        for c in snapshot.review_comments
        if after_timestamp < (c.get("updatedAt", "") or c.get("publishedAt", "")) < before_timestamp
    ]
    return has_external_response_after(
        replace(
            snapshot,
            comments=window_comments,
            reviews=window_reviews,
            review_comments=window_review_comments,
            review_threads=_window_review_threads(snapshot.review_threads, after_timestamp, before_timestamp),
        ),
        after_timestamp,
        "",
    )


def _window_review_threads(
    review_threads: list[dict[str, Any]], after_timestamp: str, before_timestamp: str
) -> list[dict[str, Any]]:
    """The threads with activity strictly inside the window, each cut down to its in-window comments."""
    window_review_threads: list[dict[str, Any]] = []
    for thread in review_threads:
        thread_comments = thread.get("comments")
        if isinstance(thread_comments, list) and thread_comments:
            filtered_comments = [
                c
                for c in thread_comments
                if isinstance(c, dict)
                and after_timestamp
                < (c.get("updatedAt", "") or c.get("publishedAt", ""))
                < before_timestamp
            ]
            if filtered_comments:
                filtered_thread = dict(thread)
                filtered_thread["comments"] = filtered_comments
                window_review_threads.append(filtered_thread)
            continue
        latest_ts = (
            thread.get("latestCommentUpdatedAt", "")
            or thread.get("latestCommentPublishedAt", "")
        )
        if after_timestamp < latest_ts < before_timestamp:
            window_review_threads.append(thread)
    return window_review_threads


def _looks_like_quote_reply_to_prior_escalation(
    snapshot: PRSnapshot,
    headline: str,
    candidate_timestamp: str,
) -> bool:
    prior_canonical_timestamps: list[str] = []
    for c in snapshot.comments:
        ts = _comment_published_at(c)
        if not ts or ts >= candidate_timestamp:
            continue
        marker = _decision_headline_from_first_line(c.get("body", ""))
        if marker is None:
            continue
        prior_headline, malformed = marker
        if malformed or prior_headline != headline:
            continue
        prior_canonical_timestamps.append(ts)
    if not prior_canonical_timestamps:
        return False
    latest_prior_timestamp = max(prior_canonical_timestamps)
    return not _has_external_response_between(
        snapshot,
        latest_prior_timestamp,
        candidate_timestamp,
    )


def has_external_response_after(
    snapshot: PRSnapshot,
    after_timestamp: str,
    owner_login: str,
) -> bool:
    """Check if any non-bot response was posted after *after_timestamp*.

    Parameters
    ----------
    snapshot:
        The PR snapshot to inspect.
    after_timestamp:
        ISO-8601 timestamp; only activity strictly after this is considered.
    owner_login:
        The login used by the daemon itself. Top-level comments from this
        author only count as an external reply when they EITHER quote a
        prior ``USER DECISION REQUIRED:`` escalation, OR start with
        ``USER DECISION:`` followed by at least three non-whitespace
        characters of content (case-insensitive). Requiring non-trivial
        content closes the self-unblock hole that a bare
        ``USER DECISION:`` prefix would open — same-login automation
        cannot satisfy the gate by posting that exact string. The match
        is anchored at the start of the comment so a quoted earlier
        reply elsewhere in the body does not double-count.

    Returns
    -------
    bool
        ``True`` if a human (non-bot) posted after the timestamp.
    """
    return (
        _external_top_level_comment(snapshot.comments, after_timestamp, owner_login)
        or _external_by_field(snapshot.reviews, "submittedAt", after_timestamp, owner_login)
        or _external_by_field(snapshot.review_comments, "updatedAt", after_timestamp, owner_login)
        or _external_thread_reply(snapshot.review_threads, after_timestamp, owner_login)
    )


# Tolerate optional markdown bold (``**``) or italic (``*``/``_``)
# wrappers around the prefix — operators routinely paste replies as
# ``> **USER DECISION REQUIRED:** ...`` or quote a body that was
# itself rendered with bold markup. hstack#359: this exact gap
# caused operator replies on hstack#356 / hstack#357 to be ignored
# because the daemon's regex expected the literal ``USER DECISION
# REQUIRED:`` at the start with no markdown wrapper.
_QUOTED_ESCALATION_RE = re.compile(
    r"(?m)^\s*>\s*[*_]{0,2}\s*USER DECISION REQUIRED:"
)


# Same-login decision marker. Three-tier gate:
#   1. Recognized short keywords (``yes``, ``no``, ``ok``, ``okay``,
#      ``approve``, ``approved``, ``reject``, ``rejected``, ``go``,
#      ``stop``, ``merge``, ``hold``, ``ack``, ``acked``,
#      ``confirm``, ``confirmed``) accepted as decision content
#      even though they are short.
#   2. A bare numeric option selector (``1``..``99``) followed by
#      a word boundary — the daemon's escalation template
#      routinely asks the user to choose among numbered
#      alternatives (``Decision needed: option 1 / option 2 /
#      option 3``), so ``USER DECISION: 1`` and ``USER DECISION: 2``
#      are first-class human replies that MUST unblock the run.
#      The word boundary rejects ``USER DECISION: 1abc`` etc., so
#      the digit alone is the answer (the longer phrasing falls
#      through to tier 3).
#   3. Otherwise require **≥3 non-whitespace characters** after the
#      colon (the original anti-trivial-spam threshold from PR #230).
# This rejects same-login automation that posts trivial single-char
# garbage like ``USER DECISION: x`` while still accepting both
# numbered selections and natural prose replies. ``USER DECISION: 1)
# keep the path`` is accepted via the ≥3-char tier (``1``, ``)``,
# ``k`` = 3 non-ws chars).
# The keyword list is case-insensitive and anchored at a word
# boundary so substrings don't accidentally match (``USER DECISION:
# ok`` matches; ``USER DECISION: oklahoma`` falls through to the
# ≥3-char tier which still accepts it).
# The ``\A`` anchor + absence of MULTILINE still pin the prefix to
# the start of the comment so a quoted earlier reply mid-body does
# not satisfy the gate. ``\s`` already matches newlines, so the
# multi-line case (``USER DECISION:\nOption 2``) is covered without
# DOTALL. (QTP #1604 reviewer round-2 MEDIUM: v0.7.5 release
# rejected ``USER DECISION: 1`` / ``USER DECISION: 2`` because the
# numeric tier was missing; restored here for v0.7.6.)
# Tolerate optional markdown bold (``**``) or italic (``*``/``_``)
# wrappers at the start, e.g. ``**USER DECISION: A** — keep code.``.
# Without this, the regex required a bare ``USER DECISION:`` at
# position 0 and operator replies posted with markdown emphasis
# silently failed to qualify (hstack#359 — bit hstack#356/#357 live).
# The wrapper match is greedy but capped at 2 chars so
# ``***noise***`` doesn't satisfy the prefix.
_EXPLICIT_DECISION_RE = re.compile(
    r"\A\s*[*_]{0,2}\s*USER DECISION:\s*"
    r"(?:"
    r"(?:yes|no|ok|okay|approve(?:d)?|reject(?:ed)?|go|stop|merge|hold|ack(?:ed)?|confirm(?:ed)?)\b"
    r"|"
    # Tier 2: BARE numeric option (1-99) followed by trailing
    # whitespace and end of body. ``\Z`` (end-of-string anchor)
    # rejects loophole inputs like ``USER DECISION: 1)`` /
    # ``USER DECISION: 1.`` / ``USER DECISION: 1-`` (digit + 1
    # punctuation char with no real content) — those have to
    # qualify via tier 3 (≥3 chars), which they don't (only 2
    # non-ws chars). Legitimate enumerated answers like
    # ``USER DECISION: 1) keep the path`` still work via tier 3.
    # (#247 round-1 reviewer MEDIUM: my round-1 used ``\b`` not
    # ``\s*\Z`` which let punctuation tail through.)
    r"[1-9][0-9]?\s*\Z"
    r"|"
    r"(?:\s*\S){3,}"  # otherwise require 3+ non-whitespace chars total
    r")",
    re.IGNORECASE,
)


# Strip outer markdown emphasis BEFORE applying the explicit-
# decision tier check. Without this, the markdown tolerance added
# at the prefix re-opens the trivial-spam hole the 3-char gate is
# meant to prevent: ``**USER DECISION: x**`` would otherwise pass
# because the trailing ``**`` pads the tier-3 ``(?:\s*\S){3,}``
# count to 3 (x + ** = 3 non-whitespace chars). Stripping the
# closing emphasis pair from the body's tail forces the trivial
# answer ``x`` to be evaluated on its own merits — and the 3-char
# gate correctly rejects it. Quoted-escalation detection uses a
# different regex (multiline + blockquote) and is unaffected.
# hstack#360 round-1 review HIGH.
_OUTER_EMPHASIS_RE = re.compile(r"\s*[*_]{0,2}\s*\Z")


def _strip_outer_emphasis_for_decision(body_text: str) -> str:
    # Single-line bodies: also strip leading emphasis so the
    # cleaned text begins with ``USER DECISION:``. The
    # _EXPLICIT_DECISION_RE still allows a leading ``[*_]{0,2}``
    # for defense-in-depth, but stripping makes the post-strip
    # tier-3 count free of opener noise.
    cleaned = body_text.lstrip()
    match_open = re.match(r"[*_]{0,2}\s*", cleaned)
    if match_open is not None:
        cleaned = cleaned[match_open.end():]
    cleaned = _OUTER_EMPHASIS_RE.sub("", cleaned)
    return cleaned


def _external_top_level_comment(comments: list[dict[str, str]], after_timestamp: str, owner_login: str) -> bool:
    for c in comments:
        ts = c.get("publishedAt", "") or c.get("updatedAt", "")
        author = c.get("author", "")
        body = c.get("body", "")
        if not ts or ts <= after_timestamp:
            continue
        if author.endswith("[bot]"):
            continue
        if _is_escalation_marker_not_reply(body):
            continue
        if author == owner_login:
            quoted_match = _QUOTED_ESCALATION_RE.search(body)
            decision_body = _strip_outer_emphasis_for_decision(body)
            decision_match = _EXPLICIT_DECISION_RE.search(decision_body)
            if quoted_match is None and decision_match is None:
                continue
        return True
    return False


def _is_escalation_marker_not_reply(body: str) -> bool:
    """A canonical escalation, or a quote-only malformed one carrying more than one quoted line."""
    marker = _decision_headline_from_first_line(body)
    if marker is None:
        return False
    _headline, malformed = marker
    if not malformed:
        return True
    if _is_quote_only_malformed_decision_body(body):
        quoted_payload_lines = [
            line.strip()[1:].strip()
            for line in body.splitlines()
            if line.strip().startswith(">")
            and line.strip()[1:].strip()
        ]
        if len(quoted_payload_lines) > 1:
            return True
    return False


def _external_by_field(items: list[dict[str, str]], ts_field: str, after_timestamp: str, owner_login: str) -> bool:
    """Any item stamped ``ts_field`` after the timestamp by someone other than the owner or a bot."""
    for item in items:
        ts = item.get(ts_field, "")
        author = item.get("author", "")
        if not ts or ts <= after_timestamp:
            continue
        if author == owner_login:
            continue
        if author.endswith("[bot]"):
            continue
        return True
    return False


def _external_thread_reply(review_threads: list[dict[str, Any]], after_timestamp: str, owner_login: str) -> bool:
    for thread in review_threads:
        # Walk every comment in the thread, not just the latest. A reviewer
        # reply sandwiched between an owner block and a later owner
        # follow-up must still count as an external response — otherwise
        # the daemon stays blocked forever when the reviewer answered but
        # the owner replied again on top.
        thread_comments = [c for c in (thread.get("comments") or []) if isinstance(c, dict)]
        if thread_comments:
            stamps = [
                (c.get("updatedAt", "") or c.get("publishedAt", ""), c.get("author", "")) for c in thread_comments
            ]
        else:
            # Fallback for thread records written by older versions of the
            # parser that only stored the latest-comment summary fields.
            ts = (
                thread.get("latestCommentUpdatedAt", "")
                or thread.get("latestCommentPublishedAt", "")
            )
            stamps = [(ts, thread.get("latestCommentAuthor", ""))]
        if any(_is_external_thread_stamp(ts, author, after_timestamp, owner_login) for ts, author in stamps):
            return True
    return False


def _is_external_thread_stamp(ts: str, author: str, after_timestamp: str, owner_login: str) -> bool:
    if not ts or ts <= after_timestamp:
        return False
    if author == owner_login:
        return False
    return not (isinstance(author, str) and author.endswith("[bot]"))
