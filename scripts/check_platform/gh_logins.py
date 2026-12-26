"""The quota readings the ``gh`` wrapper keeps, one file per login, beside its call ledger.

A ledger line names the login it spent (``bucket``), and ``<that name>.json`` in the same folder holds what GitHub last
answered for it: its calls an hour and the second they refill. The rows ``gh_rest_floor`` and ``host_gh_callers`` read
them here. A name is a digest of a token, so two tokens of one account are two names: they are known as one allowance by
the second they refill at.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import NamedTuple

#: One allowance answers with refill times this close: GitHub rounds it to one second or the next.
SAME_REFILL_SECONDS = 2


class Reading(NamedTuple):
    """GitHub's last answer for one login; a part it did not give, or not as a number, is None."""

    limit: int | None
    refill: float | None


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def readings(root: Path, row: str, since: float = 0.0) -> tuple[dict[str, Reading], list[str]]:
    """Each login's reading written at or after ``since``, and the files that could not be read, also said on stderr
    with the name of ``row``."""
    found: dict[str, Reading] = {}
    unread: list[str] = []
    for path in root.glob("*.json"):
        if not re.fullmatch("[0-9a-f]{16}", path.stem):
            continue
        try:
            if path.stat().st_mtime < since:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"check-platform: {row}: {path} was not read ({exc}); its login is not matched", file=sys.stderr)
            unread.append(path.name)
            continue
        answer = data if isinstance(data, dict) else {}
        limit = _number(answer.get("limit"))
        found[path.stem] = Reading(int(limit) if limit else None, _number(answer.get("reset")))
    return found, sorted(unread)


def one_allowance(found: dict[str, Reading]) -> dict[str, str]:
    """Each login's name, with the name that stands for its allowance: the first of those that refill together."""
    stands: dict[str, str] = {}
    lead, first = "", 0.0
    for refill, name in sorted((reading.refill, name) for name, reading in found.items() if reading.refill is not None):
        if not lead or refill - first > SAME_REFILL_SECONDS:
            lead, first = name, refill
        stands[name] = lead
    return {name: stands.get(name, name) for name in found}
