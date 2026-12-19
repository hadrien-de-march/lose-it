"""``audit``: the data of one window, per session (hstack#4315).

Built on the existing readers and nothing else: ``scan``/``scan_files`` give the merged calls (their effective
tokens, role, agent and activity kinds), ``agents.read_launches``/``read_meta`` give each subagent's launch model and
effort, and ``coldwake`` finds the cold-wake records. Percentages are the callers' (the measured or fitted rate).

The launches are also counted by declared task class, with each class's subagent burn, and the most recent
``critical`` ones are kept as a short sample (hstack#4659): a fleet where nearly every launch says ``critical``
never meets the gate's class ceilings, and only the class mix shows it.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from claude_usage_burn_agents import UNKNOWN, UNSET, Launch, read_launches, read_meta
from claude_usage_burn_coldwake import ColdWake, cold_wake_records
from claude_usage_burn_drill import SessionRef
from claude_usage_burn_kinds import MECHANICAL, call_kind
from claude_usage_burn_model import Call, Tally, Weights

SessionKey = tuple[str, str]
TierKey = tuple[str, str]  # (model, effort) as the launch wrote them
HAIKU = "haiku"
CRITICAL = "critical"
#: The critical launches kept per session, most recent first; the count per class is never bounded.
CRITICAL_SAMPLE = 5


@dataclass
class ClassTally:
    """One declared task class over the window: its launches, and the subagents (and their burn) it launched."""

    launches: int = 0
    agents: int = 0
    burn: float = 0.0


@dataclass
class Tier:
    """The subagents launched at one (model, effort): each one's effective tokens in the window."""

    burns: list[float] = field(default_factory=list)

    def median(self) -> float:
        return statistics.median(self.burns) if self.burns else 0.0


@dataclass
class SessionAudit:
    """One session over the window: main vs subagent burn, the main activity split, launches, cold wakes."""

    key: SessionKey
    main: float = 0.0
    subagent: float = 0.0
    main_calls: int = 0
    activity: dict[str, tuple[int, float]] = field(default_factory=dict)
    tiers: dict[TierKey, Tier] = field(default_factory=dict)
    launches: int = 0
    haiku_launches: int = 0
    unset_launches: int = 0
    classes: dict[str, ClassTally] = field(default_factory=dict)
    critical_sample: list[Launch] = field(default_factory=list)
    cold_wakes: list[ColdWake] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def total(self) -> float:
        return self.main + self.subagent

    def mechanical(self) -> float:
        return sum(eff for kind, (_, eff) in self.activity.items() if kind in MECHANICAL)

    def mechanical_share(self) -> float:
        return self.mechanical() / self.main if self.main > 0 else 0.0


def _effective(call: Call, weights: Weights) -> float:
    one = Tally()
    one.add(call)
    return one.effective(weights)


def _split_main(audit: SessionAudit, calls: Sequence[Call], weights: Weights) -> dict[str, float]:
    """Fill the main side of the audit; return each subagent's effective tokens by agent id."""
    activity: dict[str, tuple[int, float]] = defaultdict(lambda: (0, 0.0))
    by_agent: dict[str, float] = defaultdict(float)
    for call in calls:
        eff = _effective(call, weights)
        if call.role == "main":
            kind = call_kind(call.tool_kinds)
            count, total = activity[kind]
            activity[kind] = (count + 1, total + eff)
            audit.main += eff
            audit.main_calls += 1
        else:
            by_agent[call.agent] += eff
            audit.subagent += eff
    audit.activity = dict(activity)
    return by_agent


def _in_window(launch: Launch, start: datetime, end: datetime) -> bool:
    """A launch with no usable time is counted (it cannot be shown to lie outside the window).

    A time without a zone cannot be compared with the window and no zone is guessed: the caller reports it.
    """
    return launch.at is None or launch.at.tzinfo is None or start <= launch.at < end


