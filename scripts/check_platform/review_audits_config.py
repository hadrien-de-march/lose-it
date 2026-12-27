"""The rendered ``review_audits`` entry of ``config.json`` (``check_platform.review_audits``): where a repository files
its reviewer audits, and how long one may hold.

``hstack sync`` validated it when it wrote the file (``hstack.check_platform_review_audits``), so a malformed one is a
defect of the file. An absent block, or an absent key of it, reads the default of :class:`AuditSettings`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

KEY = "review_audits"
#: The longest an audit may hold (founders' decision, 2026-11-29): the setting shortens it and never lengthens it.
MAX_VALID_DAYS = 14
#: A folder inside the checkout; the same pattern the policy reader checks.
FOLDER_RE = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")


@dataclass(frozen=True)
class AuditSettings:
    """``folder`` is relative to the checkout; without that folder no audit exists and every row stays as graded."""

    folder: str = "docs/reviews/audits"
    valid_days: int = MAX_VALID_DAYS


def read_review_audits(payload: dict[str, object], path: Path, error: type[Exception]) -> AuditSettings:
    """The block as :class:`AuditSettings`; a defect raises ``error``."""
    block = payload.get(KEY, {})
    if not isinstance(block, dict) or not block.keys() <= {"folder", "valid_days"}:
        raise error(f"{path}: {KEY!r} must be an object with folder and valid_days, got {block!r}. Run `hstack sync`.")
    folder, days = block.get("folder", AuditSettings.folder), block.get("valid_days", AuditSettings.valid_days)
    if not isinstance(folder, str) or not FOLDER_RE.fullmatch(folder) or {".", ".."} & set(folder.split("/")):
        raise error(f"{path}: '{KEY}.folder' must be a folder inside the checkout, got {folder!r}")
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_VALID_DAYS:
        raise error(f"{path}: '{KEY}.valid_days' must be 1 to {MAX_VALID_DAYS} days, got {days!r}")
    return AuditSettings(folder, days)
