"""The report, calibrate, gauge and agent-budget subcommands."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_usage_burn_account import account_lines
from claude_usage_burn_calib import Reading, append_reading, calibration_lines, compute_calibration, load_readings
from claude_usage_burn_coldwake import cold_wake_record_lines, cold_wake_records
from claude_usage_burn_desktop import cmd_calibrate_desktop
from claude_usage_burn_drill import (
    Drilldown,
    agent_budget_status,
    cold_wake_lines,
    consumer_lines,
    drilldown,
    drilldown_json,
    find_session,
    render_drilldown,
)
from claude_usage_burn_labels import LabelSet, SessionsDir, deferred_dir, resolve_labels
from claude_usage_burn_meter import (
    SHOWN_METERS,
    Figure,
    check_meter,
    effective_span,
    emit_gauge_json,
    meter_figures,
    meter_lines,
    meter_state_file,
    meters_json,
    meters_report_lines,
    models_tally,
    runway_lines,
    window_tallies,
    with_week_start_baseline,
)
from claude_usage_burn_model import (
    DEFAULT_HOURS,
    EXIT_DATA,
    EXIT_OK,
    EXIT_OVER,
    EXIT_UNCALIBRATED,
    EXIT_WARN,
    FITTED_TOKENS_PER_PERCENT,
    LIMIT_LOOKBACK_HOURS,
    BurnError,
    ScanResult,
    Tally,
    Weights,
)
from claude_usage_burn_report import (
    _fit_label,
    _n,
    render_report,
    report_json,
    session_table,
)
from claude_usage_burn_scan import Aggregate, aggregate, paris_label, scan, scan_files


def _scan_window(
    root_text: str, hours: float, now: datetime | None, limits: bool = True
) -> tuple[Aggregate, ScanResult]:
    end = now or datetime.now(UTC)
    start = end - timedelta(hours=hours)
    root = Path(root_text).expanduser()
    result = scan(root, start, end, end - timedelta(hours=LIMIT_LOOKBACK_HOURS) if limits else end)
    if not result.calls:
        raise BurnError(
            f"no assistant usage in the window {paris_label(start)} -> {paris_label(end)} "
            f"under {root} ({result.scan_line()})"
        )
    return aggregate(result.calls, start, end), result


def cmd_report(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser()
    sessions_dir = deferred_dir(args.sessions_dir)  # expanded only once a session needs metadata
    if args.session is not None:
        return _cmd_drilldown(args, root, sessions_dir)
    hours = args.hours if args.hours is not None else DEFAULT_HOURS
    agg, result = _scan_window(args.root, hours, args.now)
    labels = resolve_labels(root, sessions_dir, agg.sessions)
    tallies = {m: models_tally(agg.window.by_model, m) for m in SHOWN_METERS}
    if args.json:
        payload = {**report_json(agg, args.weights, result, labels), "meters": meters_json(tallies, args.weights)}
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(render_report(agg, args.weights, result, labels))
        print("\n".join(meters_report_lines(tallies, args.weights, len(agg.sessions))))
    return EXIT_OK


def _cmd_drilldown(args: argparse.Namespace, root: Path, sessions_dir: SessionsDir) -> int:
    weights: Weights = args.weights
    ref = find_session(root, args.session)
    window: tuple[datetime, datetime] | None = None
    if args.hours is not None:
        end = args.now or datetime.now(UTC)
        window = (end - timedelta(hours=args.hours), end)
    drill = drilldown(ref, root, sessions_dir, window, weights)
    if drill.total().calls == 0:
        raise BurnError(
            f"no assistant usage for session {ref.session} ({drill.window_text}) "
            f"under {ref.project_dir} ({drill.result.scan_line()})"
        )
    if args.json:
        print(json.dumps(drilldown_json(drill, weights), indent=2, sort_keys=True))
    else:
        print(render_drilldown(drill, weights))
    return EXIT_OK


def _effective_since(args: argparse.Namespace, previous: Reading, at: datetime) -> tuple[float, str]:
    """Effective tokens burned between the previous reading and ``at``, with a scan note."""
    since, note = effective_span(args, previous.at, at, "previous reading")
    if previous.weekly_percent > args.weekly_percent:
        note += "\nweek reset detected (reading lower than the previous one): new segment"
    return since, note


def cmd_calibrate(args: argparse.Namespace) -> int:
    if args.from_desktop_history:
        if args.meter is not None:
            raise BurnError("--from-desktop-history samples the general weekly limit only; it cannot take --meter")
        return cmd_calibrate_desktop(args)
    if args.weekly_percent is None:
        raise BurnError("calibrate needs --weekly-percent P (or --from-desktop-history)")
    return _calibrate_one_reading(args)


def _new_reading(args: argparse.Namespace, readings: list[Reading], state: Path, at: datetime) -> tuple[Reading, str]:
    """The reading to record and its scan note: the tokens since the previous reading and, for the reading that
    opens a week and carries its reset instant, since that week began (hstack#4560)."""
    since: float | None = None
    scan_note = "first reading: baseline recorded, no effective-token delta yet"
    if readings:
        if at <= readings[-1].at:
            raise BurnError(
                f"reading at {paris_label(at)} is not after the previous reading at "
                f"{paris_label(readings[-1].at)} in {state}"
            )
        since, scan_note = _effective_since(args, readings[-1], at)
    reading = Reading(at, args.weekly_percent, since, args.weights, args.week_resets_at)
    reading, start_note = with_week_start_baseline(args, readings, reading)
    return reading, f"{scan_note}\n{start_note}" if start_note else scan_note


def _calibrate_one_reading(args: argparse.Namespace) -> int:
    state = Path(args.state_file).expanduser()
    meter = check_meter(args.meter)
    if meter is not None:
        state = meter_state_file(state, meter)
    weights: Weights = args.weights
    at: datetime = args.at or datetime.now(UTC)
    readings = load_readings(state)
    if args.week_resets_at is not None and args.week_resets_at <= at:
        raise BurnError(
            f"--week-resets-at {paris_label(args.week_resets_at)} is not after the reading at {paris_label(at)}"
        )
    reading, scan_note = _new_reading(args, readings, state, at)
    append_reading(state, reading)
    readings.append(reading)
    print(f"recorded weekly {args.weekly_percent:g}% at {paris_label(at)} in {state}")
    print(scan_note)
    for line in calibration_lines(compute_calibration(readings, weights, at), weights):
        print(line)
    return EXIT_OK


def _load_calibration(args: argparse.Namespace, as_of: datetime) -> tuple[Path, float | None, str]:
    """(state file, effective tokens per 1%, how that rate was obtained): measured, else the fit.

    The fit (hstack#3327, QTP #16184) is stated at the DEFAULT weights; it never stands in under
    overridden weights, whose scale it does not describe.
    """
    state = Path(args.state_file).expanduser()
    calibration = compute_calibration(load_readings(state), args.weights, as_of)  # the report's end (4588 r2)
    rate = calibration.tokens_per_percent
    if rate is not None:
        return state, rate, f"calibration {_n(rate)} per 1% ({calibration.source})"
    if args.weights == Weights():
        return state, FITTED_TOKENS_PER_PERCENT, (
            f"calibration FITTED {_n(FITTED_TOKENS_PER_PERCENT)} per 1% (the 2026-10-23 multi-source fit at "
            "the default weights; two readings recorded with `calibrate` replace it)"
        )
    return state, None, ""


def _account_block(args: argparse.Namespace, rate: float | None, hours: float, end: datetime,
                   agg: Aggregate, uncounted: int = 0) -> list[str]:
    """The account %/h and hours-left line that closes every gauge output (hstack#4315)."""
    readings = load_readings(Path(args.state_file).expanduser())
    return account_lines(Path(args.root).expanduser(), readings, args.weights, rate, hours, end,
                         agg.window.total.effective(args.weights), len(agg.sessions), uncounted)


def _account_aggregate(args: argparse.Namespace, hours: float, end: datetime) -> tuple[Aggregate, int]:
    """(every transcript of the root over the gauge window, its uncounted records); empty is a zero rate."""
    start = end - timedelta(hours=hours)
    result = scan(Path(args.root).expanduser(), start, end, end - timedelta(hours=LIMIT_LOOKBACK_HOURS))
    if result.uncounted():
        print(result.uncounted_report("gauge account line (every session of the root)"), file=sys.stderr)
    return aggregate(result.calls, start, end), result.uncounted()


def _cold_wake_block(args: argparse.Namespace, drill: Drilldown, rate: float | None, hours: float) -> list[str]:
    """The cold-wake RECORDS of the session's window, each with its cost (the OVER line prices a future one)."""
    where = f"in the last {hours:g} h"
    if rate is None:
        return [f"cold-wake records {where}: UNCALIBRATED, the {args.cold_wake_percent:g}% threshold "
                "cannot be evaluated"]
    records = cold_wake_records(drill.result.calls, args.weights, args.cold_wake_percent * rate)
    return cold_wake_record_lines(records, rate, args.cold_wake_percent, where)


def _session_detail(args: argparse.Namespace, drill: Drilldown, rate: float | None, end: datetime) -> list[str]:
    """What closes a session gauge: the cold wake priced and observed, the top consumers, the account line."""
    weights: Weights = args.weights
    hours: float = args.hours
    acc, uncounted = _account_aggregate(args, hours, end)
    account = [*_account_block(args, rate, hours, end, acc, uncounted),
               *runway_lines(args, rate, acc.window.by_model, hours, end, uncounted)]
    meters = meter_figures(window_tallies(drill.result.calls), args, hours, 1, "session", rate)
    lines = meter_lines(meters, drill.total().effective(weights) / hours, rate, args, drill.ref.session)
    return [*lines, *cold_wake_lines(drill, weights, rate, args.budget_percent_per_hour),
            *_cold_wake_block(args, drill, rate, hours), *consumer_lines(drill, weights, hours, rate), *account]


def _uncalibrated(who: str, hours: float, per_hour: float, calls: int, budget: float, state: Path) -> str:
    return (
        f"{who}UNCALIBRATED: effective tokens/h over the last {hours:g} h = {_n(per_hour)} "
        f"(calls={calls}); budget {budget:.2f} %/h cannot be evaluated. "
        f"Run `calibrate --weekly-percent P` twice, an hour or more apart (state file {state})."
    )


def _cmd_gauge_session(args: argparse.Namespace) -> int:
    """Score ONE session (main context + its subagents) against the %/h budget."""
    weights: Weights = args.weights
    hours: float = args.hours
    budget: float = args.budget_percent_per_hour
    root = Path(args.root).expanduser()
    ref = find_session(root, args.session)
    end: datetime = args.now or datetime.now(UTC)
    window = (end - timedelta(hours=hours), end)
    drill = drilldown(ref, root, deferred_dir(args.sessions_dir), window, weights)
    state, rate, rate_note = _load_calibration(args, end)
    total = drill.total()
    per_hour = total.effective(weights) / hours
    who = f"session {_fit_label(drill.label)} ({ref.session[:8]})"
    _info_drill(args, drill)
    if _incomplete_gauge(drill.result):
        return EXIT_DATA
    if args.json:
        return _session_json(args, drill, per_hour, rate, rate_note)
    if rate is None:
        print(_uncalibrated(f"{who}: ", hours, per_hour, total.calls, budget, state))
        print("\n".join(_session_detail(args, drill, None, end)))
        return EXIT_UNCALIBRATED
    verdict = "OVER" if per_hour / rate > budget else "UNDER"
    print(f"{who}: estimated burn {per_hour / rate:.2f} %/h over the last {hours:g} h "
          f"(budget {budget:.2f} %/h): {verdict}")
    print(f"  effective {_n(total.effective(weights))} over {hours:g} h = {_n(per_hour)}/h (calls={total.calls}); "
          f"{rate_note}; budget = {_n(budget * rate)} effective tokens/h; weights {weights.describe()}")
    print("\n".join(_session_detail(args, drill, rate, end)))
    return EXIT_OVER if verdict == "OVER" else EXIT_OK


def _info(args: argparse.Namespace, text: str) -> None:
    """Scan and label lines: stdout, or stderr under ``--json`` so stdout stays one JSON document."""
    print(text, file=sys.stderr if args.json else sys.stdout)


def _info_drill(args: argparse.Namespace, drill: Drilldown) -> None:
    _info(args, f"{drill.result.scan_line()} subagent_meta_malformed={drill.meta_malformed}")
    _info(args, drill.labels.summary_line())


def _session_json(args: argparse.Namespace, drill: Drilldown, per_hour: float, rate: float | None, source: str) -> int:
    figures = meter_figures(window_tallies(drill.result.calls), args, args.hours, 1, "session", rate)
    general = Figure("general", "session", args.hours, per_hour, rate, args.budget_percent_per_hour, source)
    return emit_gauge_json(general, figures, args, drill.ref.session)


def _avg_meters(args: argparse.Namespace, agg: Aggregate, hours: float, active: int,
                rate: float | None) -> list[Figure]:
    tallies = {m: models_tally(agg.window.by_model, m) for m in SHOWN_METERS}
    return meter_figures(tallies, args, hours, active, f"average per session, {active} active", rate)


def _avg_json(args: argparse.Namespace, per_session_hour: float, rate: float | None, meters: list[Figure],
              source: str) -> int:
    general = Figure("general", "average per session", args.hours, per_session_hour, rate,
                     args.budget_percent_per_hour, source)  # the calibration's own note (hstack#4574)
    return emit_gauge_json(general, meters, args)


def _avg_uncalibrated(args: argparse.Namespace, agg: Aggregate, labels: LabelSet, meters: list[Figure],
                      per_session_hour: float, state: Path) -> int:
    print(_uncalibrated(f"average per session ({len(agg.sessions)} active): ", args.hours, per_session_hour,
                        agg.window.total.calls, args.budget_percent_per_hour, state))
    print(_avg_detail(args, agg, labels, meters, per_session_hour, None))
    return EXIT_UNCALIBRATED


def _avg_detail(args: argparse.Namespace, agg: Aggregate, labels: LabelSet, meters: list[Figure],
                per_session_hour: float, rate: float | None) -> str:
    account = [*_account_block(args, rate, args.hours, agg.window_end, agg),
               *runway_lines(args, rate, agg.window.by_model, args.hours, agg.window_end)]
    lines = meter_lines(meters, per_session_hour, rate, args)
    return "\n".join([*lines, *session_table(agg, labels, args.weights, rate), *account])


def _incomplete_gauge(result: ScanResult) -> bool:
    if not result.uncounted():
        return False
    print("INCOMPLETE: some transcript usage could not be counted; budget compliance UNKNOWN.")
    print(f"gauge: {result.uncounted()} uncounted record(s), first at {result.uncounted_at}; "
          f"{result.scan_line()}", file=sys.stderr)
    return True


def cmd_gauge(args: argparse.Namespace) -> int:
    """The AVERAGE burn per active session against the per-session %/h budget.

    OPERATOR RULING 2026-10-22: "talk to me only on average burn per hour per session in all
    figures you show so that I can compare". A summed account %/h is never printed.
    """
    if args.session is not None:
        return _cmd_gauge_session(args)
    weights: Weights = args.weights
    hours: float = args.hours
    budget: float = args.budget_percent_per_hour
    end: datetime = args.now or datetime.now(UTC)  # ONE instant: the scan window's end and the label's (4588 r3)
    agg, result = _scan_window(args.root, hours, end, limits=False)  # the average reads usage only
    active = max(len(agg.sessions), 1)
    per_session_hour = agg.window.total.effective(weights) / hours / active
    state, rate, rate_note = _load_calibration(args, end)
    labels = resolve_labels(Path(args.root).expanduser(), deferred_dir(args.sessions_dir), agg.sessions)
    _info(args, result.scan_line())
    _info(args, labels.summary_line())
    if _incomplete_gauge(result):
        return EXIT_DATA
    meters = _avg_meters(args, agg, hours, active, rate)
    if args.json:
        return _avg_json(args, per_session_hour, rate, meters, rate_note)
    if rate is None:
        return _avg_uncalibrated(args, agg, labels, meters, per_session_hour, state)
    verdict = "OVER" if per_session_hour / rate > budget else "UNDER"
    print(f"average per session ({len(agg.sessions)} active): {per_session_hour / rate:.2f} %/h "
          f"over the last {hours:g} h (budget {budget:.2f} %/h per session): {verdict}")
    print(f"  effective {_n(per_session_hour)}/h per session; {rate_note}; "
          f"budget = {_n(budget * rate)} effective tokens/h per session; weights {weights.describe()}")
    print(_avg_detail(args, agg, labels, meters, per_session_hour, rate))
    return EXIT_OVER if verdict == "OVER" else EXIT_OK


def whole_transcript(root: Path, path: Path) -> tuple[Tally, ScanResult]:
    """Every call of ONE transcript, all time: the per-agent accounting of ``agent-budget`` and ``agents``."""
    result = scan_files(
        root, [path], datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC)
    )
    used = Tally()
    for call in result.calls:
        used.add(call)
    return used, result


