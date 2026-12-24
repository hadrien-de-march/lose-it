#!/usr/bin/env python3
"""Claude Code PreToolUse gate: a subagent launch sets model and effort, states its task class, stays in its tier.

Claude's Agent and SendMessage use this hook. The Fable sibling owns the pool cap on launches and resumes, the budget
sibling a launch's run-fit check and overall gate. The Codex adapter reuses the task-class, refusal and logged-override
procedure with native model and effort tiers. See CLAUDE.md, “Subagent launches”, for the directives and the policy.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import TextIO

PREFIX = "hstack/agent-effort-gate"
GATED_TOOL = "Agent"
# A resume keeps the subagent's model, so a Fable subagent resumed round after round keeps burning Fable.
RESUME_TOOL = "SendMessage"
FABLE_MODULE, ACTOR_MODULE = "agent_effort_gate_fable", "agent_effort_gate_actor"
CACHE_MODULE = "agent_effort_gate_cache"  # the transcript cache across hook runs: ``remember_transcripts``
SPLIT_MODULE, RUNWAY_MODULE = "agent_effort_gate_split", "agent_effort_gate_runway"  # the pool-split reader, the runway
OVERLOAD_MODULE = "agent_effort_gate_overload"  # a8: a NEW launch is held while the API is overloaded
BUDGET_MODULE, BUDGET_KEY, BUDGET_LOG_NAME = "agent_effort_gate_budget", "Budget override:", "budget-overrides.jsonl"
UNGATED_EFFORTS = ("low", "medium")  # the overall gate's lever: over budget, a new launch's effort goes down first
REQUIRED_FIELDS = ("model", "effort")
# A fork inherits its parent's model, so it has no model of its own to choose.
EXEMPT_SUBAGENT_TYPE = "fork"
ALLOW, REFUSE = 0, 2

CLASS_KEY, OVERRIDE_KEY = "Task class:", "Tier override:"
# Where the class and override lines are read, in this order; the first line found wins.
TAGGED_FIELDS = ("prompt", "description")
MODEL_ORDER, EFFORT_ORDER = ("haiku", "sonnet", "opus", "fable"), ("low", "medium", "high", "xhigh", "max")
# The highest (model, effort) each class may ask for; None is no ceiling.
CEILINGS: dict[str, tuple[str, str] | None] = {
    "mechanical": ("haiku", "low"),
    "investigation": ("sonnet", "medium"),
    "critical": None,
}
# The same user-level directory the agent action audit writes (scripts/agent-action-audit.sh).
OVERRIDE_LOG_DIR_ENV, OVERRIDE_LOG_NAME = "HSTACK_AGENT_AUDIT_DIR", "tier-overrides.jsonl"
# The gauge's last pool split and the warnings it raised here. scripts/claude_usage_burn_split.py writes the split and
# keeps identical copies of OVERRIDE_LOG_DIR_ENV, SPLIT_STATE_NAME, the two verdicts below and audit_dir()'s default;
# this hook runs under `python3 -I` and cannot import it, so tests/test_pool_split_constants_parity.py pins them equal.
SPLIT_STATE_NAME, SPLIT_WARNING_LOG_NAME = "pool-split.json", "pool-split-warnings.jsonl"
# Older than this, a split describes an hour that is over: routing on it would warn about a past imbalance.
SPLIT_MAX_AGE_SECONDS = 30 * 60
# A window end this far ahead of the hook's clock is still read (two hosts' clocks drift); further is corrupt.
SPLIT_CLOCK_SKEW_SECONDS = 5 * 60
FABLE_HEAVY = "Fable-heavy"

TIERS = "mechanical = at most haiku and low effort; investigation = at most sonnet and medium; critical = no ceiling"
HOW_TO = (
    f"Add one line, alone on its line in the prompt or description: `{CLASS_KEY} mechanical`, "
    f"`{CLASS_KEY} investigation` or `{CLASS_KEY} critical` (the first such line counts). A launch "
    f"that needs more than its class's ceiling also adds a line `{OVERRIDE_KEY} <reason>` with a "
    "non-empty reason; the override is logged."
)
POLICY = (
    "Set `model` and `effort` on every subagent launch, chosen for the task class "
    '(operator directive 2026-11-14: "do not silently do that", "you should optimize the '
    'model/effort of subagents for each tasks"; operator ruling 2026-11-14: "Gate enforces tier"). '
    f"Ceilings: {TIERS}. Mechanical is polling, CI watching, reruns, PR mechanics, data staging and "
    "fixed queries; investigation is read-only research, audit, census or measurement; critical is "
    "code on the repository's critical path, an operator-ruling change, or anything reviewed before "
    "merge (Opus, medium effort to start; high for code that can move money or break a deploy, for the "
    "merge path and for a round after a HIGH). Batch a mechanical chore into ONE cheap runbook agent "
    "instead of doing it call by call. Announce the launch with its model, its effort and the "
    "session's measured burn. Over the long-term budget, lower the model or effort of new launches "
    "and say so, and hold launches only as a last resort; never lower effort silently. A Fable launch "
    "or resume is refused while the session's Fable burn over max(3 h, its median Fable run / the cap) is at or over "
    "its Fable cap, and a Fable launch when its expected run does not fit what that window leaves: for the Fable pool "
    "the lever is the model, never the effort. A launch above medium effort is refused while the session's overall "
    f"burn over max(3 h, its median run / the cap) is at or over its /goal's general cap. `{BUDGET_KEY} <reason>` "
    "passes those two checks, logged. A Fable launch or resume is also refused while the account's weekly-limit runway "
    "(the gauge's `account` line) is shorter than the hours to its weekly reset; an unknown runway only warns, and "
    f"`{BUDGET_KEY} <reason>` passes it too, logged. A NEW launch (never a resume) is held after repeated API 529s "
    "(2 in 10 min by default, `agent_hooks.launch_overload`); `Overload override: <reason>` passes it, logged. "
    f'A launch with subagent_type "{EXEMPT_SUBAGENT_TYPE}" is exempt: it inherits its parent\'s model.'
)


class UnreadableHookInput(ValueError):
    """The hook input is not the JSON object Claude Code documents; the message names what is wrong."""


def parse_hook_input(raw: str) -> tuple[str, object, object, object]:
    """``(tool_name, tool_input, session_id, transcript_path)`` from the hook JSON, or raise ``UnreadableHookInput``."""
    try:
        payload: object = json.loads(raw)
    except json.JSONDecodeError as error:
        raise UnreadableHookInput(f"stdin is not JSON ({error.msg} at character {error.pos})") from error
    if not isinstance(payload, dict):
        raise UnreadableHookInput(f"expected a JSON object on stdin, got {type(payload).__name__}")
    tool_name: object = payload.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name:
        raise UnreadableHookInput(f"expected `tool_name` to be a non-empty string, got {tool_name!r}")
    return tool_name, payload.get("tool_input"), payload.get("session_id"), payload.get("transcript_path")


def launch_fields(tool_input: object) -> dict[str, object]:
    """``tool_input`` as the JSON object an Agent launch carries, or raise ``UnreadableHookInput``."""
    if not isinstance(tool_input, dict):
        raise UnreadableHookInput(f"expected `tool_input` to be a JSON object, got {type(tool_input).__name__}")
    return {str(key): value for key, value in tool_input.items()}


def missing_fields(tool_input: object) -> list[str]:
    """The required launch fields ``tool_input`` leaves unset or empty; none for a fork."""
    fields = launch_fields(tool_input)
    if fields.get("subagent_type") == EXEMPT_SUBAGENT_TYPE:
        return []
    return [name for name in REQUIRED_FIELDS if not (isinstance(value := fields.get(name), str) and value.strip())]


def tagged_value(fields: dict[str, object], key: str) -> str | None:
    """The text after ``key`` on the first line that starts with it (surrounding blanks ignored), else None."""
    for field in TAGGED_FIELDS:
        text: object = fields.get(field)
        for line in text.splitlines() if isinstance(text, str) else ():
            if (stripped := line.strip()).startswith(key):
                return stripped[len(key) :].strip()
    return None


def task_class(fields: dict[str, object]) -> str:
    """The launch's task class: the first word after ``Task class:``. Raises ``ValueError`` naming the defect."""
    value = tagged_value(fields, CLASS_KEY)
    if value is None:
        raise ValueError(f"no `{CLASS_KEY}` line in the prompt or description")
    word = value.split(maxsplit=1)[0] if value else ""
    if word not in CEILINGS:
        raise ValueError(f"`{CLASS_KEY} {value}` names no class; expected one of {', '.join(CEILINGS)}")
    return word


