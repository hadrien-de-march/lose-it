"""Child-log tails and credible operator-decision evidence."""

from __future__ import annotations

import logging

from codex_own_pr.child import ChildOutcome

logger = logging.getLogger("codex_own_pr.daemon")


def log_child_log_tail(pr_number: int, outcome: ChildOutcome) -> None:
    """Surface the last 40 lines of the child log on non-zero exit.

    hstack#67 flagged the silent ``exit=-1  reason=`` pattern where
    children were dying without ever producing a diagnostic in the
    daemon log. The child's stdout+stderr were already captured to
    ``child.log``, but nothing surfaced them at reap time.
    """
    if outcome.exit_code == 0 or not outcome.log_path:
        return
    try:
        with open(outcome.log_path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError as exc:
        logger.warning(
            "Could not read child log at %s for PR #%d: %s",
            outcome.log_path, pr_number, exc,
        )
        return
    tail = lines[-40:] if len(lines) > 40 else lines
    if tail:
        logger.info(
            "PR #%d child log tail (last %d lines of %s):\n%s",
            pr_number, len(tail), outcome.log_path, "".join(tail).rstrip(),
        )
    else:
        logger.info(
            "PR #%d child log at %s was empty — child likely died before producing output.",
            pr_number, outcome.log_path,
        )


def _truncate_summary_line(line: str, limit: int = 200) -> str:
    if len(line) <= limit:
        return line
    return line[: limit - 3].rstrip() + "..."


def _read_decision_tail(log_path: str | None) -> str | None:
    if not log_path:
        return None
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 262_144))
            text = f.read()
    except OSError as exc:
        logger.warning(
            "Could not scan child log at %s for USER DECISION REQUIRED: %s",
            log_path, exc,
        )
        return None

    return text


def child_log_user_decision_summary(log_path: str | None) -> str:
    """Return a USER DECISION line printed by a child, if credible.

    GitHub comments are authoritative, but the daemon can hit rate
    limits immediately after a child posts or prints an escalation. In
    that window, status must still show the operator-visible decision
    instead of hiding behind a snapshot error.
    """
    text = _read_decision_tail(log_path)
    if text is None:
        return ""

    candidates = [
        line.strip()
        for line in text.splitlines()
        if line.strip().startswith("USER DECISION REQUIRED:")
    ]
    if not candidates:
        return ""

    context_markers = (
        "DECISION NEEDED",
        "Decision needed:",
        "#issuecomment-",
        "posted USER DECISION",
        "posted fallback USER DECISION",
    )
    has_escalation_context = any(marker in text for marker in context_markers)
    has_pr_scoped_headline = any("PR #" in line for line in candidates)
    if not has_escalation_context and not has_pr_scoped_headline:
        return ""
    return _truncate_summary_line(candidates[-1])

