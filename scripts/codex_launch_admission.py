"""Decide a capped Codex launch from the official meter's own account and session-family rows."""

from __future__ import annotations

import math
from collections import defaultdict

import agent_effort_gate_fable as fable
from agent_effort_gate_budget import AT_CAP_REL_TOL
from agent_effort_gate_window import RUN_LOOKBACK_S, RUN_MIN_SAMPLES, adaptive_window_s, median_run
from codex_usage_burn_calib import features, percentage
from codex_usage_burn_coverage import account_complete
from codex_usage_burn_report import attributed


def native_general_goal_cap(objective: str) -> float | None:
    """The general cap of an already decoded native goal, with the same parser as Claude /goal."""
    return fable._newest_cap([(None, 1, objective)], (fable.GENERAL_CAP_PATTERN,), "the native goal")


def priced(rows: list, calibration: dict) -> float:
    values = []
    for row in rows:
        value = percentage(row, calibration)
        if value is None or not math.isfinite(value) or value < 0:
            missing = sorted(features(row).keys() - calibration["coefficients"].keys())
            why = f"missing fitted coefficients: {', '.join(missing)}" if missing else "invalid fitted price"
            raise ValueError(f"unpriced usage for session {row['session']} model {row['model']}: {why}")
        values.append(value)
    return math.fsum(values)


def complete_sample(rows: list) -> bool:
    """A cropped sample must not reduce expected run size. Compare deltas with the native cumulative counters."""
    last = max(rows, key=lambda row: row["at"])
    prefix = last["session"] + ":"
    if not last["event_id"].startswith(prefix):
        return False
    fields = last["event_id"][len(prefix):].split(",")
    if len(fields) != 5 or not all(field.isdecimal() for field in fields):
        return False
    sums = [sum(row[key] for row in rows) for key in ("input", "cache_read", "output", "cache_write", "reasoning")]
    sums[0] += sums[1]
    return sums == [int(field) for field in fields]


def family_rate(rows: list, session: str, fit: dict, now: float, cap: float, lookback: float) -> dict:
    if lookback * 3600 < RUN_LOOKBACK_S:
        raise ValueError("the meter needs seven days of child run history")
    children = defaultdict(list)
    for row in rows:
        if row.get("parent") == session and row["kind"] == "subagent" and row["at"] <= now:
            children[row["session"]].append(row)
    sizes = [priced(items, fit) for items in children.values()
             if max(row["at"] for row in items) > now - RUN_LOOKBACK_S and complete_sample(items)]
    if len(sizes) < RUN_MIN_SAMPLES:
        raise ValueError(f"{len(sizes)} priced child runs of this session; {RUN_MIN_SAMPLES} required")
    expected, basis = median_run(sizes, 0.0, "Codex child")
    hours = adaptive_window_s(expected, cap, "overall") / 3600
    if hours > lookback:
        return dict(verdict="UNKNOWN", required_lookback_hours=math.ceil(hours),
                    reason=f"the adaptive window needs at least {math.ceil(hours)} hours of source coverage")
    window = [row for row in rows if now - hours * 3600 < row["at"] <= now]
    rate = priced(window, fit) / hours
    over = rate >= cap or math.isclose(rate, cap, rel_tol=AT_CAP_REL_TOL)
    return dict(verdict="OVER" if over else "UNDER", hours=hours, pct_per_hour=rate,
                expected_run_pct=expected, basis=basis, samples=len(sizes))


def family_account(family: set[str], results: list) -> str:
    """Every recorded member must have a known owner, and one fit must cover all of them."""
    owners = {member: set() for member in family}
    for result in results:
        for member in family.intersection((result.data or {}).get("sessions", {})):
            owners[member].add(result.source.account)
    accounts = set().union(*owners.values())
    if not all(owners.values()) or len(accounts) != 1 or not all(accounts):
        names = ", ".join(sorted(str(name) for name in accounts))
        raise ValueError(f"session family requires one identified Codex account; observed: {names or 'none'}")
    return accounts.pop()


def admission(report: dict, results: list, config: object, now: float) -> dict:
    family = set(report["included_sessions"])
    session = report["session_prefix"]
    cap = report["budget_pct_per_hour"]
    try:
        matches = [member for member in family if member.startswith(session)]
        if len(matches) != 1:
            why = report.get("attribution_errors", [])
            raise ValueError(f"session prefix {session!r} did not resolve uniquely: {why}")
        session, = matches
        if not report["token_coverage_complete"]:
            failures = [item["name"] for item in report["source_inventory"] if item.get("failure")]
            detail = ": " + ", ".join(failures) if failures else ""
            raise ValueError("incomplete token coverage across configured sources" + detail)
        account = family_account(family, results)
        measurement = report["accounts"][account]
        fit = measurement["calibration"]
        ready = account_complete(report, account) and measurement["weekly"]["status"] == "DIRECT"
        if not ready or fit["status"] != "FITTED":
            raise ValueError("session attribution, source coverage, weekly reading or calibration is incomplete")
        rows, _, _ = attributed(results, config)
        mine = [r for r in rows[account] if r["session"] in family]
        decision = family_rate(mine, session, fit, now, cap, report["lookback_hours"])
        return dict(session=session, account=account, cap_pct_per_hour=cap, **decision)
    except (ValueError, KeyError) as exc:
        return dict(verdict="UNKNOWN", session=session, cap_pct_per_hour=cap, reason=str(exc))
