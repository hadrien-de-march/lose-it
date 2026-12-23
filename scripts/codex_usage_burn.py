#!/usr/bin/env python3
"""Measured per-account Codex usage and calibrated per-session weekly-limit burn.

The weekly server percentage is a direct observation; per-session percentages
are model/cache-specific fitted estimates, with residuals and provenance.
Missing coverage/calibration returns INCOMPLETE/UNKNOWN, exit 2, never UNDER.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_usage_burn_budget_cmd import _malformed_sources
from claude_usage_burn_model import BurnError
from claude_usage_burn_sources import collect_all, load_config
from codex_usage_burn_archive_read import with_archives
from codex_usage_burn_breakdown import breakdown_text, direct_breakdown
from codex_usage_burn_coverage import affected_accounts, exclusion_text, select_sources
from codex_usage_burn_direct import add_server_readings, app_server_read, direct_exit, direct_report, direct_text
from codex_usage_burn_remote import timestamp, weekly
from codex_usage_burn_report import build_report, render_text

DEFAULT_CONFIG = "~/.config/hstack/codex-usage-sources.json"
READER = Path(__file__).with_name("codex_usage_burn_remote.py")
# Under the launch gate's 18 s for the whole goal-cap command. Starting `codex app-server` took over 3 s in each of
# 6 readings on a loaded host (2026-12-23), and a goal nobody could read refuses the launch.
GOAL_READ_SECONDS = 14.0


def positive(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be finite and positive")
    return parsed


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    goal = commands.add_parser("goal-cap", help="read the overall cap from a persistent Codex thread")
    goal.add_argument("--session", required=True, help="full persistent thread id")
    goal.add_argument("--codex-bin", default=os.environ.get("HSTACK_CODEX_BIN", "codex"))
    command = commands.add_parser("budget")
    command.add_argument("--session", required=True)
    command.add_argument("--budget", type=positive, default=0.35)
    command.add_argument("--sources", default=DEFAULT_CONFIG)
    command.add_argument("--timeout", type=positive, default=90.0)
    command.add_argument("--lookback-hours", type=positive, default=24.0)
    command.add_argument("--json", action="store_true")
    command.add_argument("--launch-admission", action="store_true", help="emit the adaptive high-effort launch verdict")
    command.add_argument("--readings", help="JSON list of account usage-page readings for calibration")
    command.add_argument("--now", help="offset-bearing ISO measurement instant")
    command.add_argument("--codex-bin", default=os.environ.get("HSTACK_CODEX_BIN", "codex"),
                         help="the codex CLI whose `app-server` gives the live weekly reading")
    command.add_argument("--archive-dir", help="directory of archived retired-runner usage (default: the sources "
                         "config's ephemeral_archive.dir; none = no archive is read)")
    command.add_argument("--no-server-reading", action="store_true",
                         help="skip the live `account/rateLimits/read` reading (implied by --now)")
    return result


def add_readings(results: list, path: str | None) -> None:
    """Optional operator-recorded usage-page readings, never an invented calibration."""
    if path is None:
        return
    samples = json.loads(Path(path).expanduser().read_text())
    if not isinstance(samples, list):
        raise BurnError(f"{path}: expected a list of account/at/used_percent/resets_at readings")
    for index, sample in enumerate(samples):
        if not isinstance(sample, dict) or not isinstance(sample.get("account"), str):
            raise BurnError(f"{path}[{index}]: missing account label")
        matching = [r for r in results if r.source.account == sample["account"] and r.data is not None]
        if not matching:
            raise BurnError(f"{path}[{index}]: no readable source for account {sample['account']!r}")
        at = timestamp(sample.get("at"))
        reset = sample.get("resets_at")
        reset = int(timestamp(reset)) if isinstance(reset, str) else reset
        window = dict(window_minutes=10080, used_percent=sample.get("used_percent"), resets_at=reset)
        points = weekly(dict(rate_limits=dict(primary=window)), at, f"{path}[{index}] usage-page reading")
        matching[0].data["readings"].extend(points)


def source_inventory(results: list) -> list[dict]:
    """Per-source coverage and reader diagnostics, including empty sources."""
    stats = ("files", "lines", "malformed", "partial_tail", "duplicates", "review_ledger", "pending_review_tail",
             "archive_duplicate_events", "archive_duplicate_readings", "replayed_readings", "historical_review_gaps")
    return [
        dict(
            name=r.source.name,
            root=r.source.root,
            ssh=r.source.ssh,
            account=r.source.account or f"unattributed ({r.source.name})",
            failure=r.failure,
            stats={k: v for k, v in (r.data or {}).items() if k in stats},
        )
        for r in results
    ]


def invalidate(report: dict, reason: str, names: set[str] | None = None, *, coverage_failure: bool = False) -> None:
    """Never show compliance verdicts derived from incomplete source coverage."""
    for name, account in report["accounts"].items():
        if names is not None and name not in names:
            continue
        if coverage_failure:
            account["token_coverage_complete"] = False
        previous = account["calibration"].get("reason", "")
        combined = reason + ("; " + previous if previous and previous != reason else "")
        account["calibration"] = dict(status="UNCALIBRATED", reason=combined, coefficients={})
        for hours in ("1", "3"):
            account[hours].update(
                this_session_pct_per_hour=None,
                avg_pct_per_hour_per_named_session=None,
                remaining_pct_per_hour=None,
                verdict="UNKNOWN",
                percentage_kind="UNCALIBRATED",
                avg_pct_per_review=None,
                by_repo={},
                by_source={},
            )
            for review in account[hours].get("by_review", {}).values():
                review["percentage"] = None


def diagnostics(report: dict) -> None:
    """Every unknown conversion is an account-specific stderr diagnostic, not a silent exit 2."""
    for name, account in report["accounts"].items():
        reasons = []
        if account["weekly"]["status"] != "DIRECT":
            reasons.append(account["weekly"]["reason"])
        if account["calibration"]["status"] != "FITTED":
            reasons.append(account["calibration"]["reason"])
        for hours in ("1", "3"):
            if account[hours]["verdict"] == "UNKNOWN" and not reasons:
                reasons.append(f"last {hours} h has unsupported model/cache features")
        if reasons:
            print(
                f"codex_usage_burn: account {name}: INCOMPLETE / UNCALIBRATED / UNKNOWN: " + "; ".join(reasons),
                file=sys.stderr,
            )


def missing_reviews(report: dict, results: list) -> list[str]:
    missing = [r.source.name for r in results if (r.data or {}).get("review_ledger") == "absent"]
    pending = [r.source.name for r in results if (r.data or {}).get("pending_review_tail")]
    report["review_coverage_unknown_sources"] = missing
    report["pending_review_tail_sources"] = pending
    for result in results:
        for where in (result.data or {}).get("pending_review_tail", []):
            print(f"codex_usage_burn: {result.source.name}: {where}: partial ledger tail; "
                  "review coverage INCOMPLETE / UNKNOWN until append completes", file=sys.stderr)
    unidentified = {name for name, a in report["accounts"].items()
                    if any(a[h]["unidentified_review_events"] for h in ("1", "3"))}
    if missing or pending or unidentified:
        affected = affected_accounts(report, results, missing + pending) | unidentified
        if any(not r.source.account and f"unattributed ({r.source.name})" in unidentified for r in results):
            affected = set(report["accounts"])
        invalidate(report, "review ledger absent, pending append or identity UNKNOWN; historical review usage UNKNOWN",
                   affected, coverage_failure=True)
    return missing + pending


def check_source_coverage(report: dict, results: list) -> tuple:
    """Record source failures and invalidate only the accounts they can affect."""
    malformed = _malformed_sources(results)
    failed = [r.source.name for r in results if r.data is None]
    for account in report["accounts"].values():
        account["token_coverage_complete"] = True
    review_unknown = missing_reviews(report, results)
    if failed or malformed:
        invalidate(report, "missing or malformed sources; percentage attribution incomplete",
                   affected_accounts(report, results, failed + list(malformed)), coverage_failure=True)
    return malformed, failed, review_unknown


def finish(report: dict, results: list, lookback: float) -> int:
    """Data/calibration failures take precedence over OVER; unknown never becomes UNDER."""
    malformed, failed, review_unknown = check_source_coverage(report, results)
    if not report["attribution_complete"]:
        invalidate(report, "conflicting or missing attribution metadata; session family coverage UNKNOWN")
        for error in report["attribution_errors"]:
            print(f"codex_usage_burn: INCOMPLETE / UNKNOWN: {error}", file=sys.stderr)
    unknown = any(
        a["weekly"]["status"] != "DIRECT" or a[h]["verdict"] == "UNKNOWN"
        for a in report["accounts"].values()
        for h in ("1", "3")
    )
    report.update(
        token_coverage_complete=not (failed or malformed or review_unknown) and all(
            a["token_coverage_complete"] for a in report["accounts"].values()),
        incomplete=bool(failed or malformed or review_unknown or unknown or not report["attribution_complete"]),
        failed_sources=failed,
        malformed_sources=malformed,
        sources_read=len(results) - len(failed),
        sources_total=len(results),
        lookback_hours=lookback,
        source_inventory=source_inventory(results),
    )
    diagnostics(report)
    over = any(a[h]["verdict"] == "OVER" for a in report["accounts"].values() for h in ("1", "3"))
    report["exit_code"] = 2 if report["incomplete"] else 1 if over else 0
    return report["exit_code"]


def launch_result(args, report, results, config, now, widen):
    from codex_launch_admission import admission

    verdict = admission(report, results, config, now.timestamp())
    if widen and "required_lookback_hours" in verdict:
        args.lookback_hours = verdict["required_lookback_hours"]
        return run(args, widen=False)
    print(json.dumps(verdict))
    if verdict["verdict"] != "UNDER":
        why = verdict.get("reason")
        if verdict["verdict"] == "OVER":
            why = (f"{verdict['pct_per_hour']:g}%/h across {verdict['hours']:g}h is at or above "
                   f"the {verdict['cap_pct_per_hour']:g}%/h cap")
        print(f"codex_usage_burn: session {verdict['session']}: {verdict['verdict']}: {why}", file=sys.stderr)
    return {"UNDER": 0, "OVER": 1, "UNKNOWN": 2}[verdict["verdict"]]


def collect_observations(args, selected, since):
    results = with_archives(collect_all(selected, since, args.timeout, READER), args.sources, args.archive_dir, since)
    add_readings(results, args.readings)
    if not (args.now or args.no_server_reading):
        add_server_readings(results, args.codex_bin, min(args.timeout, 60.0))
        if args.launch_admission:
            return results, datetime.now(UTC).timestamp()
    return results, None


def run(args: argparse.Namespace, *, widen: bool = True) -> int:
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(UTC)
    if now.tzinfo is None or args.lookback_hours < 3 or not args.session.strip():
        raise BurnError("--now needs an offset, --lookback-hours >=3 and --session must be nonempty")
    root = str(Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser() / "sessions")
    config = load_config(args.sources, local_root=root)
    if not config.from_file:
        raise BurnError(f"{args.sources}: sources config required to declare every machine/account; INCOMPLETE")
    since = now - timedelta(hours=args.lookback_hours)
    selected, excluded = select_sources(config, args.sources, since.timestamp(), now.timestamp())
    results, weekly_at = collect_observations(args, selected, since)
    report = build_report(results, config, args.session, now, args.budget, since.timestamp(), weekly_at=weekly_at)
    code = finish(report, results, args.lookback_hours)
    report.update(excluded_sources=excluded, sources_declared=len(config.sources))
    report["source_inventory"].extend(excluded)
    if args.launch_admission:
        return launch_result(args, report, results, config, now, widen)
    report["direct"] = direct_report(results, config, report, now.timestamp(), args.budget)
    code = report["exit_code"] = direct_exit(report["direct"], report, code)
    report["direct_breakdown"] = direct_breakdown(results, config, report, report["direct"], now.timestamp(),
                                                  args.budget)
    complete = bool(report.get("token_coverage_complete")) and bool(report.get("attribution_complete"))
    text = render_text(report) + exclusion_text(excluded) + "\n" + "\n".join(
        direct_text(report["direct"]) + breakdown_text(report["direct_breakdown"], complete))
    print(json.dumps(report, indent=2) if args.json else text)
    return code


def read_goal_cap(args: argparse.Namespace) -> int:
    """Emit the active goal cap. A lookup error is distinct from an observed uncapped goal."""
    from codex_launch_admission import native_general_goal_cap

    profile = str(Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser())
    response = app_server_read(profile, args.codex_bin, GOAL_READ_SECONDS, "thread/goal/get",
                               {"threadId": args.session})
    if not isinstance(response, dict) or "goal" not in response:
        raise BurnError("Codex did not return a goal observation")
    goal = response["goal"]
    cap = None
    if goal is not None:
        if not isinstance(goal, dict) or goal.get("threadId") != args.session:
            raise BurnError("Codex returned a different session identity")
        if not isinstance(goal.get("objective"), str):
            raise BurnError("Codex returned an invalid goal or a different session identity")
        if goal.get("status") not in {"paused", "complete"}:
            cap = native_general_goal_cap(goal["objective"])
    print(json.dumps({"session": args.session, "cap_pct_per_hour": cap}))
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
        return read_goal_cap(args) if args.command == "goal-cap" else run(args)
    except (BurnError, OSError, OverflowError, ValueError) as exc:
        print(f"codex_usage_burn: INCOMPLETE / UNKNOWN: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
