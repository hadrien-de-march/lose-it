"""The text and JSON burn reports (the session labels: ``claude_usage_burn_labels``)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict

# The session labels live in claude_usage_burn_labels; re-exported for this module's importers.
from claude_usage_burn_labels import LabelSet
from claude_usage_burn_labels import clean_label as clean_label
from claude_usage_burn_labels import resolve_labels as resolve_labels
from claude_usage_burn_model import (
    LABEL_MAX,
    LIMIT_LOOKBACK_HOURS,
    TOP_SESSIONS,
    JsonObject,
    LimitEvent,
    ScanResult,
    Tally,
    Weights,
    utf8_display,
)
from claude_usage_burn_scan import Aggregate, paris_label, top_sessions
from claude_usage_json_prefix import safe_text

# --------------------------------------------------------------------------- rendering


def _n(value: float) -> str:
    return f"{value:,.0f}"


def _table(
    headers: Sequence[str], rows: Sequence[Sequence[str]], left: frozenset[int] = frozenset({0})
) -> list[str]:
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(w, len(cell)) for w, cell in zip(widths, row, strict=True)]

    def fmt(cells: Sequence[str]) -> str:
        out = [
            cell.ljust(w) if i in left else cell.rjust(w)
            for i, (cell, w) in enumerate(zip(cells, widths, strict=True))
        ]
        return "  ".join(out).rstrip()

    return [fmt(headers), *(fmt(r) for r in rows)]


def _tally_cells(tally: Tally, weights: Weights) -> list[str]:
    return [
        _n(tally.calls),
        _n(tally.input),
        _n(tally.cache_write),
        _n(tally.cache_read),
        _n(tally.output),
        _n(tally.effective(weights)),
    ]


_TALLY_HEADERS = ["calls", "input", "cache_write", "cache_read", "output", "effective"]


GROUP_TABLE_ROWS = 10  # UNVALIDATED: readability cap for the text tables; --json lists every group.


def _group_table(title: str, label: str, groups: dict[str, Tally], weights: Weights) -> list[str]:
    ranked = sorted(groups.items(), key=lambda kv: (-kv[1].effective(weights), kv[0]))
    shown, rest = ranked[:GROUP_TABLE_ROWS], ranked[GROUP_TABLE_ROWS:]
    rows = [[*_tally_cells(t, weights), name] for name, t in shown]
    if rest:
        folded = Tally()
        for _name, t in rest:
            folded.merge(t)
        rows.append([*_tally_cells(folded, weights), f"(other {len(rest)} {label}s)"])
    table = _table([*_TALLY_HEADERS, label], rows, left=frozenset({len(_TALLY_HEADERS)}))
    return [title, *table]


def window_total_line(agg: Aggregate, weights: Weights) -> str:
    total = agg.window.total
    hours = (agg.window_end - agg.window_start).total_seconds() / 3600.0
    return (
        f"WINDOW TOTAL {paris_label(agg.window_start)} -> {paris_label(agg.window_end)} "
        f"({hours:g} h): calls={_n(total.calls)} input={_n(total.input)} "
        f"cache_write={_n(total.cache_write)} cache_read={_n(total.cache_read)} "
        f"output={_n(total.output)} effective={_n(total.effective(weights))} "
        f"({_n(total.effective(weights) / hours)}/h)"
    )


def latest_limits(limits: Sequence[LimitEvent]) -> dict[str, LimitEvent]:
    latest: dict[str, LimitEvent] = {}
    for event in sorted(limits, key=lambda e: e.ts):
        latest[event.rate_limit_type] = event
    return latest


def _window_hours(agg: Aggregate) -> float:
    return (agg.window_end - agg.window_start).total_seconds() / 3600.0


def _fit_label(label: str) -> str:
    """Names are already short; a long ``<project-dir>/<uuid[:8]>`` fallback keeps its tail."""
    return label if len(label) <= LABEL_MAX else "\u2026" + label[-(LABEL_MAX - 1) :]


def session_table(
    agg: Aggregate, labels: LabelSet, weights: Weights, rate: float | None = None
) -> list[str]:
    """One row per session (subagents rolled into their parent), sorted by effective tokens.

    ``rate`` (effective tokens per 1% weekly) adds each session's estimated %/h.
    """
    hours = _window_hours(agg)
    total_eff = agg.window.total.effective(weights)
    ranked = sorted(agg.sessions.items(), key=lambda kv: (-kv[1].total.effective(weights), kv[0]))
    headers = ["session", "label", "calls", "main_eff", "subagent_eff", "effective", "% total"]
    headers += ["eff/h"] + (["%/h"] if rate else [])
    rows: list[list[str]] = []
    for key, sl in ranked:
        eff = sl.total.effective(weights)
        row = [
            key[1],
            _fit_label(labels.labels[key]),
            _n(sl.total.calls),
            _n(sl.by_role.get("main", Tally()).effective(weights)),
            _n(sl.by_role.get("subagent", Tally()).effective(weights)),
            _n(eff),
            f"{100.0 * eff / total_eff:.1f}%" if total_eff > 0 else "0.0%",
            _n(eff / hours),
        ]
        if rate:
            row.append(f"{eff / hours / rate:.3f}")
        rows.append(row)
    title = f"Per session ({len(rows)}; subagents rolled into their parent; by effective tokens):"
    return [title, *_table(headers, rows, left=frozenset({0, 1}))]


def render_report(agg: Aggregate, weights: Weights, result: ScanResult, labels: LabelSet) -> str:
    lines = [
        "Claude Code token burn on this Mac (all projects, main + subagent, deduplicated per message)",
        f"weights: {weights.describe()} (UNVALIDATED relative weights, calibrate to readings)",
        result.scan_line(),
        labels.summary_line(),
        "",
        "Per hour (Paris time; the first and last hour may be partial):",
    ]
    hour_rows = []
    for start, sl in agg.buckets:
        main = sl.by_role.get("main", Tally()).effective(weights)
        sub = sl.by_role.get("subagent", Tally()).effective(weights)
        hour_rows.append([paris_label(start), *_tally_cells(sl.total, weights), _n(main), _n(sub)])
    lines += _table(["hour (Paris)", *_TALLY_HEADERS, "main_eff", "subagent_eff"], hour_rows)
    lines += ["", window_total_line(agg, weights), ""]
    lines += _group_table("Per model:", "model", agg.window.by_model, weights) + [""]
    lines += _group_table("Per project:", "project", agg.window.by_project, weights) + [""]
    lines += _group_table("Main vs subagent:", "role", agg.window.by_role, weights) + [""]
    lines += session_table(agg, labels, weights) + [""]
    lines += _limit_lines(result.limits)
    return utf8_display("\n".join(lines))  # paths may hold surrogate-escaped bytes


def _limit_lines(limits: Sequence[LimitEvent]) -> list[str]:
    latest = latest_limits(limits)
    if not latest:
        return [
            f"rate-limit records: none in the last {LIMIT_LOOKBACK_HOURS:g} h "
            "(recorded only when a limit is hit; there is no local weekly percentage)"
        ]
    out = [
        "latest rate-limit record per type (recorded only when a limit is hit, not a current %):"
    ]
    for kind, event in sorted(latest.items()):
        resets = paris_label(event.resets_at) if event.resets_at else (safe_text(event.reset_problem, 200) or "unknown")
        out.append(
            # File content is escaped only here, where it is shown; the data stays exact.
            f"  {safe_text(kind)}: status={safe_text(event.status)} at {paris_label(event.ts)} resetsAt={resets} "
            f"(session {safe_text(event.session)}, project {safe_text(event.project)})"
            + (f"; other sources: {safe_text(event.other_problems, 300)}" if event.other_problems else "")
        )
    return out


def _sessions_json(agg: Aggregate, weights: Weights, labels: LabelSet) -> list[JsonObject]:
    total_eff = agg.window.total.effective(weights)
    ranked = sorted(agg.sessions.items(), key=lambda kv: (-kv[1].total.effective(weights), kv[0]))
    return [
        {
            "session": key[1],
            "project": key[0],
            "label": labels.labels[key],
            "label_source": labels.sources[key],
            "pct_of_window": 100.0 * sl.total.effective(weights) / total_eff if total_eff else 0.0,
            "effective_per_hour": sl.total.effective(weights) / _window_hours(agg),
            **sl.as_json(weights),
        }
        for key, sl in ranked
    ]


def _scan_json(result: ScanResult) -> JsonObject:
    return {
        "files": result.files_full,
        "limit_only_files": result.files_limit_only,
        "lines": result.lines,
        "skipped_malformed": result.skipped_malformed,
        "skipped_bad_timestamp": result.skipped_bad_timestamp,
        "skipped_bad_usage": result.skipped_bad_usage,
        "duplicates_merged": result.duplicates_merged,
        "first_error": result.first_error or None,  # every count names its first cause and place
        "first_at": result.uncounted_at[0] if result.uncounted_at else None,
        "uncounted_at": list(result.uncounted_at),  # every scan field reaches the report
        "partial_tail": result.partial_tail,
        "partial_tail_at": list(result.partial_tail_at),
        "counted_sessions": len(result.counted_sessions),
    }


def _rate_limits_json(result: ScanResult) -> JsonObject:
    return {
        kind: {
            "status": event.status,
            "at": event.ts.isoformat(),
            "resets_at": event.resets_at.isoformat() if event.resets_at else None,
            "reset_problem": event.reset_problem,
            "other_problems": event.other_problems,
            "session": event.session,
            "project": event.project,
        }
        for kind, event in sorted(latest_limits(result.limits).items())
    }


def _labels_json(labels: LabelSet) -> JsonObject:
    return {
        "summary": labels.summary_line(),
        "sessions_dir_present": labels.meta_dir_present,  # null: not read
        "sessions_dir_read": labels.meta_dir_present is not None,
        "label_lines_malformed": labels.transcript_lines_malformed,
        "sessions_meta_malformed": labels.meta_files_malformed,
        "first_problem": labels.first_problem or None,
    }


def report_json(
    agg: Aggregate, weights: Weights, result: ScanResult, labels: LabelSet
) -> JsonObject:
    return {
        "window": {
            "start": agg.window_start.isoformat(),
            "end": agg.window_end.isoformat(),
            "start_paris": paris_label(agg.window_start),
            "end_paris": paris_label(agg.window_end),
        },
        "weights": asdict(weights),
        "scan": _scan_json(result),
        "window_total": agg.window.as_json(weights),
        "hourly": [
            {"hour_start": start.isoformat(), "label": paris_label(start), **sl.as_json(weights)}
            for start, sl in agg.buckets
        ],
        "sessions": _sessions_json(agg, weights, labels),
        "top_sessions": [
            {"project": project, "session": session, **sl.as_json(weights)}
            for project, session, sl in top_sessions(agg, weights, TOP_SESSIONS)
        ],
        "labels": _labels_json(labels),
        "rate_limits": _rate_limits_json(result),
    }