def model_family(model: str) -> str | None:
    """The family a model name or full id belongs to (``claude-sonnet-5-5`` is sonnet); None when not exactly one."""
    tokens = set(re.split(r"[^a-z0-9]+", model.strip().lower()))
    families = [family for family in MODEL_ORDER if family in tokens]
    return families[0] if len(families) == 1 else None


def is_fable_model(model: object) -> bool:
    """The ONE Fable test for the cap check and the split warning, as the sibling reads a model: "fable5" is Fable."""
    return "fable" in str(model).lower()


def _above(order: tuple[str, ...], asked: str | None, ceiling: str, what: str, raw: str) -> str | None:
    if asked is None:
        return f"{what} {raw!r} is not one of {' < '.join(order)}"
    return f"{what} {asked} is above {ceiling}" if order.index(asked) > order.index(ceiling) else None


def ceiling_breaches(klass: str, model: str, effort: str) -> list[str]:
    """Why ``model``/``effort`` exceed ``klass``'s ceiling; empty when within it. Unknown values exceed a ceiling."""
    ceiling = CEILINGS[klass]
    if ceiling is None:
        return []
    max_model, max_effort = ceiling
    known_effort = normalized if (normalized := effort.strip().lower()) in EFFORT_ORDER else None
    breaches = [_above(MODEL_ORDER, model_family(model), max_model, "model", model),
                _above(EFFORT_ORDER, known_effort, max_effort, "effort", effort)]
    return [breach for breach in breaches if breach is not None]


