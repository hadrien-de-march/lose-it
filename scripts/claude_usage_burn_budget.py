"""``budget``: burn as % of the WEEKLY limit per hour, per ACCOUNT, per repo and per source.

Each account has its OWN weekly limit, so figures are never summed across accounts. The calibration
(``Weights()`` / ``FITTED_TOKENS_PER_PERCENT``) was fitted on one account only.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from claude_usage_burn_model import FITTED_TOKENS_PER_PERCENT, BurnError, JsonObject, Weights
from claude_usage_burn_remote import BUCKET_SECONDS
from claude_usage_burn_repo import repo_of
from claude_usage_burn_sources import Collected, Config

WINDOW_HOURS = (1, 3)


@dataclass(frozen=True)
class Burn:
    """One attributed slice of effective tokens."""

    account: str
    source: str
    repo: str
    session: str
    bucket: int
    effective: float


def account_of(uuid: str, source_account: str, source_name: str, accounts: dict[str, str]) -> str:
    """Email of the account; never merges an unknown uuid or an uuid-less line into another account."""
    if uuid:
        return accounts.get(uuid, f"unknown {uuid[:8]}")
    return source_account or f"unattributed ({source_name})"


def _effective(row: JsonObject, weights: Weights) -> float:
    def num(key: str) -> int:
        value = row.get(key, 0)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    return (
        weights.input * num("input") + weights.cache_write * num("cache_write")
        + weights.cache_read * num("cache_read") + weights.output * num("output")
    )


def _text(row: JsonObject, key: str) -> str:
    value = row.get(key, "")
    return value if isinstance(value, str) else ""


def burns_of(results: list[Collected], config: Config, weights: Weights) -> list[Burn]:
    """Attribute every row of every reachable source to (account, repo, session)."""
    burns: list[Burn] = []
    for result in results:
        rows = result.data.get("rows") if result.data else None
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not isinstance(row.get("bucket"), int):
                continue
            account = account_of(_text(row, "account_uuid"), result.source.account, result.source.name, config.accounts)
            repo = repo_of(_text(row, "cwd"), _text(row, "pr_repo"), config.repo_rules, not result.source.ssh)
            session, bucket = _text(row, "session"), row["bucket"]
            burns.append(Burn(account, result.source.name, repo, session, bucket, _effective(row, weights)))
    return burns


def titles_of(results: list[Collected]) -> set[str]:
    """Session ids that carry a title: the "named" sessions the average is taken over."""
    named: set[str] = set()
    for result in results:
        titles = result.data.get("titles") if result.data else None
        if isinstance(titles, dict):
            named.update(session for session, title in titles.items() if title)
    return named


def _pct(effective: float, hours: int) -> float:
    return effective / FITTED_TOKENS_PER_PERCENT / hours


def _group(burns: list[Burn], key: str, hours: int) -> dict[str, float]:
    sums: dict[str, float] = defaultdict(float)
    for burn in burns:
        sums[getattr(burn, key)] += burn.effective
    return {name: _pct(total, hours) for name, total in sorted(sums.items(), key=lambda kv: -kv[1])}


def _window_of(account_burns: list[Burn], hours: int, now: datetime, named: set[str], me: str) -> JsonObject:
    start = int((now - timedelta(hours=hours)).timestamp()) // BUCKET_SECONDS * BUCKET_SECONDS
    inside = [b for b in account_burns if start <= b.bucket <= now.timestamp()]
    per_session: dict[str, float] = defaultdict(float)
    for burn in inside:
        per_session[burn.session] += burn.effective
    active = [eff for session, eff in per_session.items() if session in named]
    mine = sum(eff for session, eff in per_session.items() if me and session.startswith(me))
    return {
        "hours": hours,
        "total_effective_tokens": sum(per_session.values()),
        "this_session_effective_tokens": mine,
        "total_pct_per_hour": _pct(sum(per_session.values()), hours),
        "named_sessions": len(active),
        "avg_pct_per_hour_per_named_session": _pct(sum(active) / len(active), hours) if active else 0.0,
        "this_session_pct_per_hour": _pct(mine, hours),
        "by_repo": _group(inside, "repo", hours),
        "by_source": _group(inside, "source", hours),
    }


def build_report(burns: list[Burn], named: set[str], me: str, now: datetime, budget: float) -> JsonObject:
    """Per-account windows; ``me`` is this session's id prefix."""
    by_account: dict[str, list[Burn]] = defaultdict(list)
    for burn in burns:
        by_account[burn.account].append(burn)
    matched = {b.session for b in burns if me and b.session.startswith(me)}
    if len(matched) > 1:
        raise BurnError(f"--session prefix {me!r} matches {len(matched)} sessions: {sorted(matched)}")
    accounts: JsonObject = {}
    for account, items in sorted(by_account.items()):
        accounts[account] = {str(h): _window_of(items, h, now, named, me) for h in WINDOW_HOURS}
    return {"budget_pct_per_hour": budget, "now": now.astimezone(UTC).isoformat(), "accounts": accounts}


def apply_calibration(report: JsonObject, fit_account: str) -> list[str]:
    """Withhold percentages outside the account on which the fit was measured."""
    unknown: list[str] = []
    accounts = report["accounts"]
    for name, account in accounts.items() if isinstance(accounts, dict) else []:
        if not isinstance(account, dict):
            continue
        calibrated = bool(fit_account and name == fit_account)
        account["calibration"] = "FITTED" if calibrated else "UNCALIBRATED"
        if calibrated:
            continue
        unknown.append(name)
        for hours in WINDOW_HOURS:
            window = account[str(hours)]
            if not isinstance(window, dict):
                continue
            for key in ("total_pct_per_hour", "this_session_pct_per_hour", "avg_pct_per_hour_per_named_session"):
                window[key] = None
            for key in ("by_repo", "by_source"):
                groups = window[key]
                if isinstance(groups, dict):
                    window[key] = {group: None for group in groups}
    report["uncalibrated_accounts"] = unknown
    return unknown


def parse_budget_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--session", required=True, help="this session's transcript uuid (or a unique prefix)")
    p.add_argument("--budget", type=float, default=0.35, help="per-session budget, %% of weekly limit per hour")
    p.add_argument("--sources", default=None, help="sources JSON (default ~/.config/hstack/claude-usage-sources.json)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--timeout", type=float, default=90.0, help="per-source timeout in seconds")
    p.add_argument("--now", default=None, help="reference instant instead of the clock (ISO with offset)")
