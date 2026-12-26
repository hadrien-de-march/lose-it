"""Which reviewers refused a review, and with what, read from the comment of a review that gave no verdict.

``agent-review.sh`` lists one bullet per reviewer it tried under ``### Reviewer Diagnostics``, the reviewer's name
first. Past ``Sample output:`` or ``Sample stderr:`` a bullet quotes what that reviewer printed, which can be any text
of the pull request: it is cut there.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

HEADING: Final = "### Reviewer Diagnostics"
CAUSE_CHARS: Final = 160
#: Reviewers named per review; the line says how many more there are.
MOST: Final = 8
UNNAMED: Final = "its comment names no reviewer"
_QUOTED: Final = re.compile(r"\s*Sample (?:output|stderr): ")
_REVIEWER: Final = re.compile(r"[A-Za-z][\w.-]*: |reviewer '[\w.-]+' ")


def _cause(bullet: str) -> str:
    text = " ".join(_QUOTED.split(bullet.strip().strip("`"), maxsplit=1)[0].split())
    named = text if _REVIEWER.match(text) else f"a reviewer the comment does not name: {text}"
    return named if len(named) <= CAUSE_CHARS else f"{named[:CAUSE_CHARS - 1]}…"


def refusals(body: str) -> list[str]:
    """``codex: QUOTA-REFUSED ...``: one line per reviewer and cause, in the comment's order, a repeated one once."""
    found: list[str] = []
    inside = False
    for line in body.splitlines():
        if line.startswith("#"):
            inside = line.strip() == HEADING
        elif inside and line.startswith("- "):
            found.append(_cause(line[2:]))
    return list(dict.fromkeys(found))


def told(found: Sequence[str]) -> str:
    more = f"; and {len(found) - MOST} more" if len(found) > MOST else ""
    return f"{'; '.join(found[:MOST])}{more}" if found else UNNAMED


def listed(items: Sequence[str], room: int) -> str:
    """The items joined in at most ``room`` characters; a cut list says how many it left out."""
    text = ", ".join(items)
    if len(text) <= room:
        return text
    kept = list(items)
    while kept and len(f"{', '.join(kept)} and {len(items) - len(kept)} more") > room:
        kept.pop()
    return f"{', '.join(kept)} and {len(items) - len(kept)} more" if kept else f"{len(items)}, no room to name them"