def default_override_log() -> Path:
    """``$HSTACK_AGENT_AUDIT_DIR/tier-overrides.jsonl``, by default under ``~/.hstack/agent-audit`` (never a repo)."""
    return audit_dir() / OVERRIDE_LOG_NAME


def append_override(log: Path, entry: dict[str, object]) -> None:
    """Append one JSON line to ``log``, creating its directory; an ``OSError`` propagates."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def _ceiling_text(klass: str) -> str:
    return "none" if (ceiling := CEILINGS[klass]) is None else f"{ceiling[0]} and {ceiling[1]} effort"


def tier_decision(fields: dict[str, object], session: object, override_log: Path | None, *,
                  tool: str = GATED_TOOL, policy: str = POLICY,
                  breaches_for: Callable[[str, str, str], list[str]] = ceiling_breaches,
                  ceiling_for: Callable[[str], str] = _ceiling_text) -> tuple[int, str]:
    """Allow a launch within its class's tier, or above it with a logged override; refuse otherwise."""
    model, effort = str(fields["model"]).strip(), str(fields["effort"]).strip()
    asked = f"asked model {model!r}, effort {effort!r}"
    try:
        klass = task_class(fields)
    except ValueError as error:
        return REFUSE, f"{PREFIX}: {tool} launch refused, {error} ({asked}). {HOW_TO} {policy}"
    breaches = breaches_for(klass, model, effort)
    if not breaches:
        return ALLOW, ""
    stated = f"task class {klass}, ceiling {ceiling_for(klass)}, {asked}: {'; '.join(breaches)}"
    reason = tagged_value(fields, OVERRIDE_KEY)
    if not reason:
        empty = "" if reason is None else f" The `{OVERRIDE_KEY}` line has an empty reason."
        return REFUSE, f"{PREFIX}: {tool} launch refused above its tier ({stated}).{empty} {HOW_TO} {policy}"
    log = override_log or default_override_log()
    entry: dict[str, object] = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "session": session,
                                "class": klass, "model": model, "effort": effort, "reason": reason}
    try:
        append_override(log, entry)
    except OSError as error:
        return REFUSE, f"{PREFIX}: {tool} launch refused, its tier override could not be logged to {log}: {error}"
    return ALLOW, f"{PREFIX}: tier override ({stated}); reason: {reason}; logged to {log}."


