"""The readings history and the burn rates derived from it.

Every ``server`` reading is appended (JSON lines) so the next instant reading has a base. Rates are UPPER bounds
by ``codex_usage_burn_direct.account_burn`` (last reading at or before the window start, this reading at its
end, one point of error each, UNKNOWN across a weekly reset); a verdict is UNDER or UNKNOWN, never OVER, because
a percentage also moves with usage no local file records. Missing history is UNKNOWN, never zero.
"""

from __future__ import annotations

import json
from pathlib import Path

from ai_usage_common import SERVER
from claude_usage_burn_model import BurnError
from codex_usage_burn_direct import account_burn, verdict

HOURS = (1, 3)


def load(path: Path) -> list[dict]:
    """Past readings; a missing file is an empty history, a malformed line stops the run naming its line."""
    if not path.is_file():
        return []
    found = []
    for number, raw in enumerate(path.read_text().splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
            found.append(dict(provider=row["provider"], account=row["account"], window=row["window"],
                              at=float(row["at"]), used_percent=float(row["used_percent"]),
                              resets_at=int(row["resets_at"]), where=f"{path}:{number}"))
        except (ValueError, KeyError, TypeError) as exc:
            raise BurnError(f"{path}:{number}: not a reading row ({type(exc).__name__}: {exc})") from exc
    return found


def append(path: Path, rows: list[dict]) -> None:
    """Remember the readable server readings; UNKNOWN rows carry no percentage and are not stored."""
    keep = [r for r in rows if r["kind"] == SERVER and r["used_percent"] is not None and r["resets_at"]]
    if not keep:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        for r in keep:
            fields = ("provider", "account", "window", "at", "used_percent", "resets_at")
            handle.write(json.dumps({k: r[k] for k in fields}) + "\n")


def same_series(row: dict, past: dict) -> bool:
    return all(row[k] == past[k] for k in ("provider", "account", "window"))


def since_previous(row: dict, series: list[dict]) -> dict:
    """The point estimate between the previous reading of the same weekly/5 h window and this one."""
    earlier = [p for p in series if p["at"] < row["at"] and abs(p["resets_at"] - row["resets_at"]) <= 60]
    if not earlier:
        return dict(status="UNKNOWN", reason="no previous reading of this window in the history")
    prev = max(earlier, key=lambda p: p["at"])
    hours = (row["at"] - prev["at"]) / 3600
    return dict(status="DIRECT", minutes=hours * 60, from_pct=prev["used_percent"],
                estimate=(row["used_percent"] - prev["used_percent"]) / hours if hours else None)


def burn_for(row: dict, history: list[dict], budget: float) -> dict:
    """``since_previous`` plus the 1 h and 3 h upper bounds of a server row; UNKNOWN for any other kind."""
    if row["kind"] != SERVER or row["used_percent"] is None or not row["resets_at"]:
        return {}
    series = [p for p in history if same_series(row, p)]
    now_point = dict(at=row["at"], used_percent=row["used_percent"], resets_at=int(row["resets_at"]),
                     where=row["where"])
    result = dict(since_previous=since_previous(dict(row, resets_at=int(row["resets_at"])), series))
    for hours in HOURS:
        found = account_burn(series + [now_point], hours, row["at"])
        if found["status"] != "DIRECT":
            result[f"{hours}h"] = dict(verdict="UNKNOWN", reason=found["reason"])
        else:
            result[f"{hours}h"] = dict(low=found["low"], high=found["high"], verdict=verdict(found["high"], budget))
    return result


def apply(rows: list[dict], history: list[dict], budget: float) -> None:
    """Attach ``burn`` to every row that has none yet (token rows bring their own)."""
    for row in rows:
        if "burn" not in row:
            row["burn"] = burn_for(row, history, budget)
