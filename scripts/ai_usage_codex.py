"""Codex provider: ``account/rateLimits/read`` through ``codex app-server``, per LOCAL CODEX_HOME.

Wraps ``codex_usage_burn_direct.rate_limits`` (read-only; it never consumes a reset credit). The CODEX_HOMEs
come from the local entries of the Codex sources config when it exists, else ``$CODEX_HOME`` or ``~/.codex``.
Remote (SSH) entries are skipped: an instant reading is local plus the provider's own server answer.
"""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ai_usage_common import SERVER, Options, make_row, percent, unknown_row, window_name
from claude_usage_burn_model import BurnError
from claude_usage_burn_sources import load_config
from codex_usage_burn_direct import rate_limits


def local_homes(options: Options) -> list[str]:
    """Each distinct local CODEX_HOME, in config order."""
    path = Path(options.codex_sources).expanduser()
    default = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    if not path.is_file():
        return [str(default)]
    config = load_config(str(path), local_root=str(default / "sessions"))
    roots = [os.path.dirname(os.path.expanduser(s.root).rstrip("/")) for s in config.sources if not s.ssh]
    present = [r for r in dict.fromkeys(roots) if Path(r).is_dir()]  # retired/archive homes hold no login
    return present or [str(default)]


def _window_row(window: object, slot: str, account: str, home: str, at: float) -> dict:
    """One window's row; a malformed window is an UNKNOWN row naming the account, slot and value (hstack#3442)."""
    try:
        if not isinstance(window, dict):
            raise ValueError(f"is a {type(window).__name__}, not an object")
        used = percent(window.get("usedPercent"), "usedPercent")
    except ValueError as exc:
        return unknown_row("codex", account, at, f"{home}: rate-limit window {slot!r} malformed: {exc}")
    minutes, reset = window.get("windowDurationMins"), window.get("resetsAt")
    numeric = (int, float)
    start = reset - minutes * 60 if isinstance(reset, numeric) and isinstance(minutes, numeric) else None
    missing = [name for name, value in (("resetsAt", reset), ("windowDurationMins", minutes))
               if not isinstance(value, numeric)]
    return make_row("codex", account, window_name(minutes), SERVER, at, used_percent=used, resets_at=reset,
                    window_start=start, missing=", ".join(missing), home=home, note=slot,
                    where=f"codex app-server account/rateLimits/read ({home})")


def rows_of(answer: dict, home: str, at: float) -> list[dict]:
    """One row per rate-limit window the server reports (5 h and weekly), labelled by the server's accountId."""
    account = str(answer.get("accountId") or home)
    limits = answer.get("rateLimits") or {}
    rows = []
    for slot in ("primary", "secondary"):
        if limits.get(slot) is not None:  # an ABSENT window is not reported; a present malformed one is (#3442)
            rows.append(_window_row(limits[slot], slot, account, home, at))
    return rows or [unknown_row("codex", account, at, f"{home}: the server reported no rate-limit window")]


def read_home(options: Options, home: str) -> list[dict]:
    at = time.time()
    try:
        return rows_of(rate_limits(home, options.codex_bin, options.timeout), home, time.time())
    except (OSError, ValueError) as exc:
        return [unknown_row("codex", home, at, f"{type(exc).__name__}: {exc}")]


def read(options: Options) -> list[dict]:
    try:
        homes = local_homes(options)
    except (BurnError, OSError) as exc:
        return [unknown_row("codex", "-", time.time(), f"codex sources config: {exc}")]
    with ThreadPoolExecutor(max_workers=max(1, len(homes))) as pool:
        return [row for rows in pool.map(lambda h: read_home(options, h), homes) for row in rows]
