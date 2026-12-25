"""Grok provider: the weekly credit percentage the server reports, read through ``grok agent stdio``.

Measured grok 1.0.40, 2026-10-24: after ``initialize``, the Agent Client Protocol extension method
``_x.ai/billing`` answers ``config.creditUsagePercent``, ``config.currentPeriod`` (type
``USAGE_PERIOD_TYPE_WEEKLY``, start and end, seven days) and ``subscription_tier``: the data behind the TUI's
``/usage`` modal. It is a read; no top-up, purchase or auto-top-up method is ever called. The answer carries no
account identifier and no history. The reader itself is ``grok_weekly_headroom.py``, which the review box also runs.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from ai_usage_common import SERVER, Options, make_row, unknown_row
from claude_usage_burn_model import BurnError
from claude_usage_burn_sources import load_config
from grok_weekly_headroom import billing, weekly_reading


def server_row(result: dict, at: float, account: str, where: str) -> dict:
    """One weekly row from an ``_x.ai/billing`` answer; anything but a weekly period is refused."""
    week = weekly_reading(result, at)
    return make_row("grok", account, "weekly", SERVER, at, used_percent=week.used_percent,
                    resets_at=week.resets_at, window_start=week.window_start, where=where,
                    note=str(result.get("subscription_tier") or ""))


def account_label(options: Options, home: str) -> str:
    """The account the Grok sources config declares for this home's local source; ``default`` without one."""
    path = Path(options.grok_sources).expanduser()
    if not path.is_file():
        return "default"
    config = load_config(str(path), local_root=str(Path(home) / "sessions"))
    labels = {s.account for s in config.sources if not s.ssh and s.account
              and os.path.dirname(os.path.expanduser(s.root).rstrip("/")) == home}
    return labels.pop() if len(labels) == 1 else "default"


def read(options: Options, now: float | None = None) -> list[dict]:
    """The default Grok login's weekly reading; a failure is an UNKNOWN row with its reason."""
    home = str(Path(os.environ.get("GROK_HOME", "~/.grok")).expanduser())
    try:
        label = account_label(options, home)
        answer = billing(options.grok_bin, options.timeout)
        row = server_row(answer, time.time() if now is None else now, label, f"grok agent stdio _x.ai/billing ({home})")
        return [dict(row, home=home)]
    except (BurnError, OSError, ValueError) as exc:
        return [unknown_row("grok", "default", time.time() if now is None else now, f"{type(exc).__name__}: {exc}")]
