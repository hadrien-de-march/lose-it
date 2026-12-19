"""Per-group breakdown of the DIRECT server burn: by session family, repo, source host and session kind.

Same rules as ``codex_usage_burn_direct.session_bounds``: upper bounds only (UNDER or UNKNOWN, never OVER);
with incomplete coverage a group's bound is the WHOLE account burn and the readable-share figure is shown only
as "if the unreadable sources were idle"; a group with no readable token is never a proven zero.
"""

from __future__ import annotations

from codex_usage_burn_coverage import account_complete
from codex_usage_burn_direct import feature_totals, share_bounds, verdict
from codex_usage_burn_report import BurnError, attributed, root_session

DIMENSIONS = ("session", "repo", "source", "kind")
TOP = 8


def _key(row: dict, dimension: str, parents: dict) -> str:
    if dimension != "session":
        return str(row.get(dimension) or "unknown")
    try:
        return root_session(row["session"], parents)
    except BurnError:
        return f"{row['session']} (ancestry unresolved)"


def group_bound(burn: dict, tokens: dict, account: dict, budget: float, complete: bool) -> dict:
    """One group's upper bound; ``tokens``/``account`` are per-feature counts over the window."""
    if burn["status"] != "DIRECT":
        return dict(tokens=tokens, verdict="UNKNOWN", reason=burn["reason"])
    readable = burn["high"] * (share_bounds(tokens, account) or (0.0, 1.0))[1]
    high = readable if complete else burn["high"]
    return dict(tokens=tokens, high=high, if_unreadable_idle=readable, verdict=verdict(high, budget),
                token_coverage_complete=complete)


def window_groups(rows: list[dict], parents: dict, burn: dict, budget: float, complete: bool) -> dict:
    """``{dimension: [group, ...]}`` sorted by readable share, largest first."""
    account = feature_totals(rows)
    result = {}
    for dimension in DIMENSIONS:
        members: dict[str, list[dict]] = {}
        for row in rows:
            members.setdefault(_key(row, dimension, parents), []).append(row)
        groups = [dict(group=name, **group_bound(burn, feature_totals(part), account, budget, complete))
                  for name, part in members.items()]
        result[dimension] = sorted(groups, key=lambda g: -g.get("if_unreadable_idle", 0.0))
    return result


def direct_breakdown(results: list, config: object, report: dict, direct: dict, now: float, budget: float) -> dict:
    """Per account and window (1 h, 3 h), the groups of the in-window rows under each dimension."""
    rows, _, parents = attributed(results, config, [])
    return {name: {str(h): window_groups([r for r in rows.get(name, []) if now - h * 3600 < r["at"] <= now],
                                         parents, direct[name][str(h)]["account_burn"], budget,
                                         account_complete(report, name))
                   for h in (1, 3)}
            for name in direct}


def _line(group: dict, complete: bool) -> str:
    complete = group.get("token_coverage_complete", complete)
    tokens = sum(group["tokens"].values())
    if group.get("high") is None:
        return f"  {group['group']}: UNKNOWN, {tokens:,.0f} tokens"
    note = f" ({group['if_unreadable_idle']:.3f} if the unreadable sources were idle)" if not complete else ""
    return f"  {group['group']}: <= {group['high']:.3f} %/h {group['verdict']}{note}, {tokens:,.0f} tokens"


def breakdown_text(breakdown: dict, complete: bool) -> list[str]:
    """Top groups per account and dimension, by their 3 h bound."""
    lines = ["", f"Direct burn by group (3 h, upper bounds, top {TOP} by readable share):"]
    for name, windows in breakdown.items():
        lines.append(f"Account: {name}")
        for dimension, groups in windows["3"].items():
            lines.append(f"- by {dimension}:")
            lines += [_line(g, complete) for g in groups[:TOP]] or ["  (no tokens in the window)"]
    return lines
