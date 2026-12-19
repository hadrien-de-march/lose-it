"""The declared windows in which no scheduled board run starts (``check_platform.kpi.quiet_windows``).

Ported from a consumer's reference implementation (the reference-port programme, row a30b), where two fixed Paris
windows kept scheduled runs away from a nightly history compression. Here the windows are the repository's own
declaration, ``HH:MM-HH:MM`` in the board's time zone; a window whose end is before its start crosses midnight. None
is declared by default, so the hourly archiver runs every hour, nights included, as the reference ruled for it.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo


def _minutes(clock: str) -> int:
    hours, minutes = clock.split(":")
    return int(hours) * 60 + int(minutes)


def quiet_window(now: datetime, windows: Sequence[str], timezone: str) -> str | None:
    """The first declared window ``now`` falls in (start included, end excluded), else ``None``."""
    local = now.astimezone(ZoneInfo(timezone))
    minute = local.hour * 60 + local.minute
    for window in windows:
        start, end = (_minutes(part) for part in window.split("-"))
        inside = start <= minute < end if start < end else (minute >= start or minute < end)
        if inside:
            return f"{window} {timezone} quiet window"
    return None