def audit_dir() -> Path:
    """``$HSTACK_AGENT_AUDIT_DIR``, by default ``~/.hstack/agent-audit``: the override log and the split live there."""
    return Path(os.environ.get(OVERRIDE_LOG_DIR_ENV) or str(Path.home() / ".hstack" / "agent-audit"))


def sibling(name: str) -> ModuleType:
    """The module ``name`` beside this file (under ``python3 -I`` this directory is off ``sys.path``: appended)."""
    if (here := str(Path(__file__).resolve().parent)) not in sys.path:
        sys.path.append(here)
    return importlib.import_module(name)


def fail_open(module: str, what: str, call: Callable[[ModuleType], tuple[str | None, str]]) -> tuple[str | None, str]:
    """``call`` on the sibling ``module``; one that cannot load or run never refuses: ``what`` is allowed, warned."""
    try:
        return call(sibling(module))
    except Exception as error:  # noqa: BLE001 -- these checks refuse only on what they could read
        return None, f"{PREFIX}: WARNING, {what} allowed: {module} failed: {type(error).__name__}: {error}"


def read_split(path: Path, session: object, now: float) -> tuple[dict[str, object] | None, str]:
    """The freshest usable pool split of ``path`` (``agent_effort_gate_split.py``, moved there to keep this file under
    its size cap): a missing or stale file is ``(None, "")``, a corrupt or unreadable one ``(None, note)``."""
    split = sibling(SPLIT_MODULE)
    result: tuple[dict[str, object] | None, str] = split.read_split(
        path, session, now, SPLIT_MAX_AGE_SECONDS, SPLIT_CLOCK_SKEW_SECONDS)
    return result


def split_concern(fields: dict[str, object], entry: dict[str, object]) -> str | None:
    """Why this Fable launch leans on a Fable-heavy split, or None (hstack#4508); never a nudge TOWARD Fable (#4581)."""
    if entry.get("verdict") == FABLE_HEAVY and is_fable_model(fields.get("model", "")):
        return ("a Fable launch while the gauge pool split reads Fable-heavy (Fable above its fixed 50 % line of "
                "the overall); the Fable cap of the session, not this line, decides whether Fable may run")
    return None


def fable_verdict(tool_name: str, tool_input: object, transcript: object) -> tuple[str | None, str]:
    """hstack#4581: ``agent_effort_gate_fable.py`` refuses a Fable launch, or a Fable resume, over the Fable cap. Under
    ``python3 -I`` this directory is off ``sys.path``, so it is appended after the standard library and the siblings
    load from this ``scripts/``. A sibling that cannot load or run refuses, named: escaping, it would exit 1."""
    here = str(Path(__file__).resolve().parent)
    try:
        module = sibling(FABLE_MODULE)
        verdict: tuple[str | None, str] = module.refusal(tool_name, tool_input, transcript, time.time(), os.environ)
    except Exception as error:  # noqa: BLE001 -- fails CLOSED, whatever stops the check
        return (f"{PREFIX}: {tool_name} refused: its Fable cap check {here}/{FABLE_MODULE}.py could not be loaded "
                f"or run ({type(error).__name__}: {error}). Use opus (medium; hard rows high)."), ""
    return verdict


