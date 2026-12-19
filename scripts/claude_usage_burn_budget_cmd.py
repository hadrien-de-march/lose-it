"""``budget`` command: collect from every source, attribute, print the per-account tables (or JSON)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta

from claude_usage_burn_budget import WINDOW_HOURS, apply_calibration, build_report, burns_of, titles_of
from claude_usage_burn_model import EXIT_DATA, EXIT_OK, EXIT_OVER, BurnError, JsonObject, Weights
from claude_usage_burn_sources import DEFAULT_SOURCES_FILE, Collected, Config, collect_all, load_config

SINCE_MARGIN = timedelta(minutes=6)  # one 5-minute bucket plus slack, so the 3 h window is complete


def _window(account: JsonObject, hours: int) -> JsonObject:
    found = account[str(hours)]
    return found if isinstance(found, dict) else {}


def _num(window: JsonObject, key: str) -> float:
    value = window.get(key, 0.0)
    return float(value) if isinstance(value, int | float) else 0.0


def _flag(value: float, budget: float, complete: bool = True) -> str:
    if not complete:
        return "UNKNOWN"
    return "OVER" if value > budget else "UNDER"


def _breakdown(
    account: JsonObject,
    key: str,
    title: str,
    unknown_windows: set[int] | None = None,
) -> list[str]:
    tables = [_window(account, h).get(key) for h in WINDOW_HOURS]
    maps = [t if isinstance(t, dict) else {} for t in tables]
    names = sorted({n for m in maps for n in m}, key=lambda n: -_num(maps[-1], n))
    lines = [f"| {title} | last 1 h | last 3 h |", "|---|---|---|"]
    for name in names:
        cells = [
            "UNKNOWN" if h in (unknown_windows or set()) or m.get(name, 0.0) is None
            else f"{float(m.get(name, 0.0)):.3f} %/h"
            for h, m in zip(WINDOW_HOURS, maps, strict=True)
        ]
        lines.append(f"| {name} | {cells[0]} | {cells[1]} |")
    return lines


def _rate(window: JsonObject, key: str, budget: float | None = None, complete: bool = True) -> str:
    if window.get(key) is None:
        return "UNKNOWN (UNCALIBRATED)"
    value = _num(window, key)
    verdict = f" {_flag(value, budget, complete)}" if budget is not None else ""
    return f"{value:.3f} %/h{verdict}"


def _account_lines(name: str, account: JsonObject, budget: float, config: Config, complete: bool) -> list[str]:
    w1, w3 = (_window(account, h) for h in WINDOW_HOURS)
    fit = f"UNCALIBRATED: fit measured on {config.fit_account}; unverified on other accounts"
    if not config.fit_account:
        fit = "UNCALIBRATED: fit account not declared (config 'fit_account')"
    elif name == config.fit_account:
        fit = f"fit measured on this account ({config.fit_account}); percentages are fitted estimates"
    lines = [f"### Account {name}  ({fit})", "| | last 1 h | last 3 h |", "|---|---|---|"]
    if any(_num(w, "this_session_effective_tokens") for w in (w1, w3)):
        cells = [_rate(w, "this_session_pct_per_hour", budget, complete) for w in (w1, w3)]
        lines.append(f"| This session | {cells[0]} | {cells[1]} |")
    n1, n3 = int(_num(w1, "named_sessions")), int(_num(w3, "named_sessions"))
    averages = [_rate(w, "avg_pct_per_hour_per_named_session", budget, complete) for w in (w1, w3)]
    lines.append(f"| Average per active named session (N={n1} / {n3}) | {averages[0]} | {averages[1]} |")
    lines.append(f"| Account total, all sources | {_rate(w1, 'total_pct_per_hour')} "
                 f"| {_rate(w3, 'total_pct_per_hour')} |")
    repos, sources = _breakdown(account, "by_repo", "Repo"), _breakdown(account, "by_source", "Source")
    return [*lines, "", *repos, "", *sources, ""]


def _session_over(report: JsonObject, budget: float) -> bool:
    accounts = report["accounts"]
    windows = [_window(a, h) for a in (accounts.values() if isinstance(accounts, dict) else []) if isinstance(a, dict)
               for h in WINDOW_HOURS]
    return any(_num(w, "this_session_pct_per_hour") > budget for w in windows)


def render_text(report: JsonObject, results: list[Collected], config: Config, me: str) -> str:
    failed = [r.source.name for r in results if r.data is None]
    where = "sources config: file" if config.from_file else "no sources config: THIS MACHINE ONLY"
    budget = float(str(report["budget_pct_per_hour"]))
    out = [f"Burn as % of the WEEKLY limit per hour, per account (budget {budget} %/h per session; {where}; "
           f"{len(results) - len(failed)}/{len(results)} sources read)"]
    malformed = report.get("malformed_sources") or {}
    incomplete = bool(report.get("incomplete") or failed or malformed)
    malformed_names = list(malformed) if isinstance(malformed, dict) else []
    if incomplete:
        out.append(f"INCOMPLETE: sources not read: {', '.join(failed) or 'none'}; "
                   f"malformed sources: {', '.join(malformed_names) or 'none'}. "
                   "Partial observed usage; compliance UNKNOWN.")
    accounts = report["accounts"]
    for name, account in (accounts.items() if isinstance(accounts, dict) else []):
        if isinstance(account, dict) and any(_num(_window(account, h), "total_effective_tokens") for h in WINDOW_HOURS):
            out += [""] + _account_lines(name, account, budget, config, not incomplete)
    if not any("This session" in line for line in out):
        note = "UNKNOWN: no usable session usage in readable sources" if incomplete else "no usage found in any account"
        out.append(f"This session ({me}): {note} in the last 3 h.")
    return "\n".join(out)


def _malformed_sources(results: list[Collected]) -> dict[str, JsonObject]:
    """Sources whose reader skipped malformed records, each named once on stderr with its first locations.

    A malformed record is usage the report cannot count, so it makes the report INCOMPLETE (exit 2) rather than
    silently short (#3373). An unterminated last line still being appended is not malformed (``partial_tail``).
    """
    found: dict[str, JsonObject] = {}
    for result in results:
        count = result.data.get("malformed", 0) if result.data is not None else 0
        if not isinstance(count, int) or count <= 0:
            continue
        where = result.data.get("malformed_at", []) if result.data is not None else []
        found[result.source.name] = {"count": count, "at": where}
        print(f"budget: source {result.source.name}: {count} malformed transcript record(s), first at {where}; "
              "their usage is not counted", file=sys.stderr)
    return found


def cmd_budget(args: argparse.Namespace) -> int:
    now = datetime.fromisoformat(args.now).astimezone(UTC) if args.now else datetime.now(UTC)
    config = load_config(args.sources or DEFAULT_SOURCES_FILE)
    if args.sources and not config.from_file:
        raise BurnError(f"--sources {args.sources} does not exist")
    results = collect_all(config.sources, now - timedelta(hours=max(WINDOW_HOURS)) - SINCE_MARGIN, args.timeout)
    burns = burns_of(results, config, Weights())
    report = build_report(burns, titles_of(results), args.session, now, args.budget)
    uncalibrated = apply_calibration(report, config.fit_account)
    malformed = _malformed_sources(results)
    incomplete = any(r.data is None for r in results) or bool(malformed)
    report["incomplete"] = incomplete
    report["failed_sources"] = [r.source.name for r in results if r.data is None]
    report["malformed_sources"] = malformed
    text = json.dumps(report, indent=2) if args.json else render_text(report, results, config, args.session)
    sys.stdout.write(text + "\n")
    over = _session_over(report, args.budget)
    return EXIT_DATA if incomplete or uncalibrated else EXIT_OVER if over else EXIT_OK
