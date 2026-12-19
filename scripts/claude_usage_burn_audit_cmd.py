"""The ``audit`` subcommand: one table per session over a window (hstack#4315).

OPERATOR RULING 2026-11-14 ~15:05 Paris ("Audit + account rate"): per session, main vs subagent burn, the main
activity split with its mechanical share, launches by model and effort with the Haiku count, and the cold-wake
records. Reporting only, no cap. Since hstack#4659 also the launches by declared task class (count, share, burn) and
a short sample of the most recent critical launches. The reading and the calibration are the gauge's own (``scan``/``scan_files``,
``_load_calibration``); this module only groups and prints.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from claude_usage_burn_agents import NO_CLASS, TASK_CLASSES, UNKNOWN
from claude_usage_burn_audit import CRITICAL, ClassTally, SessionAudit, audit_all
from claude_usage_burn_cmds import _load_calibration
from claude_usage_burn_coldwake import cold_wake_record_lines
from claude_usage_burn_drill import _session_files, find_session
from claude_usage_burn_kinds import KIND_ORDER, MECHANICAL
from claude_usage_burn_labels import deferred_dir
from claude_usage_burn_model import (
    EXIT_DATA,
    EXIT_OK,
    EXIT_UNCALIBRATED,
    PARIS,
    BurnError,
    Call,
    ScanResult,
)
from claude_usage_burn_report import _fit_label, _n, _table, resolve_labels
from claude_usage_burn_scan import paris_label, scan, scan_files


def default_since(end: datetime) -> datetime:
    """Midnight Paris of the day ``end`` falls in."""
    return end.astimezone(PARIS).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def _read_calls(args: argparse.Namespace, root: Path, window: tuple[datetime, datetime]) -> ScanResult:
    start, end = window
    if args.session is not None:
        paths, _ = _session_files(find_session(root, args.session))
        return scan_files(root, paths, start, end)
    return scan(root, start, end, end)


def _figure(effective: float, rate: float | None) -> str:
    """% of the weekly limit when there is a rate, else raw effective tokens."""
    return f"{effective / rate:.2f}" if rate else _n(effective)


def _share(part: float, whole: float) -> str:
    """``part`` as a percent of ``whole``; a main context with no usage has no share (``n/a``), never a crash."""
    return f"{100.0 * part / whole:.1f}%" if whole > 0 else "n/a"


def _head_lines(audit: SessionAudit, label: str, rate: float | None) -> list[str]:
    agents = sum(len(t.burns) for t in audit.tiers.values())
    unit = "%wk" if rate else "effective"
    return [
        f'Session {audit.key[1]} "{label}" project {audit.key[0]}',
        f"  main {_figure(audit.main, rate)} {unit} ({audit.main_calls} calls); subagents "
        f"{_figure(audit.subagent, rate)} {unit} ({agents} agent(s)); total {_figure(audit.total, rate)} {unit}",
    ]


def _activity_lines(audit: SessionAudit, rate: float | None) -> list[str]:
    if not audit.activity:
        return ["  main activity: none"]
    rows = [
        [kind + ("*" if kind in MECHANICAL else ""), _n(audit.activity[kind][0]),
         _figure(audit.activity[kind][1], rate), _share(audit.activity[kind][1], audit.main)]
        for kind in KIND_ORDER if kind in audit.activity
    ]
    table = _table(["activity", "calls", "%wk" if rate else "effective", "share of main"], rows)
    return ["  main activity (* = mechanical):", *(f"    {line}" for line in table),
            f"  mechanical share of main: {100.0 * audit.mechanical_share():.1f}%"]


def _tier_lines(audit: SessionAudit, rate: float | None) -> list[str]:
    lines = [f"  launches in the window: {audit.launches}; Haiku: {audit.haiku_launches}; "
             f"model or effort left unset: {audit.unset_launches}"]
    if not audit.tiers:
        return lines
    rows = [[model, effort, str(len(tier.burns)), _figure(sum(tier.burns), rate), _figure(tier.median(), rate)]
            for (model, effort), tier in sorted(audit.tiers.items())]
    table = _table(["model", "effort", "agents", "total", "median"], rows, left=frozenset({0, 1}))
    return [*lines, "  subagents by launch model and effort (total and median per agent, "
            f"{'%wk' if rate else 'effective'}):", *(f"    {line}" for line in table)]


def _class_lines(audit: SessionAudit, rate: float | None) -> list[str]:
    """The launches by declared task class (hstack#4659); a window with no launch and no subagent prints nothing."""
    if not audit.classes:
        return []
    extra = [UNKNOWN] if UNKNOWN in audit.classes else []
    rows: list[list[str]] = []
    for name in (*TASK_CLASSES, *extra):
        tally = audit.classes.get(name, ClassTally())
        rows.append([name, str(tally.launches), _share(tally.launches, audit.launches), str(tally.agents),
                     _figure(tally.burn, rate), _share(tally.burn, audit.subagent)])
    table = _table(["class", "launches", "share", "agents", "burn", "share of subagents"], rows)
    return [f"  launches by declared task class ({NO_CLASS} = no valid `Task class:` line, {UNKNOWN} = a subagent "
            f"with no launch record; burn of their subagents in the window, {'%wk' if rate else 'effective'}):",
            *(f"    {line}" for line in table), *_critical_lines(audit)]


def _critical_lines(audit: SessionAudit) -> list[str]:
    """The most recent critical launches, so a reader can judge whether each really was critical."""
    if not audit.critical_sample:
        return []
    total = audit.classes[CRITICAL].launches
    rows = [[paris_label(x.at) if x.at and x.at.tzinfo else UNKNOWN, x.model, x.effort, x.description or "-"]
            for x in audit.critical_sample]
    table = _table(["launched (Paris)", "model", "effort", "description"], rows, left=frozenset({0, 1, 2, 3}))
    return [f"  the {len(rows)} most recent of {total} critical launch(es):", *(f"    {line}" for line in table)]


def _session_block(audit: SessionAudit, label: str, rate: float | None, threshold_percent: float) -> list[str]:
    if rate is None:
        cold = [f"  cold-wake records: UNCALIBRATED, the {threshold_percent:g}% threshold cannot be evaluated"]
    else:
        cold = cold_wake_record_lines(audit.cold_wakes, rate, threshold_percent, "in the window") or [
            "  cold-wake records: none"]
    return [*_head_lines(audit, label, rate), *_activity_lines(audit, rate), *_tier_lines(audit, rate),
            *_class_lines(audit, rate), *cold, ""]


def _calls_of(result: ScanResult) -> list[Call]:
    if not result.calls:
        raise BurnError(f"no assistant usage in the audit window ({result.scan_line()})")
    return result.calls


def cmd_audit(args: argparse.Namespace) -> int:
    """Print one block per session (biggest first) over ``--since`` .. ``--until`` (default: today, Paris)."""
    root = Path(args.root).expanduser()
    end: datetime = args.until or args.now or datetime.now(UTC)
    start: datetime = args.since or default_since(end)
    if start >= end:
        raise BurnError(f"audit window is empty: {paris_label(start)} -> {paris_label(end)}")
    _, rate, rate_note = _load_calibration(args, end)  # the window's end: --until wins over --now (4588 r2)
    result = _read_calls(args, root, (start, end))
    threshold = args.cold_wake_percent * rate if rate else float("inf")
    audits = audit_all(root, _calls_of(result), (start, end), args.weights, threshold)
    labels = resolve_labels(root, deferred_dir(args.sessions_dir), [a.key for a in audits])
    print(f"Audit {paris_label(start)} -> {paris_label(end)} ({len(audits)} session(s)); {rate_note or 'UNCALIBRATED'}")
    print(result.scan_line())
    print(labels.summary_line())
    shown = audits[: args.top]
    print("\n".join(line for a in shown for line in _session_block(a, _fit_label(labels.labels[a.key]), rate,
                                                                    args.cold_wake_percent)))
    return _closing(audits, shown, rate, result, args.weights.describe())


def _closing(audits: list[SessionAudit], shown: list[SessionAudit], rate: float | None, result: ScanResult,
             weights_text: str) -> int:
    main, sub = sum(a.main for a in audits), sum(a.subagent for a in audits)
    unit = "%wk" if rate else "effective tokens"
    print(f"ALL {len(audits)} session(s): main {_figure(main, rate)} {unit}, subagents {_figure(sub, rate)} {unit}, "
          f"total {_figure(main + sub, rate)} {unit}; weights {weights_text}")
    if len(shown) < len(audits):
        print(f"  ({len(audits) - len(shown)} smaller session(s) not shown; --top N shows more)")
    failures = [p for a in audits for p in a.problems]
    for problem in failures:
        print(f"claude_usage_burn: ERROR: {problem}", file=sys.stderr)
    if result.uncounted():
        print(result.uncounted_report("audit"), file=sys.stderr)
        print(f"INCOMPLETE: {result.uncounted()} transcript record(s) could not be counted; every figure is a "
              f"lower bound (first at {', '.join(result.uncounted_at)})")
    if failures or result.uncounted():
        return EXIT_DATA
    return EXIT_OK if rate else EXIT_UNCALIBRATED