def launch_verdict(fields: dict[str, object], session: object, transcript: object,
                   audit: Path) -> tuple[str | None, str]:
    """hstack#4694: a Fable launch's cap and run-fit checks, then, above medium effort, the overall-limit gate, by the
    sibling ``agent_effort_gate_budget.py`` (loaded as ``fable_verdict`` loads its sibling), each failure refusing,
    named. Neither runs for a non-Fable launch at low or medium effort. A budget override is logged in ``audit``."""
    fable, gated = is_fable_model(fields["model"]), str(fields["effort"]).strip().lower() not in UNGATED_EFFORTS
    if not (fable or gated):
        return None, ""
    here = str(Path(__file__).resolve().parent)
    try:
        budget = sibling(BUDGET_MODULE).LaunchBudget(
            fields, session, tagged_value(fields, BUDGET_KEY), audit / BUDGET_LOG_NAME, time.time(), append_override)
        verdict: tuple[str | None, str] = budget.verdict(transcript, fable, gated)
    except Exception as error:  # noqa: BLE001 -- fails CLOSED, whatever stops the check
        return (f"{PREFIX}: {GATED_TOOL} refused: its budget checks {here}/{BUDGET_MODULE}.py could not be loaded or "
                f"run ({type(error).__name__}: {error}). Use opus (medium; hard rows high)."), ""
    return verdict


def actor_verdict(raw: str, fields: dict[str, object], session: object, audit: Path, *, runtime: str = "claude",
                  breaches_for: Callable[[str, str, str], list[str]] = ceiling_breaches) -> tuple[str | None, str]:
    return fail_open(ACTOR_MODULE, "launch", lambda m: m.verdict(raw, fields, session, audit, runtime, breaches_for))


def runway_verdict(tool_name: str, tool_input: object, session: object, transcript: object,
                   audit: Path) -> tuple[str | None, str]:
    """``agent_effort_gate_runway.py`` (retro F20261123-3a1d2c): refuses a Fable launch or resume while the account's
    weekly-limit runway is shorter than the hours to its reset. A runway it cannot measure only warns, and so does a
    module that cannot load or run: this check never refuses on what it does not know."""
    return fail_open(RUNWAY_MODULE, tool_name, lambda runway: (
        runway.launch_verdict(launch_fields(tool_input), session, audit) if tool_name == GATED_TOOL
        else runway.resume_verdict(tool_input, transcript, audit)))


def split_warning(fields: dict[str, object], session: object, audit: Path) -> tuple[str, str]:
    """``(warning for the systemMessage, stderr note)``; a warning is also appended to ``audit``'s warnings log."""
    entry, note = read_split(audit / SPLIT_STATE_NAME, session, time.time())
    concern = None if entry is None else split_concern(fields, entry)
    if entry is None or concern is None:
        return "", note
    share, scope = entry.get("fable_share_percent"), entry.get("scope")
    measured = f"Fable share {share:.0f} % ({scope})" if isinstance(share, (int, float)) else f"({scope})"
    log = audit / SPLIT_WARNING_LOG_NAME
    record: dict[str, object] = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "session": session,
                                 "model": fields.get("model"), "effort": fields.get("effort"), "concern": concern,
                                 "split": entry}
    logged = f"Logged to {log}."
    try:
        append_override(log, record)
    except OSError as error:  # the message must not claim a log line that does not exist (hstack#4520)
        logged = f"NOT logged to {log}: {error}."
        note = " ".join(part for part in (note, f"{PREFIX}: the pool-split warning {logged}") if part)
    return (f"{PREFIX}: WARNING (launch allowed): {concern}. Measured {measured}, window end "
            f"{entry.get('window_end')}; overall = Fable/2 + non-Fable (operator 2026-11-17). {logged}"), note


def resume_outcome(tool_input: object, session: object, transcript: object, audit: Path) -> tuple[int, str, str]:
    """A SendMessage's ``(code, message, stderr note)``: the Fable cap check, then the runway guard. An allowed resume
    puts both notes in the message and on stderr."""
    refusal, fable_note = fable_verdict(RESUME_TOOL, tool_input, transcript)
    refusal, more = (refusal, "") if refusal else runway_verdict(RESUME_TOOL, tool_input, session, transcript, audit)
    shown = " ".join(part for part in (fable_note, more) if part)
    return (REFUSE, f"{refusal} {shown}".strip(), "") if refusal else (ALLOW, shown, shown)


