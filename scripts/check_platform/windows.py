"""The board reads the base fast_platform rule only; timed windows are retired."""

from __future__ import annotations

from check_platform.context import Context
from check_platform.rows import MeasureError

STATUS_COMMAND = "python3 scripts/fast_platform.py --status"


def rule_active(ctx: Context) -> bool:
    """Read the rendered base rule only after the board's account pin succeeds."""
    if ctx.gh.refusal:
        raise MeasureError(STATUS_COMMAND, ctx.gh.refusal)
    return ctx.evidence.fast_platform
