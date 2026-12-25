"""The brief lint's warning for a code brief without the week's class checks (loaded by path from ``brief_lint.py``).

``scripts/medium_classes.py top --block`` prints the ``Class checks:`` block: the classes of review findings that came
back most this week, each as a question the builder answers on its own diff before its single push. A brief whose
``Changes:`` line says ``code`` and that carries no block, or one stamped more than :data:`MAX_BLOCK_AGE` ago, is
warned and never refused. A repository without that script has no block to paste, so nothing is asked of it.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

#: A block older than this no longer names the week's classes.
MAX_BLOCK_AGE = timedelta(days=7)
BLOCK_KEY = "Class checks:"
COMMAND = "python3 scripts/medium_classes.py top --block"
STAMP_FORMAT = "%Y-%m-%dT%H:%MZ"
_HEADER = re.compile(r"Class checks: as of (?P<at>\d{4}-\d\d-\d\dT\d\d:\d\dZ)\b.*")
_CODE = re.compile(r"Changes: code\b.*")


def brief_warning(text: str, now: datetime) -> str:
    """What is wrong with the brief's block, with the command that prints a fresh one; ``""`` when nothing is."""
    lines = [line.strip() for line in text.splitlines()]
    if not any(map(_CODE.fullmatch, lines)):
        return ""
    remedy = f"paste the output of `{COMMAND}`"
    stamp = next((found["at"] for found in map(_HEADER.fullmatch, lines) if found), None)
    if stamp is None:
        bare = any(line.startswith(BLOCK_KEY) for line in lines)
        what = f"a `{BLOCK_KEY}` line without its `as of <UTC stamp>`" if bare else f"no `{BLOCK_KEY}` block"
        return f"a `Changes: code` brief carries {what}: {remedy}"
    age = now - datetime.strptime(stamp, STAMP_FORMAT).replace(tzinfo=UTC)
    if age <= MAX_BLOCK_AGE:
        return ""
    return f"the `{BLOCK_KEY}` block is stamped {stamp}, more than {MAX_BLOCK_AGE.days} days ago: {remedy}"


def warning(text: str, scripts: Path) -> str:
    """:func:`brief_warning` as the lint prints it; ``""`` where ``scripts`` holds no ``medium_classes.py``."""
    found = brief_warning(text, datetime.now(UTC)) if (scripts / "medium_classes.py").is_file() else ""
    return f"brief_lint WARNING (the launch goes on): {found}." if found else ""
