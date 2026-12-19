"""Per-session drilldown: one session's main thread and subagents."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from claude_usage_burn_model import (
    EXIT_OK,
    EXIT_OVER,
    EXIT_WARN,
    MIN_SESSION_PREFIX,
    PARIS,
    SESSION_UUID,
    TOP_CONSUMERS,
    BurnError,
    Call,
    JsonObject,
    ScanResult,
    Tally,
    Weights,
)
from claude_usage_burn_report import LabelSet, _labels_json, _n, _table, clean_label, resolve_labels
from claude_usage_burn_scan import _as_obj, agent_id_from_path, paris_label, scan_files


@dataclass(frozen=True)
class SessionRef:
    project: str
    session: str
    project_dir: Path

    @property
    def main_transcript(self) -> Path:
        return self.project_dir / f"{self.session}.jsonl"

    @property
    def subagents_dir(self) -> Path:
        return self.project_dir / self.session / "subagents"

    def subagent_transcript(self, agent: str) -> Path:
        return self.subagents_dir / f"agent-{agent}.jsonl"


def find_session(root: Path, prefix: str) -> SessionRef:
    """Resolve a session uuid or unique prefix to its project directory."""
    if len(prefix) < MIN_SESSION_PREFIX:
        raise BurnError(
            f"session prefix {prefix!r} is shorter than {MIN_SESSION_PREFIX} characters"
        )
    if not root.is_dir():
        raise BurnError(f"transcript root {root} is not a readable directory")
    matches: dict[tuple[str, str], Path] = {}
    try:
        with os.scandir(root) as projects:
            for project in sorted(projects, key=lambda e: e.name):
                if not project.is_dir():
                    continue
                with os.scandir(project.path) as entries:
                    for entry in entries:
                        session = entry.name.removesuffix(".jsonl")
                        if SESSION_UUID.fullmatch(session) and session.startswith(prefix):
                            matches[(project.name, session)] = Path(project.path)
    except OSError as exc:
        raise BurnError(f"cannot list sessions under {root}: {exc}") from exc
    if not matches:
        raise BurnError(f"no session matching {prefix!r} under {root}")
    if len(matches) > 1:
        shown = ", ".join(f"{p}/{s}" for p, s in sorted(matches)[:5])
        raise BurnError(f"session prefix {prefix!r} is ambiguous ({len(matches)} matches: {shown})")
    ((project_name, session_id), project_dir), *_ = matches.items()
    return SessionRef(project_name, session_id, project_dir)


def read_subagent_meta(path: Path) -> tuple[str | None, str | None, bool]:
    """(description, agentType, malformed) from ``agent-<id>.meta.json``; names only, no content."""
    if not path.is_file():
        return None, None, False
    try:
        loaded: object = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None, None, True
    obj = _as_obj(loaded)
    if obj is None:
        return None, None, True
    return clean_label(obj.get("description")), clean_label(obj.get("agentType")), False


@dataclass
class DrillRow:
    who: str  # "main" or the agent id
    agent_type: str
    label: str
    tally: Tally = field(default_factory=Tally)
    first: datetime | None = None
    last: datetime | None = None

    def add(self, call: Call) -> None:
        self.tally.add(call)
        self.first = call.ts if self.first is None else min(self.first, call.ts)
        self.last = call.ts if self.last is None else max(self.last, call.ts)

    @property
    def wall_minutes(self) -> float | None:
        if self.first is None or self.last is None:
            return None
        return (self.last - self.first).total_seconds() / 60.0


@dataclass
class Drilldown:
    ref: SessionRef
    label: str
    rows: list[DrillRow]
    window_text: str
    meta_malformed: int
    result: ScanResult
    # The whole label resolution, so a malformed name source is reported, never silent (hstack#3319).
    labels: LabelSet

    def total(self) -> Tally:
        total = Tally()
        for row in self.rows:
            total.merge(row.tally)
        return total


def _session_files(ref: SessionRef) -> tuple[list[Path], list[Path]]:
    """(every transcript of the session, its subagent transcripts); refuses an empty session."""
    paths: list[Path] = []
    if ref.main_transcript.is_file():
        paths.append(ref.main_transcript)
    try:
        subagent_files = sorted(ref.subagents_dir.glob("agent-*.jsonl"))
    except OSError as exc:
        raise BurnError(f"cannot list subagent transcripts in {ref.subagents_dir}: {exc}") from exc
    paths += subagent_files
    if not paths:
        raise BurnError(f"session {ref.session} has no transcript files under {ref.project_dir}")
    return paths, subagent_files


def _drill_rows(subagent_files: list[Path], calls: list[Call]) -> tuple[dict[str, DrillRow], int]:
    """One row per agent (main context under ""), plus the count of malformed meta files."""
    rows: dict[str, DrillRow] = {"": DrillRow("main", "-", "main context")}
    meta_bad = 0
    for path in subagent_files:
        agent = agent_id_from_path(path)
        description, agent_type, bad = read_subagent_meta(path.with_name(f"agent-{agent}.meta.json"))
        meta_bad += int(bad)
        rows[agent] = DrillRow(agent, agent_type or "-", description or agent_type or agent)
    for call in calls:
        if call.agent not in rows:
            rows[call.agent] = DrillRow(call.agent, "-", call.agent)
        rows[call.agent].add(call)
    return rows, meta_bad


def drilldown(
    ref: SessionRef,
    root: Path,
    sessions_dir: Path | Callable[[], Path],
    window: tuple[datetime, datetime] | None,
    weights: Weights,
) -> Drilldown:
    """Main context plus one row per subagent of ONE session (reads only that session's files)."""
    paths, subagent_files = _session_files(ref)
    start, end = window or (
        datetime.min.replace(tzinfo=UTC),
        datetime.max.replace(tzinfo=UTC),
    )
    result = scan_files(root, paths, start, end)
    rows, meta_bad = _drill_rows(subagent_files, result.calls)
    ordered = [
        rows[""],
        *sorted((r for k, r in rows.items() if k), key=lambda r: (-r.tally.effective(weights), r.who)),
    ]
    labels = resolve_labels(root, sessions_dir, [(ref.project, ref.session)])
    window_text = (
        "entire transcript" if window is None else f"{paris_label(window[0])} -> {paris_label(window[1])}"
    )
    label = labels.labels[(ref.project, ref.session)]
    return Drilldown(ref, label, ordered, window_text, meta_bad, result, labels)


def paris_time(moment: datetime | None) -> str:
    if moment is None:
        return "-"
    try:  # ``paris_label``'s rule: never raises
        return moment.astimezone(PARIS).strftime("%Y-%m-%d %H:%M:%S %Z")
    except (OverflowError, ValueError, OSError):
        return f"<invalid instant {moment!r}>"


_DRILL_HEADERS = ["who", "type", "label", "calls", "effective", "% session", "first", "last", "wall_min"]


def _drill_cells(row: DrillRow, weights: Weights, total_eff: float) -> list[str]:
    eff = row.tally.effective(weights)
    wall = row.wall_minutes
    return [
        row.who,
        row.agent_type,
        row.label,
        _n(row.tally.calls),
        _n(eff),
        f"{100.0 * eff / total_eff:.1f}%" if total_eff > 0 else "0.0%",
        paris_time(row.first),
        paris_time(row.last),
        "-" if wall is None else f"{wall:.1f}",
    ]


def render_drilldown(drill: Drilldown, weights: Weights) -> str:
    total = drill.total()
    total_eff = total.effective(weights)
    rows = [_drill_cells(row, weights, total_eff) for row in drill.rows]
    lines = [
        f'Session {drill.ref.session} "{drill.label}" project {drill.ref.project} ({drill.window_text})',
        f"weights: {weights.describe()} (UNVALIDATED relative weights, calibrate to readings)",
        f"{drill.result.scan_line()} subagent_meta_malformed={drill.meta_malformed}",
        drill.labels.summary_line(),
        "",
        *_table(_DRILL_HEADERS, rows, left=frozenset({0, 1, 2})),
        "",
        f"SESSION TOTAL calls={_n(total.calls)} input={_n(total.input)} "
        f"cache_write={_n(total.cache_write)} cache_read={_n(total.cache_read)} "
        f"output={_n(total.output)} effective={_n(total_eff)}",
    ]
    return "\n".join(lines)


def drilldown_json(drill: Drilldown, weights: Weights) -> JsonObject:
    return {
        "session": drill.ref.session,
        "project": drill.ref.project,
        "label": drill.label,
        "window": drill.window_text,
        "weights": asdict(weights),
        "subagent_meta_malformed": drill.meta_malformed,
        "labels": _labels_json(drill.labels),
        "total": drill.total().as_json(weights),
        "rows": [
            {
                "who": row.who,
                "type": row.agent_type,
                "label": row.label,
                "first": row.first.isoformat() if row.first else None,
                "last": row.last.isoformat() if row.last else None,
                "wall_minutes": row.wall_minutes,
                **row.tally.as_json(weights),
            }
            for row in drill.rows
        ],
    }


def top_consumers(drill: Drilldown, weights: Weights, count: int) -> list[DrillRow]:
    """The session's main context and subagents with usage, biggest effective first."""
    active = [row for row in drill.rows if row.tally.calls > 0]
    return sorted(active, key=lambda r: (-r.tally.effective(weights), r.who))[:count]


def consumer_lines(
    drill: Drilldown, weights: Weights, hours: float, rate: float | None
) -> list[str]:
    """One line per top consumer (names and counts only); ``rate`` adds each one's %/h."""
    total_eff = drill.total().effective(weights)
    ranked = top_consumers(drill, weights, TOP_CONSUMERS)
    if not ranked:
        return [f"  top consumers: none (no calls in the last {hours:g} h)"]
    lines: list[str] = []
    for rank, row in enumerate(ranked, 1):
        eff = row.tally.effective(weights)
        if row.who == "main":
            what = "main context"
        else:
            kind = f" ({row.agent_type})" if row.agent_type not in ("-", row.label) else ""
            what = f'subagent {row.who} "{row.label}"{kind}'
        share = f"{100.0 * eff / total_eff:.1f}% of session" if total_eff > 0 else "0.0% of session"
        per_hour = f"{_n(eff / hours)}/h" + (f", {eff / hours / rate:.3f} %/h" if rate else "")
        lines.append(
            f"  top {rank}: {what}: effective {_n(eff)} ({share}, {per_hour}, calls={row.tally.calls})"
        )
    return lines


def agent_budget_status(used: float, maximum: float, warn_fraction: float) -> int:
    """OVER (1) at or over the max, WARN (4) at or above the warn fraction, else OK (0)."""
    if used >= maximum:
        return EXIT_OVER
    if used >= warn_fraction * maximum:
        return EXIT_WARN
    return EXIT_OK


COLD_WAKE_REMEDY = (
    "  /compact or hand off to a fresh session before scheduling more wakes; "
    "keep scheduled wakes inside the cache TTL"
)


def cold_wake_lines(drill: Drilldown, weights: Weights, rate: float | None, budget: float) -> list[str]:
    """What re-writing the main context would cost if the prompt cache expired before the next wake.

    The latest main-context call in the window is the context a cold wake re-writes as cache_creation.
    """
    mains = [call for call in drill.result.calls if call.role == "main"]
    if not mains:
        return []
    latest = max(mains, key=lambda call: call.ts)
    context = latest.input + latest.cache_write + latest.cache_read
    effective = context * weights.cache_write
    head = (
        f"cold wake: context {context:,} tokens (latest main-context call: input + cache_creation + "
        f"cache_read) = {_n(effective)} effective if re-written after the cache TTL"
    )
    if rate is None:
        return [f"{head}; UNCALIBRATED: budget {budget:.2f} %/h cannot be evaluated"]
    percent = effective / rate
    over = percent > budget
    line = f"{head} = {percent:.2f}% of weekly; budget {budget:.2f} %/h: {'COLD-WAKE OVER' if over else 'OK'}"
    return [line, COLD_WAKE_REMEDY] if over else [line]
