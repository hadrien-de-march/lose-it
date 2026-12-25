"""``agents --session <id>``: each subagent of a session with its launch model, effort and burn (hstack#4276).

Operator directive 2026-11-14 (#4275, #4276): every subagent launch sets its
model and effort, and a default launch must show after the fact. The model and
effort are read from the PARENT transcript's Agent tool_use input, i.e. the
launch as written, not the model the harness then picked: ``default`` means the
launch left the field unset. The subagent's ``agent-<id>.meta.json`` names the
tool_use that launched it (``toolUseId``); with no such link the cells read
``unknown``. The burn is the subagent transcript's whole effective-token total,
the same accounting ``agent-budget`` uses.

Each launch also carries its declared task class, read from its ``Task class:`` line by the Agent gate's own
parser (``agent_effort_gate.task_class``), so the audit counts the class mix the gate enforces (hstack#4659).
The gate ships wherever these scripts ship: with the ``scripts`` group, and with the ``claude`` group alone.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agent_effort_gate import CEILINGS
from agent_effort_gate import task_class as gate_task_class
from claude_usage_burn_cmds import whole_transcript
from claude_usage_burn_drill import SessionRef, find_session
from claude_usage_burn_model import EXIT_DATA, EXIT_OK, FITTED_TOKENS_PER_PERCENT, BurnError, JsonObject, Weights
from claude_usage_burn_report import clean_label
from claude_usage_burn_scan import agent_id_from_path, paris_label

LAUNCH_TOOLS = frozenset({"Agent", "Task"})
UNSET = "default"
UNKNOWN = "unknown"
#: The class of a launch with no valid ``Task class:`` line (none, or one naming no class the gate knows).
NO_CLASS = "none"
#: Every class a launch can declare, in the gate's order, then ``none``.
TASK_CLASSES = (*CEILINGS, NO_CLASS)


@dataclass(frozen=True)
class Launch:
    """One Agent tool_use of the parent transcript, as the parent wrote it."""

    at: datetime | None
    description: str | None
    model: str
    effort: str
    task_class: str = NO_CLASS


@dataclass(frozen=True)
class AgentRow:
    """One subagent: its launch (``None`` when no launch record links to it) and its burn."""

    agent: str
    launch: Launch | None
    description: str
    effective: float
    lower_bound: bool


def _setting(tool_input: JsonObject, key: str) -> str:
    value = tool_input.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else UNSET


def declared_class(tool_input: JsonObject) -> str:
    """The launch's declared task class, by the Agent gate's own parser; no valid ``Task class:`` line is ``none``."""
    try:
        return gate_task_class(tool_input)
    except ValueError:
        return NO_CLASS


def _instant(value: object, where: str, problems: list[str] | None) -> datetime | None:
    """The launch time; an unparseable one reads unknown AND is recorded in ``problems`` (never silent)."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        if problems is not None:
            problems.append(f"{where}: launch timestamp {value!r} is not ISO-8601: {exc!r}; it reads {UNKNOWN}")
        return None


def launches_in(record: object, where: str = "", problems: list[str] | None = None) -> dict[str, Launch]:
    """tool_use id -> launch, for every Agent tool_use block of one assistant record.

    Only the assistant record that made the call is read. Claude Code also writes ``api-request-blob``
    records, request payloads that replay earlier calls with no timestamp; read as launches, they overwrote
    the timestamped one, so the launch read "no timestamp" and counted in every window (hstack#4584).
    ``where`` names the record (path:line) in the problems appended for a bad launch timestamp.
    """
    if not isinstance(record, dict) or record.get("type") != "assistant":
        return {}
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    found: dict[str, Launch] = {}
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") != "tool_use" or block.get("name") not in LAUNCH_TOOLS:
            continue
        tool_id, tool_input = block.get("id"), block.get("input")
        if isinstance(tool_id, str) and isinstance(tool_input, dict) and isinstance(record, dict):
            at = _instant(record.get("timestamp"), f"{where} (tool_use {tool_id})", problems)
            fields = {str(key): value for key, value in tool_input.items()}
            found[tool_id] = Launch(at, clean_label(fields.get("description")), _setting(fields, "model"),
                                    _setting(fields, "effort"), declared_class(fields))
    return found


def read_launches(path: Path) -> tuple[dict[str, Launch], list[str]]:
    """Every launch of the parent transcript, and one failure line per tool_use line that did not parse
    or whose launch timestamp is invalid."""
    launches: dict[str, Launch] = {}
    bad: list[str] = []
    try:
        with path.open("rb") as handle:
            for number, raw in enumerate(handle, start=1):
                if b'"tool_use"' not in raw:
                    continue
                try:
                    launches.update(launches_in(json.loads(raw), f"{path}:{number}", bad))
                except ValueError as exc:
                    bad.append(f"{path}:{number}: tool_use line did not parse: {exc!r}")
    except OSError as exc:
        raise BurnError(f"cannot read the parent transcript {path}: {exc}") from exc
    return launches, bad


