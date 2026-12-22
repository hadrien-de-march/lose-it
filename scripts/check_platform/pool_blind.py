"""Section ``ci``: is the pool's scaler BLIND to GitHub, and how often was it lately (hstack#4123).

A scaler tick whose GitHub login is out of quota cannot list runners or queued jobs: it mints nothing until
the hourly reset. It used to die there and nothing said so (114 dead ticks in 10 hours on 2026-11-10). The
scaler now states it in ``hcloud-ci-scaler.blind.json`` (``hcloud_ci_scaler_blind_state.py``), next to its
served ledger, and this row grades that file:

* FAIL: blind NOW for longer than the scaler's own threshold (``linux_runners.quota_blind_fail_minutes``,
  carried in the file as ``fail_after_minutes``);
* WARN: blind now but not yet past the threshold, or a blind tick in the last hour;
* PASS: not blind and no blind tick in the last hour (the value still counts the last 24 hours);
* NA: neither ``check_platform.pool_served_ledger`` nor a consumer's ``pool_member_ledger`` (hstack#6302) is
  declared, or no state file sits beside it (no pool scaler on this host has written one);
* UNKNOWN: the file cannot be read (the row names it);
* UNMEASURED: the file says not blind but was last written over ``STALE_SECONDS`` ago, so the scaler is not
  ticking and "not blind" is no longer a measurement.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from check_platform.context import Context, expand, guarded, parse_instant
from check_platform.pool_queue_wait import pool_ledger
from check_platform.rows import MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_pool_blind"
#: The state file's name and schema version; equal to the scaler's ``BLIND_STATE_NAME`` and
#: ``BLIND_STATE_VERSION`` (a test pins both).
STATE_NAME = "hcloud-ci-scaler.blind.json"
STATE_VERSION = 1
RECENT = timedelta(hours=1)
WINDOW = timedelta(hours=24)
#: The scaler ticks every minute and writes the file on each tick that listed or was blind.
STALE_SECONDS = 1800
TARGET = ("the pool's scaler is never blind to GitHub (its login out of quota) for longer than "
          "linux_runners.quota_blind_fail_minutes, and had no blind tick in the last hour")
_LOG_HINT = "read the scaler's log for its `quota:` and `BLIND since` lines"
_SPENDERS = ("find what spends the login's quota (`gh api rate_limit`; every daemon, janitor and agent session of "
             "that login shares it) and slow or stop it, or give the scaler its own identity (hstack#4121)")


@dataclass(frozen=True)
class Blind:
    """The state file, as far as the row reads it."""

    updated: datetime
    since: datetime | None
    resets_at: datetime | None
    reason: str
    ticks: tuple[datetime, ...]
    last_good: datetime | None
    fail_minutes: int


def _optional_instant(node: dict[str, object], key: str) -> datetime | None:
    return None if node[key] is None else parse_instant(str(node[key]))


def _state(path: Path) -> Blind:
    """The scaler's blind state; an unreadable or misshapen file raises naming it."""
    try:
        node = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(node, dict) or node.get("v") != STATE_VERSION:
            raise ValueError(f"expected a version-{STATE_VERSION} state object, got {str(node)[:200]}")
        ticks, minutes = node["blind_ticks_24h"], node["fail_after_minutes"]
        if not isinstance(ticks, list) or isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 0:
            raise ValueError(f"blind_ticks_24h must be a list and fail_after_minutes an integer >= 0, got "
                             f"{ticks!r} and {minutes!r}"[:300])
        return Blind(
            updated=parse_instant(str(node["updated"])), since=_optional_instant(node, "blind_since"),
            resets_at=_optional_instant(node, "quota_resets_at"), reason=str(node["reason"] or ""),
            ticks=tuple(parse_instant(str(tick)) for tick in ticks),
            last_good=_optional_instant(node, "last_good_listing"), fail_minutes=minutes,
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc


def _history(ctx: Context, state: Blind) -> tuple[int, str]:
    """Blind ticks of the last hour, and the sentence counting them over both windows."""
    recent = sum(1 for tick in state.ticks if tick > ctx.now - RECENT)
    day = sum(1 for tick in state.ticks if tick > ctx.now - WINDOW)
    good = "no good listing recorded" if state.last_good is None else f"last good listing {ctx.when(state.last_good)}"
    return recent, f"{day} blind tick(s) in the last 24 h, {recent} in the last hour; {good}"


def _blind_row(ctx: Context, state: Blind, since: datetime, history: str, evidence: tuple[str, ...]) -> Row:
    minutes = (ctx.now - since).total_seconds() / 60.0
    resets = "unknown" if state.resets_at is None else ctx.when(state.resets_at)
    value = (f"BLIND since {ctx.when(since)} ({minutes:.0f} min), quota resets {resets}: {state.reason}; "
             f"{history}")[:400]
    if minutes > state.fail_minutes:
        return Row(ROW, SECTION, Status.FAIL, value, TARGET, evidence,
                   action=f"the scaler has minted nothing for over {state.fail_minutes} min and queued pool work "
                          f"waits for the quota reset: {_SPENDERS}; {_LOG_HINT}")
    return Row(ROW, SECTION, Status.WARN, value, TARGET, evidence,
               action=f"blind for under {state.fail_minutes} min so far, and it FAILs past that: {_SPENDERS}; "
                      f"{_LOG_HINT}")


def _row(ctx: Context, path: Path) -> Row:
    evidence = (str(path),)
    if not path.exists():
        return Row(ROW, SECTION, Status.NA, f"no scaler blind state at {path}: no pool scaler on this host has "
                                            "written one", TARGET, evidence)
    state = _state(path)
    recent, history = _history(ctx, state)
    if state.since is not None:
        return _blind_row(ctx, state, state.since, history, evidence)
    age = (ctx.now - state.updated).total_seconds()
    if age > STALE_SECONDS:
        return Row(ROW, SECTION, Status.UNMEASURED, f"not blind when last written, {ctx.when(state.updated)} "
                                                    f"({age / 60.0:.0f} min ago); {history}", TARGET, evidence,
                   action="the scaler stopped writing its state, so it is not ticking or its ticks die before "
                          "they list: read its launchd log for FATAL and bring it back")
    if recent:
        return Row(ROW, SECTION, Status.WARN, f"not blind now; {history}", TARGET, evidence,
                   action=f"the scaler was blind within the last hour and will be again when the quota runs out: "
                          f"{_SPENDERS}; {_LOG_HINT}")
    return Row(ROW, SECTION, Status.PASS, f"not blind; {history}", TARGET, evidence)


def collect(ctx: Context) -> list[Row]:
    ledger, _member = pool_ledger(ctx)  # the scaler's blindness starves every member alike: not filtered
    if ledger is None:
        return [Row(ROW, SECTION, Status.NA, "no pool scaler declared: check_platform.pool_served_ledger is unset, "
                                             "as is pool_member_ledger", "no target")]
    path = expand(ledger, ctx.home).with_name(STATE_NAME)
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx, path))
