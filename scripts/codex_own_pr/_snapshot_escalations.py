"""The latest escalation on a PR and whether it was settled (split out of snapshots, which re-exports
every name here; #1489).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from codex_own_pr._snapshot_responses import (
    _comment_published_at,
    _decision_headline_from_first_line,
    _is_quote_only_malformed_decision_body,
    _looks_like_quote_reply_to_prior_escalation,
    _strip_malformed_quote_prefix,
    has_external_response_after,
)

if TYPE_CHECKING:
    from codex_own_pr.snapshots import PRSnapshot



def latest_escalation_comment(
    snapshot: PRSnapshot,
) -> tuple[str, str] | None:
    """Find the most recent ``USER DECISION REQUIRED:`` comment.

    Returns
    -------
    tuple[str, str] | None
        ``(published_at, body_prefix)`` of the latest escalation comment,
        or ``None`` if no such comment exists. ``body_prefix`` is the first
        200 characters of the body.
    """
    candidates: list[tuple[str, str]] = []
    for c in snapshot.comments:
        body = c.get("body", "")
        marker = _decision_headline_from_first_line(body)
        if marker is None:
            continue
        headline, malformed = marker
        if malformed and not _is_quote_only_malformed_decision_body(body):
            continue
        ts = _comment_published_at(c)
        if (
            malformed
            and _looks_like_quote_reply_to_prior_escalation(snapshot, headline, ts)
        ):
            continue
        if malformed:
            candidates.append((ts, body[:200]))
            continue
        candidates.append((ts, body[:200]))
    if not candidates:
        return None
    # Return the latest by timestamp
    candidates.sort(key=lambda x: x[0])
    return candidates[-1]


def latest_escalation_full_comment(
    snapshot: PRSnapshot,
) -> tuple[str, str] | None:
    """Find the most recent ``USER DECISION REQUIRED:`` comment, full body.

    Sibling of :func:`latest_escalation_comment` that returns the FULL
    body (not the 200-char prefix). Used by ``daemon status`` to render
    the operator-facing summary of what decision is pending — the
    decision question and its options usually exceed 200 chars and
    would be truncated by the prefix variant.

    Returns
    -------
    tuple[str, str] | None
        ``(published_at, full_body)`` of the latest escalation comment,
        or ``None`` if no such comment exists.
    """
    candidates: list[tuple[str, str]] = []
    for c in snapshot.comments:
        body = c.get("body", "")
        marker = _decision_headline_from_first_line(body)
        if marker is None:
            continue
        headline, malformed = marker
        if malformed and not _is_quote_only_malformed_decision_body(body):
            continue
        ts = _comment_published_at(c)
        if (
            malformed
            and _looks_like_quote_reply_to_prior_escalation(snapshot, headline, ts)
        ):
            continue
        if malformed:
            candidates.append((ts, body))
            continue
        candidates.append((ts, body))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[-1]


def unanswered_escalation_for_open_pr(
    snapshot: PRSnapshot,
    owner_login: str = "",
) -> tuple[str, str] | None:
    """Return the latest UNANSWERED ``USER DECISION REQUIRED:`` escalation.

    Independent of any daemon cache. Scans the PR's snapshot comments
    for the most recent ``USER DECISION REQUIRED:`` marker (per CLAUDE.md
    the canonical escalation prefix), then checks whether any external
    response was posted AFTER that escalation via
    :func:`has_external_response_after`. When no reply has landed yet,
    the escalation is "pending" and is returned as ``(published_at,
    full_body)``. If a reply exists, the escalation is treated as
    resolved and ``None`` is returned.

    This is the primary detector used by ``daemon status`` so cached
    daemon flags (``state.blocked_on_user_decision``) cannot create
    false blockers for PRs that have already been answered or closed
    on GitHub.

    Parameters
    ----------
    snapshot:
        Live PR snapshot fetched from GitHub. Only OPEN PRs should be
        passed in — closed/merged PRs are not actionable, callers are
        expected to filter on ``snapshot.state == "OPEN"`` first.
    owner_login:
        The daemon's own GitHub login, forwarded to
        :func:`has_external_response_after` so same-author replies that
        ARE valid decisions (quoted escalation, ``USER DECISION:``
        prefix with content) can still resolve the gate. Empty string
        falls back to "treat any non-bot reply as a real reply" — the
        caller is responsible for passing the daemon's actual login
        whenever it is known to avoid double-counting bot acks.

    Returns
    -------
    tuple[str, str] | None
        ``(published_at, full_body)`` of the latest unanswered
        escalation, or ``None`` when there is no escalation OR when the
        latest escalation already has an external reply.
    """
    escalation = latest_escalation_full_comment(snapshot)
    if escalation is None:
        return None
    published_at, _body = escalation
    # PRIMARY: declarative ``DECIDED:`` sentinel posted after the
    # marker explicitly closes the escalation regardless of author
    # (hstack#943). Operators may type it manually; agents post it
    # after acting on an in-chat decision. Author-not-gated by design
    # — fleet repos are private so only the operator and their agents
    # can write, and a one-place definition lets the codex daemon and
    # the SessionStart hook agree on "settled" without independent
    # heuristics drifting apart.
    if has_decided_sentinel_after(snapshot, published_at):
        return None
    # FALLBACK: existing reply / quoted-escalation / explicit-decision
    # heuristics unchanged — covers legacy threads that pre-date the
    # sentinel and operator replies that don't include the literal
    # ``DECIDED:`` prefix.
    # has_external_response_after uses ``> after_timestamp`` semantics
    # so passing the escalation timestamp itself filters replies that
    # landed strictly later. The owner_login fallback to "" keeps the
    # function usable without a configured daemon login (tests, ad-hoc
    # invocations) at the cost of accepting bot-owned replies as
    # external — preferable to false positives where the operator is
    # told a decision is pending after they've already answered.
    if has_external_response_after(snapshot, published_at, owner_login):
        return None
    return escalation


def has_decided_sentinel_after(
    snapshot: PRSnapshot,
    after_timestamp: str,
) -> bool:
    """Return True iff a ``DECIDED:`` sentinel comment landed after the timestamp.

    The ``DECIDED:`` convention (hstack#943) is the primary, declarative
    resolution signal for ``USER DECISION REQUIRED:`` escalations. A
    top-level PR comment whose body starts with the literal string
    ``DECIDED:`` (case-sensitive, optionally preceded by whitespace)
    settles the escalation. The optional payload after the colon is
    free text intended for human skimming — no parser keys off its
    shape in v1.

    Resolution semantics:

    * Only ``snapshot.comments`` is consulted (top-level issue
      comments). Reviews, review comments, and review-thread replies
      are intentionally NOT honored — a ``DECIDED:`` in a review body
      is a quote, not a settlement.
    * Author is intentionally NOT gated. Fleet repos are private; only
      the operator and the operator's own agents can write, so the
      spam-hijack risk is acceptable for v1. This matches the
      ``USER DECISION REQUIRED:`` marker convention itself, which is
      also author-not-gated.
    * Bots are NOT filtered for the same reason: the codex own-PR
      daemon posts under its own login and may itself post a
      ``DECIDED:`` after the operator authorises action in chat.
    * Timestamps use ``publishedAt`` (falling back to ``updatedAt``)
      with strict ``>`` semantics, mirroring
      :func:`has_external_response_after`.
    """
    for c in snapshot.comments:
        ts = c.get("publishedAt", "") or c.get("updatedAt", "")
        if not ts or ts <= after_timestamp:
            continue
        body = c.get("body", "")
        if isinstance(body, str) and body.lstrip().startswith("DECIDED:"):
            return True
    return False


def summarize_user_decision_body(body: str, max_options: int = 6) -> list[str]:
    """Extract the operator-facing summary lines from a USER DECISION body.

    Parses the standard escalation shape:

      USER DECISION REQUIRED: <headline>
      ...
      Decision needed:
      1. <option>
      2. <option>

    Returns up to ``[headline, "Decision needed:", *first ``max_options``
    numbered options]``. Falls back to the first non-empty line when the
    body does not follow the standard shape so daemon-status output is
    always actionable. Lines longer than 200 characters are truncated
    with an ellipsis to keep the rendered output scannable.
    """
    out: list[str] = []
    marker = _decision_headline_from_first_line(body)
    if marker is None:
        return out
    headline, malformed = marker
    decision_block = _decision_block_lines(body, malformed=malformed, max_options=max_options)
    if malformed:
        headline = f"MALFORMED quoted USER DECISION REQUIRED comment: {headline}"
    out.append(_truncate_line(f"USER DECISION REQUIRED: {headline}"))
    if decision_block:
        for line in decision_block:
            out.append(_truncate_line(f"  {line}"))
    return out


_DECISION_OPTION_RE = re.compile(r"^\s*\d+[.)]\s+\S")


def _decision_block_lines(body: str, *, malformed: bool, max_options: int) -> list[str]:
    """The ``Decision needed:`` line and up to ``max_options`` numbered options after it."""
    decision_block: list[str] = []
    decision_started = False
    options_seen = 0
    option_re = _DECISION_OPTION_RE
    for raw_line in body.splitlines():
        line = _strip_malformed_quote_prefix(raw_line.rstrip(), malformed=malformed)
        if _decision_headline_from_first_line(raw_line) is not None:
            continue
        if line.strip().lower().startswith("decision needed"):
            decision_started = True
            decision_block.append(line.strip())
            continue
        if decision_started and option_re.match(line):
            if options_seen == max_options:
                decision_block.append("  ... (more options in PR comment)")
                break
            decision_block.append(line.strip())
            options_seen += 1
            continue
        if decision_started and line.strip() == "":
            # Stop at blank line after we've seen some decision content
            if any(option_re.match(b) for b in decision_block):
                break
    return decision_block


def _truncate_line(line: str, limit: int = 200) -> str:
    if len(line) <= limit:
        return line
    return line[: limit - 3].rstrip() + "..."