def read_meta(path: Path) -> tuple[str | None, str | None, str | None]:
    """(toolUseId, description, problem) of ``agent-<id>.meta.json``; an absent file has no problem."""
    if not path.is_file():
        return None, None, None
    try:
        loaded: object = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        return None, None, f"{path}: meta file unreadable: {exc!r}"
    if not isinstance(loaded, dict):
        return None, None, f"{path}: meta file holds {type(loaded).__name__}, expected an object"
    tool_id = loaded.get("toolUseId")
    return (tool_id if isinstance(tool_id, str) else None), clean_label(loaded.get("description")), None


def _agent_row(root: Path, path: Path, launches: dict[str, Launch], weights: Weights,
               notes: list[str], errors: list[str]) -> AgentRow:
    """One subagent's row; what could not be read is appended to ``notes`` and ``errors``."""
    agent = agent_id_from_path(path)
    tool_id, meta_description, problem = read_meta(path.with_name(f"agent-{agent}.meta.json"))
    if problem:
        notes.append(f"agent {agent}: malformed meta file; its launch reads {UNKNOWN}")
        errors.append(problem)
    launch = launches.get(tool_id) if tool_id else None
    used, result = whole_transcript(root, path)
    if result.uncounted():
        errors.append(f"{path}: {result.uncounted()} usage line(s) could not be counted; the burn is a lower bound")
    description = (launch.description if launch else None) or meta_description or agent
    return AgentRow(agent, launch, description, used.effective(weights), bool(result.uncounted()))


def agent_rows(root: Path, ref: SessionRef, weights: Weights) -> tuple[list[AgentRow], list[str], list[str]]:
    """One row per subagent transcript, earliest launch first, the notes, and the input failures (path + cause)."""
    notes: list[str] = []
    errors: list[str] = []
    launches: dict[str, Launch] = {}
    if ref.main_transcript.is_file():
        launches, bad = read_launches(ref.main_transcript)
        if bad:
            notes.append(f"parent transcript: {len(bad)} tool_use problem(s); the affected launches read {UNKNOWN}")
            errors.extend(bad)
    else:
        notes.append(f"parent transcript {ref.main_transcript} is absent; every launch reads {UNKNOWN}")
        errors.append(f"parent transcript {ref.main_transcript} is absent; the launch settings could not be audited")
    try:
        paths = sorted(ref.subagents_dir.glob("agent-*.jsonl"))
    except OSError as exc:
        raise BurnError(f"cannot list subagent transcripts in {ref.subagents_dir}: {exc}") from exc
    rows = [_agent_row(root, path, launches, weights, notes, errors) for path in paths]
    rows.sort(key=lambda r: (r.launch.at.timestamp() if r.launch and r.launch.at else float("inf"), r.agent))
    return rows, notes, errors


def render_rows(rows: list[AgentRow], weights: Weights) -> list[str]:
    """The table: launch (Paris), agent, model, effort, effective, % of the weekly limit, description."""
    fitted = weights == Weights()
    lines = [f"{'launched (Paris)':<21} {'agent':<18} {'model':<9} {'effort':<8} {'effective':>12} "
             f"{'%wk':>6}  description"]
    for row in rows:
        at = paris_label(row.launch.at) if row.launch and row.launch.at else UNKNOWN
        model = row.launch.model if row.launch else UNKNOWN
        effort = row.launch.effort if row.launch else UNKNOWN
        effective = f"{'>=' if row.lower_bound else ''}{row.effective:,.0f}"
        share = f"{row.effective / FITTED_TOKENS_PER_PERCENT:.2f}" if fitted else "-"
        lines.append(f"{at:<21} {row.agent[:18]:<18} {model:<9} {effort:<8} {effective:>12} {share:>6}  "
                     f"{row.description}")
    return lines


def cmd_agents(args: argparse.Namespace) -> int:
    """Print every subagent of ONE session with its launch model, effort and burn."""
    root = Path(args.root).expanduser()
    weights: Weights = args.weights
    ref = find_session(root, args.session)
    rows, notes, errors = agent_rows(root, ref, weights)
    unset = sum(1 for r in rows if r.launch and UNSET in (r.launch.model, r.launch.effort))
    print(f"Subagents of session {ref.session} ({len(rows)}; model and effort as set at launch, "
          f"{UNSET!r} = left unset, {UNKNOWN!r} = no launch record):")
    if rows:
        print("\n".join(render_rows(rows, weights)))
    total = sum(r.effective for r in rows)
    share = f", {total / FITTED_TOKENS_PER_PERCENT:.2f}% of the weekly limit (fitted)" if weights == Weights() else ""
    print(f"total: {total:,.0f} effective{share}; {unset} launch(es) left model or effort unset")
    for note in notes:
        print(f"note: {note}")
    if any(r.lower_bound for r in rows):
        print("note: '>=' marks an agent whose transcript holds usage that could not be counted (a lower bound)")
    for error in errors:
        print(f"claude_usage_burn: ERROR: {error}", file=sys.stderr)
    return EXIT_DATA if errors else EXIT_OK
