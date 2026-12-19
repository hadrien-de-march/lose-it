"""Agent attribution footer for daemon-posted PR comments.

The codex own-pr daemon, the claude own-pr daemon, and the post-session
recovery scripts all run under the same operator-owned GitHub PAT — so
GitHub metadata (``user.login``, ``mergedBy``, ``committer``) shows the
SAME account regardless of who actually performed the action. From a
reader's perspective every comment, every merge, every push is
indistinguishable from the others.

The fix: every comment that the daemon posts ITSELF (escalation,
defer, cross-agent handoff, claim exhaustion, …) carries a footer
identifying which daemon, on which host, with which agent slug, at
which PID, posted it. The footer leads with a stable HTML-comment
sigil (``<!-- hstack-attribution -->``) so the dashboard can grep for
it and downstream tooling can filter.

Format::

    <empty line>
    ---
    <!-- hstack-attribution -->
    <sub>🤖 codex own-pr daemon · agent=coordinator · host=macbook-air · pid=30505 · 2026-05-21T11:40:00Z</sub>

This module is intentionally dependency-free (stdlib only).
"""

from __future__ import annotations

import os
import socket
from datetime import UTC, datetime


SIGIL = "<!-- hstack-attribution -->"


def _resolve_daemon_kind(default: str) -> str:
    return os.environ.get("HSTACK_DAEMON_KIND", default).strip() or default


def _resolve_agent_slug() -> str:
    """Probe the standard codex/claude daemon env-var ladder for the
    agent slug (``coordinator``, ``morpheus``, …). Returns ``unknown``
    when none is set — better to surface "unknown" loudly than to
    silently omit the field."""
    for env_name in (
        "OWN_PR_DAEMON_AGENT",
        "CLAUDE_AGENT",
        "CODEX_AGENT",
        "HSTACK_DAEMON_AGENT",
    ):
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    return "unknown"


def _resolve_host() -> str:
    return os.environ.get("HSTACK_DAEMON_HOST", "").strip() or socket.gethostname()


def _iso_now() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_footer(
    *,
    daemon_kind: str = "codex-own-pr-daemon",
    agent: str | None = None,
    host: str | None = None,
    pid: int | None = None,
    extra: str | None = None,
) -> str:
    """Build the standard attribution footer.

    Sensible defaults are resolved from env vars + system probes when
    arguments are omitted. ``extra`` is appended verbatim after the
    standard fields so call sites can add context like ``cycle=12`` or
    ``rationale=PASS verdict``.

    Returns a string that starts with two newlines + ``---`` so it can
    be concatenated directly onto an existing comment body without
    pre-existing trailing-whitespace concerns.
    """
    kind = _resolve_daemon_kind(daemon_kind)
    parts = [
        f"agent={agent if agent is not None else _resolve_agent_slug()}",
        f"host={host if host is not None else _resolve_host()}",
        f"pid={pid if pid is not None else os.getpid()}",
        _iso_now(),
    ]
    if extra:
        parts.append(extra.strip())
    fields = " · ".join(parts)
    return f"\n\n---\n{SIGIL}\n<sub>🤖 {kind} · {fields}</sub>\n"


def attribute_comment(
    body: str,
    *,
    daemon_kind: str = "codex-own-pr-daemon",
    agent: str | None = None,
    host: str | None = None,
    pid: int | None = None,
    extra: str | None = None,
) -> str:
    """Append the standard attribution footer to ``body``.

    Idempotent: if ``body`` already contains :data:`SIGIL`, returns it
    unchanged. Guards against double-footing when a helper that already
    calls ``attribute_comment`` is wrapped by another helper that also
    calls it.
    """
    if SIGIL in body:
        return body
    footer = build_footer(
        daemon_kind=daemon_kind, agent=agent, host=host, pid=pid, extra=extra
    )
    return body.rstrip() + footer


__all__ = [
    "SIGIL",
    "attribute_comment",
    "build_footer",
]