def gate_outcome(raw: str, override_log: Path | None = None, audit: Path | None = None) -> tuple[int, str, str]:
    """The exit code, its message (a refusal, an override note, a warning) and a stderr note. ``audit`` is the one
    directory the split, its warnings and (unless ``override_log`` is given) the override log live in (hstack#4518)."""
    try:
        tool_name, tool_input, session, transcript = parse_hook_input(raw)
        if tool_name == RESUME_TOOL:
            return resume_outcome(tool_input, session, transcript, audit or audit_dir())
        if tool_name != GATED_TOOL:
            return ALLOW, "", ""
        missing, fields = missing_fields(tool_input), launch_fields(tool_input)
    except UnreadableHookInput as error:
        return REFUSE, f"{PREFIX}: launch refused, unreadable hook input: {error}. {POLICY}", ""
    if missing:
        return REFUSE, f"{PREFIX}: {GATED_TOOL} launch refused, missing: {', '.join(missing)}. {POLICY}", ""
    if fields.get("subagent_type") == EXEMPT_SUBAGENT_TYPE:
        return ALLOW, "", ""
    directory = audit or audit_dir()
    code, message = tier_decision(fields, session, override_log or directory / OVERRIDE_LOG_NAME)
    if code != ALLOW:
        return code, message, ""
    refusal, fable_note = launch_verdict(fields, session, transcript, directory)
    refusal, actor_note = (refusal, "") if refusal else actor_verdict(raw, fields, session, directory)
    refusal, runway_note = (refusal, "") if refusal else runway_verdict(tool_name, tool_input, session, transcript,
                                                                         directory)
    refusal, held_note = (refusal, "") if refusal else fail_open(  # a8: never on a resume, fails open
        OVERLOAD_MODULE, "launch", lambda held: held.verdict(fields, session, transcript, directory))
    if refusal:
        return REFUSE, f"{refusal} {fable_note}".strip(), ""
    warning, note = split_warning(fields, session, directory)
    return ALLOW, " ".join(part for part in (message, fable_note, actor_note, runway_note, held_note, warning)
                           if part), "\n".join(part for part in (note, fable_note, actor_note, runway_note, held_note) if part)


def decide(raw: str, override_log: Path | None = None, audit: Path | None = None,
           stderr: TextIO | None = None) -> tuple[int, str]:
    """The exit code and message for one hook input; a stderr note is printed to ``stderr``, never dropped."""
    code, message, note = gate_outcome(raw, override_log, audit)
    if note:
        print(note, file=stderr or sys.stderr)
    return code, message


def main(stdin: TextIO | None = None, stderr: TextIO | None = None, stdout: TextIO | None = None) -> int:
    """Read one hook input from ``stdin`` and return the hook's exit code."""
    code, message = decide((stdin or sys.stdin).read(), stderr=stderr)
    if message and code == REFUSE:
        print(message, file=stderr or sys.stderr)
    elif message:
        print(json.dumps({"systemMessage": message}), file=stdout or sys.stdout)
    return code


def remember_transcripts(audit: Path) -> None:
    """Turn on ``agent_effort_gate_cache.py`` (each transcript's verified calls kept between hook runs: a launch reads
    what was appended since). One that cannot load is named on stderr, never refuses: every file is read in full."""
    try:
        sibling(CACHE_MODULE).install(audit)
    except Exception as error:  # noqa: BLE001 -- the cache only saves time: it never decides a launch
        print(f"{PREFIX}: WARNING: no transcript cache, every transcript is read in full: {type(error).__name__}: "
              f"{error}", file=sys.stderr)


if __name__ == "__main__":
    remember_transcripts(audit_dir())
    sys.exit(main())
