"""Whether the running session may not know the reviewer yet, said before the launch that would fail.

A session reads the agent types of the checkout it was started in. One that was open before
``.claude/agents/session-reviewer.md`` reached that checkout usually learns the type within minutes, but not always:
of three measured on 2026-12-25, two did and one answered "Agent type not found". So an older one is told to look first.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

SOCKET_ENV, SESSION_ENV = "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_SESSION_ID"
AGENT_FILE = ".claude/agents/session-reviewer.md"


def _asked(*command: str) -> str:
    done = subprocess.run(command, capture_output=True, text=True, timeout=20, check=False,
                          env={**os.environ, "LC_ALL": "C"})
    return done.stdout.strip() if done.returncode == 0 else ""


def session_started() -> float | None:
    """When the process of this session started (its socket is named after its number); None when not readable."""
    pid = Path(os.environ.get(SOCKET_ENV, "")).stem
    if not pid.isdecimal():
        return None
    try:
        return time.mktime(time.strptime(_asked("ps", "-o", "lstart=", "-p", pid)))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def restart_notice(root: Path, started: float | None) -> str:
    """What to do before the launch when this session may not know the agent type; empty when it does."""
    if started is None:
        return ""
    main = Path(_asked("git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    file = main / AGENT_FILE
    again = (f"Restart it once: /exit, then `claude --resume {os.environ.get(SESSION_ENV, '<session id>')}`. This "
             "review stays ready for 24 hours; make the call below after the restart.\n\n")
    if not file.is_file():
        return (f"RESTART FIRST. {main} has no {AGENT_FILE} yet, so no session started there knows the reviewer. "
                f"Update that checkout (git pull --ff-only origin main). {again}")
    if started >= file.stat().st_mtime:
        return ""
    return ("LOOK FIRST. This session started before the reviewer's file reached the checkout. Is `session-reviewer` "
            "among the agent types of your Agent tool? Then make the call below. If not: "
            f"{again[0].lower()}{again[1:]}")