def _tiers(audit: SessionAudit, ref: SessionRef, by_agent: dict[str, float],
           launches: dict[str, Launch]) -> None:
    """Group each subagent's burn by the (model, effort) its launch set; no launch record reads ``unknown``."""
    for agent, eff in sorted(by_agent.items()):
        tool_id, _, problem = read_meta(ref.subagents_dir / f"agent-{agent}.meta.json")
        if problem:
            audit.problems.append(problem)
        launch = launches.get(tool_id) if tool_id else None
        key = (launch.model, launch.effort) if launch else (UNKNOWN, UNKNOWN)
        audit.tiers.setdefault(key, Tier()).burns.append(eff)
        tally = audit.classes.setdefault(launch.task_class if launch else UNKNOWN, ClassTally())
        tally.agents += 1
        tally.burn += eff


def _newest_first(item: tuple[str, Launch]) -> tuple[bool, float, str]:
    """Sort key: timed launches newest first, then a launch whose time cannot be placed; ties by tool_use id."""
    tool_id, launch = item
    at = launch.at
    if at is None or at.tzinfo is None:
        return (True, 0.0, tool_id)
    return (False, -at.timestamp(), tool_id)


def _class_counts(audit: SessionAudit, in_window: dict[str, Launch]) -> None:
    """The in-window launches per declared class, and the ``CRITICAL_SAMPLE`` most recent critical ones."""
    for launch in in_window.values():
        audit.classes.setdefault(launch.task_class, ClassTally()).launches += 1
    critical = sorted(((t, x) for t, x in in_window.items() if x.task_class == CRITICAL), key=_newest_first)
    audit.critical_sample = [launch for _, launch in critical[:CRITICAL_SAMPLE]]


def _launch_counts(
    audit: SessionAudit, launches: dict[str, Launch], window: tuple[datetime, datetime], where: Path
) -> None:
    """Launches made in the window: how many, how many Haiku, how many left model or effort unset.

    A launch with no timestamp, or one with no time zone, is counted AND recorded as a problem (exit 2), never
    skipped.
    """
    in_window: dict[str, Launch] = {}
    for tool_id, launch in launches.items():
        if launch.at is None or launch.at.tzinfo is None:
            shown = "no timestamp" if launch.at is None else f"timestamp {launch.at.isoformat()!r} with no time zone"
            audit.problems.append(f"{where}: launch {tool_id} has {shown}; it cannot be placed in the window "
                                  "and is counted in it")
        if not _in_window(launch, *window):
            continue
        in_window[tool_id] = launch
        audit.launches += 1
        audit.haiku_launches += int(HAIKU in launch.model.lower())
        audit.unset_launches += int(UNSET in (launch.model, launch.effort))
    _class_counts(audit, in_window)


def audit_session(
    root: Path, key: SessionKey, calls: Sequence[Call], window: tuple[datetime, datetime],
    weights: Weights, cold_threshold: float,
) -> SessionAudit:
    """The audit of ONE session's in-window ``calls`` (main and subagent)."""
    project, session = key
    audit = SessionAudit(key)
    by_agent = _split_main(audit, calls, weights)
    audit.cold_wakes = cold_wake_records(calls, weights, cold_threshold)
    ref = SessionRef(project, session, root if project == "(root)" else root / project)
    launches: dict[str, Launch] = {}
    if ref.main_transcript.is_file():
        launches, bad = read_launches(ref.main_transcript)
        audit.problems.extend(bad)
    elif by_agent:
        audit.problems.append(f"parent transcript {ref.main_transcript} is absent; every launch reads {UNKNOWN}")
    _tiers(audit, ref, by_agent, launches)
    _launch_counts(audit, launches, window, ref.main_transcript)
    return audit


def audit_all(
    root: Path, calls: Sequence[Call], window: tuple[datetime, datetime], weights: Weights, cold_threshold: float
) -> list[SessionAudit]:
    """One audit per session that has usage in the window, biggest first."""
    grouped: dict[SessionKey, list[Call]] = defaultdict(list)
    for call in calls:
        grouped[(call.project, call.session)].append(call)
    audits = [audit_session(root, key, group, window, weights, cold_threshold) for key, group in grouped.items()]
    return sorted(audits, key=lambda a: (-a.total, a.key))
