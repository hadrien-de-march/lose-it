"""Account-scoped coverage and explicitly documented source lifetimes."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from claude_usage_burn_model import BurnError
from codex_usage_burn_remote import timestamp


def lifetime(entry: dict, where: str) -> tuple[float | None, float | None]:
    """A declared lifetime is evidence, never inferred from an unreadable source."""
    bounds = []
    for key in ("active_from", "active_until"):
        try:
            bounds.append(timestamp(entry[key]) if key in entry else None)
        except ValueError as exc:
            raise BurnError(f"{where}: {key}: {exc}") from exc
    start, end = bounds
    if start is not None and end is not None and start >= end:
        raise BurnError(f"{where}: active_from must precede active_until")
    if any(value is not None for value in bounds):
        provenance = entry.get("lifetime_provenance")
        if not isinstance(provenance, str) or not provenance.strip():
            raise BurnError(f"{where}: source lifetime requires nonempty lifetime_provenance")
    return start, end


def select_sources(config: object, path: str, since: float, now: float) -> tuple[list, list]:
    """Exclude only sources strictly outside the entire calibration lookback."""
    entries = json.loads(Path(path).expanduser().read_text())["sources"]
    selected, excluded = [], []
    for source, entry in zip(config.sources, entries, strict=True):
        if not isinstance(entry, dict) or any(entry.get(key, "") != getattr(source, key)
                                              for key in ("name", "root", "ssh", "account")):
            raise BurnError(f"{path}: source config changed during collection setup; retry with stable config")
        start, end = lifetime(entry, f"{path}: source {source.name}")
        if (end is not None and end < since) or (start is not None and start > now):
            excluded.append(dict(name=source.name, root=source.root, ssh=source.ssh,
                                 account=source.account or f"unattributed ({source.name})",
                                 status="OUTSIDE_LOOKBACK", active_from=entry.get("active_from"),
                                 active_until=entry.get("active_until"),
                                 lifetime_provenance=entry["lifetime_provenance"]))
        else:
            selected.append(source)
    if not selected:
        raise BurnError("no configured source overlaps the calibration lookback; usage UNKNOWN")
    return selected, excluded


def exclusion_text(excluded: list[dict]) -> str:
    """Keep declared but unqueried sources visible in human output too."""
    if not excluded:
        return ""
    lines = ["", "Sources excluded outside the full calibration lookback:"]
    for entry in excluded:
        bounds = [datetime.fromtimestamp(timestamp(entry[key]), ZoneInfo("Europe/Paris")).isoformat()
                  if entry[key] else "unbounded" for key in ("active_from", "active_until")]
        lines.append(f"  {entry['name']}: {bounds[0]} to {bounds[1]} (Europe/Paris); "
                     f"{entry['lifetime_provenance']}")
    return "\n".join(lines)


def affected_accounts(report: dict, results: list, names: list[str]) -> set[str]:
    """An unattributed failure may belong to any account; known accounts stay separate."""
    sources = [r.source for r in results if r.source.name in names]
    if any(not source.account for source in sources):
        return set(report["accounts"])
    return {source.account for source in sources}


def account_complete(report: dict, name: str) -> bool:
    """Global ancestry conflicts remain conservative even with account-local token coverage."""
    account = report["accounts"][name]
    return bool(account.get("token_coverage_complete", report.get("token_coverage_complete"))) and bool(
        report.get("attribution_complete"))
