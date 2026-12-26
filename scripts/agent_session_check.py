#!/usr/bin/env python3
"""SessionStart hook: name each variable of this session that reads like a secret and that nothing allows.

The agent wrappers drop such variables when a session starts through them (agent-secrets-2026-12, row 2). A session
started without a wrapper, by an application or by the CLI's own path, still holds them: this check says so. It exits
1, which Claude Code shows to the user without stopping the session, and prints names only, never a value.

The words and the kept names are the ``agent_sessions`` entry of ``agent_bash_guards.json`` beside this file, rendered
from ``.hstack.yaml``. ``HSTACK_AGENT_KEPT_VARIABLES`` holds the names the wrapper kept, a launcher's among them.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from fnmatch import fnmatchcase
from pathlib import Path

CONFIG = Path(__file__).resolve().with_name("agent_bash_guards.json")
KEPT_ENV = "HSTACK_AGENT_KEPT_VARIABLES"
PREFIX = "hstack/agent-session"


def lists(config: Path) -> tuple[list[str], list[str]]:
    """``(words, kept names)`` of ``config``; ``ValueError`` or ``OSError`` when it does not hold them."""
    loaded = json.loads(config.read_text(encoding="utf-8"))
    entry = loaded.get("agent_sessions") if isinstance(loaded, dict) else None
    words, kept = (entry.get("secret_words"), entry.get("kept")) if isinstance(entry, dict) else (None, None)
    for value in (words, kept):
        if not isinstance(value, list) or not value or not all(isinstance(one, str) and one for one in value):
            raise ValueError("it has no agent_sessions entry with two lists of names")
    return words, kept


def unexpected(env: Mapping[str, str], words: list[str], kept: list[str]) -> list[str]:
    """The names in ``env`` that hold one of ``words`` and that nothing keeps, sorted."""
    recorded = env.get(KEPT_ENV, "").split()
    return sorted(name for name in env
                  if any(word in name.upper() for word in words) and name not in recorded
                  and not any(fnmatchcase(name, pattern) for pattern in kept))


def main(env: Mapping[str, str], config: Path = CONFIG) -> int:
    try:
        words, kept = lists(config)
    except (OSError, ValueError) as exc:
        print(f"{PREFIX}: the variables of this session were NOT checked: {config}: {exc}. Run hstack sync.",
              file=sys.stderr)
        return 1
    found = unexpected(env, words, kept)
    if not found:
        return 0
    print(f"{PREFIX}: this session holds {', '.join(found)}: named like a secret, and neither allowed nor handed over "
          "by a launcher. Start it through the agent wrapper (.safety-hooks/bin), which drops them, or add a name that "
          "a session needs to agent_sessions.allow_variables in .hstack.yaml and run hstack sync.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(os.environ))
