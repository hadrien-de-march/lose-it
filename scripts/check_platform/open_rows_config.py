"""The rendered ``open_rows`` entry of ``config.json`` (``check_platform.open_rows``): who answers for which board row.

``hstack sync`` validated it when it wrote the file (``hstack.check_platform_open_rows``), so a malformed one is a
defect of the file. An absent key is no owner: ``--open`` lists every row without one and nobody is told.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from check_platform.room_listener_config import NAME_RE

KEY = "check_platform.open_rows.owners"
#: A board row id or the start of one; the same pattern the policy reader checks.
ROW_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./:<>-]*")

#: ``(row id or its start, owner)`` pairs.
Owners = tuple[tuple[str, str], ...]


def read_open_row_owners(payload: dict[str, object], path: Path, error: type[Exception]) -> Owners:
    """``open_rows.owners`` as sorted pairs; absent is none; a defect raises ``error``."""
    if "open_rows" not in payload:
        return ()
    block = payload["open_rows"]
    raw = block.get("owners") if isinstance(block, dict) else None
    if not (isinstance(raw, dict) and all(isinstance(row, str) and ROW_RE.fullmatch(row) and isinstance(owner, str)
                                          and NAME_RE.fullmatch(owner) for row, owner in raw.items())):
        raise error(f"{path}: 'open_rows.owners' must map board row ids, or how they start, to owner names matching "
                    f"{NAME_RE.pattern!r}, got {block!r}. Re-run `hstack sync`.")
    return tuple(sorted(raw.items()))


def owner_of(row_id: str, owners: Sequence[tuple[str, str]]) -> str | None:
    """The owner named by the longest entry the row id starts with; ``None`` when no entry fits."""
    fitting = [(len(start), owner) for start, owner in owners if row_id.startswith(start)]
    return max(fitting)[1] if fitting else None