def cmd_agent_budget(args: argparse.Namespace) -> int:
    """Read ONLY the one subagent transcript (cheap enough to poll every couple of minutes)."""
    root = Path(args.root).expanduser()
    agent = str(args.agent).removeprefix("agent-")
    path = find_session(root, args.session).subagent_transcript(agent)
    if not path.is_file():
        raise BurnError(f"subagent transcript not found: {path}")
    used, result = whole_transcript(root, path)
    effective = used.effective(args.weights)
    maximum: float = args.max_effective
    warn: float = args.warn_fraction
    status = agent_budget_status(effective, maximum, warn)
    print(f"agent {agent}: {effective:.0f}/{maximum:.0f} effective ({100.0 * effective / maximum:.1f}%)")
    if status == EXIT_OVER:
        print(f"OVER: at or over the max of {maximum:.0f} effective tokens; stop this agent")
    elif status == EXIT_WARN:
        print(f"WARN: at or above {warn:.0%} of the max; time to wrap up")
    if result.uncounted() or result.partial_tail:
        print(result.scan_line())
    if result.uncounted() and status != EXIT_OVER:
        # Uncounted usage only makes the true total larger: OVER stands, anything else cannot be certified (#3439).
        print(f"agent-budget: {path}: {result.uncounted()} record(s) whose usage could not be counted; "
              f"{effective:.0f} effective is only a lower bound, so no OK/WARN verdict", file=sys.stderr)
        return EXIT_DATA
    return status
