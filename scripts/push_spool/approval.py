"""The text of a pull request passes the same rule here as in an agent's own GitHub command.

``agent_bash_guards.py`` refuses an agent's command that posts the approval line of Claude reviews. It reads the
command, so it cannot see a body the spool posts later: without this check the spool would be a way around it.
"""

from __future__ import annotations

from pathlib import Path


def refusal(title: str | None, body: Path | None) -> str:
    """Why this title or body is not posted, empty when it may be. A repository without that guard has no such rule."""
    try:
        from agent_bash_guards import grant_refusal, ledger_word  # noqa: PLC0415 - scripts/, only for a real request
    except ModuleNotFoundError as exc:
        if exc.name != "agent_bash_guards":
            raise
        return ""
    if title and (word := ledger_word(title)) is not None:
        return f"the title spells `{word}`, a name of the Claude review grant ledger, which no agent writes"
    found = grant_refusal(f"gh {body.name}", str(body.parent)) if body is not None else None
    return "" if found is None else f"the spool may not post this body: {found[0]}"
