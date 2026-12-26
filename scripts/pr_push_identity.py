#!/usr/bin/env python3
"""Who pushes: the names a push is recorded under.

The old name (``session_id`` of ``pr_push_config``) is ``env:<HSTACK_SESSION_ID>``, else ``claude:<pid>``, the number of
the session's socket, which a restart changes. The second is ``CLAUDE_CODE_SESSION_ID``, which a restart keeps.

* A helper that a session starts (a subagent, a script, a loop left running) inherits both names and IS that session.
* A program that names itself (``HSTACK_SESSION_ID``) is that name ALONE, also when a session started it.
* A repository whose pushes go through a queue of its own sets ``HSTACK_PUSH_SIGNED_AS`` on the push the queue runs, to
  the name of the process that asked, and ``SESSION_REVIEW_PUSHED_FOR`` to its Claude session.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from pr_push_config import session_id

CLAUDE_SESSION_ENV: Final = "CLAUDE_CODE_SESSION_ID"
#: Set by a push queue's worker alone, on the push it runs: the name of the process that asked for it.
SIGNED_AS_ENV: Final = "HSTACK_PUSH_SIGNED_AS"
#: The name a push queue's own service signs with. Such a record says nothing of who asked for the push.
LINE_NAME: Final = "launchd-push-spool"
#: The session that asked a queue for a push, for its record on GitHub (``session_review_pushes.py``).
PUSHED_FOR_ENV: Final = "SESSION_REVIEW_PUSHED_FOR"

_SELF_NAMED: Final = "env:"
_CLAUDE_SESSION_RE: Final = re.compile(r"[A-Za-z0-9_-]{8,80}")


@dataclass(frozen=True)
class Signer:
    """The names of the process a push belongs to; at least one is set."""

    identity: str | None
    claude_session: str | None = None

    @property
    def name(self) -> str:
        """The one name a record's ``session_id`` holds."""
        return self.identity or f"claude-session:{self.claude_session}"


def ran_at(identity: str, moment: float) -> bool:
    """Whether the process an old name points to already ran at *moment*. The system uses a number again, so without
    this the push of an ended session reads as the push of the one that has its number now. Not readable: no."""
    number = identity[len("claude:"):] if identity.startswith("claude:") else identity
    if not number.isdecimal():
        return False
    try:
        done = subprocess.run(["ps", "-o", "lstart=", "-p", number], capture_output=True, text=True, timeout=20,
                              check=True, env={**os.environ, "LC_ALL": "C"})
        return time.mktime(time.strptime(done.stdout.strip())) <= moment
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def signer(env: Mapping[str, str] | None = None) -> Signer | None:
    """Who this process pushes as and reads the record as; None when it has no name at all."""
    source = dict(os.environ if env is None else env)
    identity = source.get(SIGNED_AS_ENV, "").strip() or session_id(source)
    claude = source.get(CLAUDE_SESSION_ENV, "").strip()
    if (identity or "").startswith(_SELF_NAMED) or _CLAUDE_SESSION_RE.fullmatch(claude) is None:
        return Signer(identity) if identity else None
    return Signer(identity, claude)
