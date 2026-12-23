"""Options that ``backup`` and ``restore-backup`` share."""

from __future__ import annotations

from datetime import date as _date
from pathlib import Path

import typer

# Default backup root (spec §2 / §3.1). Expanded eagerly so ``--help``
# renders the absolute path the user will actually see on disk rather than
# a literal ``~``.
DEFAULT_BACKUP_ROOT = Path("~/.config/loseit/backup").expanduser()


def _parse_grain_kind(value: str) -> str:
    """Validate ``--grain`` value (spec §2: ``day | week | month``)."""
    v = value.lower()
    if v not in ("day", "week", "month"):
        raise typer.BadParameter(f"--grain must be day|week|month (got {value!r})")
    return v


def _parse_date_str(value: str | None, *, name: str) -> _date | None:
    """Parse ``YYYY-MM-DD`` or return None; raise ``typer.BadParameter`` on bad input."""
    if value is None:
        return None
    try:
        return _date.fromisoformat(value)
    except ValueError as exc:
        raise typer.BadParameter(f"{name} must be YYYY-MM-DD (got {value!r})") from exc
