#!/usr/bin/env python3
"""Lint a subagent brief for the launch-sizing lines it must carry (loseit-reference-2026-12, row a1).

The grammar is EXACT LINES: a required line is ``<Key>: <value>`` alone on its line, its value matched in full by a
bounded pattern. Nothing is inferred from words elsewhere in the brief, and a key given twice is refused as ambiguous.

Every class: ``Task class: critical|investigation|mechanical``; ``Handoff: <N> tool calls, PROGRESS.md in <folder>``
with N <= 150; ``Waits: foreground chunks of at most <N<=150> s on <exit condition>; never end the turn while it runs``
(or the stop-hook form where that hook is registered; ``Monitor`` is refused: ``brief_lint_waits.py``). Critical adds
``Owns PR: #<N>`` or ``Owns PR: new: <scope>``, ``Changes: code`` and ``Failure modes: <modes and tests>``;
investigation adds ``Scope: <the one question>``; mechanical adds ``Runbook: <commands>``. ``Programme: <id>[/<row>]``,
when present, must be well formed, and ``Shape: <shape id>`` must match the plan's ``plan_shape`` when the plan declares
one (``brief_lint_shape.py``, row a2). A weekday-date pair wrong in Europe/Paris is refused (``brief_lint_weekday.py``).
What only warns (the ``Class checks:`` block, the effort, the scope, the estimate, the plan): ``brief_lint_notes.py``.
Rollout mode, ``agent_rules.brief_lint_mode`` in ``.hstack.yaml`` (or ``$HSTACK_BRIEF_LINT_MODE``): ``warn`` (the
default) lets the launch through and shows every defect as a warning; ``refuse`` refuses it with exit 2 and FAILS CLOSED
on an unreadable payload or any error; ``off`` skips the lint. ``Brief lint override: <reason>`` passes a refusal,
logged to ``$HSTACK_AGENT_AUDIT_DIR/brief-lint-overrides.jsonl`` (default ``~/.hstack/agent-audit``). A fork is exempt.
The hook runs beside ``agent_effort_gate.py`` on the Agent tool and never replaces it.
CLI: ``python3 scripts/brief_lint.py [--model <model>] [--effort <effort>] <brief file | ->``: 0 clean, 1 with defects.
Hook: ``python3 scripts/brief_lint.py --hook`` (Agent PreToolUse payload on stdin). In ``refuse`` mode a missing or
differently worded ``Waits:``, ``Handoff:`` or (critical) ``Changes:`` line is repaired, not refused: the launch is
allowed with the corrected brief as ``updatedInput`` (``brief_lint_repair.py``). A free-text value is at most 402
characters, ``Failure modes:`` 1,200; a longer one is named "too long" with both lengths.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path
from types import ModuleType

MAX_TURNS = 150
MODES, DEFAULT_MODE, MODE_ENV = ("off", "warn", "refuse"), "warn", "HSTACK_BRIEF_LINT_MODE"
TEXT_LIMIT, LIST_LIMIT = 402, 1200  # characters of a free-text value; `Failure modes:` is naturally a list
_TEXT = r"\S(?:.{0,400}\S)?"  # a bounded, non-blank, single-line value, at most TEXT_LIMIT characters
#: The value grammar of every key the lint reads; each pattern must match the WHOLE value.
GRAMMAR: dict[str, re.Pattern[str]] = {
    "Task class": re.compile(r"critical|investigation|mechanical"),
    "Handoff": re.compile(rf"(?P<turns>[0-9]{{1,3}}) tool calls, PROGRESS\.md in {_TEXT}"),
    "Waits": re.compile(  # N <= 150 s: the harness moves a foreground call to the background after ~180 s
        rf"foreground chunks of at most (?:[1-9][0-9]?|1[0-4][0-9]|150) s on {_TEXT}; "
        rf"never end the turn while it runs(?:: {_TEXT})?"
    ),
    "Owns PR": re.compile(rf"#[0-9]{{1,7}}|new: {_TEXT}"),
    "Changes": re.compile(rf"(?:code|docs|none)(?:: {_TEXT})?"),
    "Failure modes": re.compile(rf"\S(?:.{{0,{LIST_LIMIT - 2}}}\S)?"),
    "Scope": re.compile(_TEXT),
    "Runbook": re.compile(_TEXT),
    "Tier override": re.compile(_TEXT),
    "Programme": re.compile(r"[a-z0-9][a-z0-9-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9_.-]{0,63})?"),
    "Shape": re.compile(r"[a-z0-9][a-z0-9-]{0,63}"),
    "Brief lint override": re.compile(_TEXT),
}
#: What precedes the free text of a structured value (the limit binds that text only), and the keys that hold none.
TEXT_AFTER = {"Handoff": re.compile(r"[0-9]{1,3} tool calls, PROGRESS\.md in "),
              "Owns PR": re.compile(r"new: "), "Changes": re.compile(r"(?:code|docs|none): ")}
NO_TEXT = frozenset({"Task class", "Programme", "Shape"})
LINE = re.compile(r"(?P<key>[A-Z][A-Za-z ]{1,30}):(?: (?P<value>.*))?")
REQUIRED = {"Task class": "the launch gate's class",
            "Handoff": "a resumable agent states its tool-call cap and its PROGRESS.md folder",
            "Waits": "a subagent states how it waits, never under Monitor"}
BY_CLASS = {
    "critical": {"Owns PR": "one PR per critical agent", "Changes": "a critical brief declares code",
                 "Failure modes": "the modes the work must survive and their guard tests"},
    "investigation": {"Scope": "the one question or PR"},
    "mechanical": {"Runbook": "the commands to run"},
}
#: An ``Owns PR:`` that owns no PR: its scope OPENS by saying so, or says "no repo PR" anywhere.
NO_PR = re.compile(
    r"new: (?:no (?:repo |code |new )?(?:PR|pull request)|none|nothing|n/a|read[- ]only)\b.*|.*\bno repo PR\b.*",
    re.IGNORECASE,
)
READ_ONLY = re.compile(r".*\bread[- ]only\b.*", re.IGNORECASE)
#: A filled example of every line a brief must carry, printed with the defect that names it.
EXAMPLES = {
    "Task class": "Task class: investigation",
    "Handoff": "Handoff: 150 tool calls, PROGRESS.md in /tmp/scratchpad/my-task",
    "Waits": "Waits: foreground chunks of at most 150 s on its exit condition; never end the turn while it runs",
    "Owns PR": "Owns PR: #1234` (or `Owns PR: new: the lint repairs boilerplate lines",
    "Changes": "Changes: code",
    "Failure modes": "Failure modes: a stale cache passes the gate -> test it refuses; one copy edited -> regenerator "
                     "check",
    "Scope": "Scope: why does the quality lane fail on PR #1234?",
    "Runbook": "Runbook: bash scripts/remote-tests.sh tests/test_x.py, then post the PASS or FAIL line",
}
AUDIT_DIR_ENV = "HSTACK_AGENT_AUDIT_DIR"
OVERRIDE_LOG = "brief-lint-overrides.jsonl"
FIX = (
    "Required lines, each alone on its line: `Task class: <critical|investigation|mechanical>`, "
    "`Handoff: 150 tool calls, PROGRESS.md in <folder>`, `Waits: foreground chunks of at most 150 s on <exit "
    "condition>; never end the turn while it runs`; critical adds `Owns PR: #<N>` (or `new: <scope>`), "
    "`Changes: code`, `Failure modes: <modes and tests>`; investigation adds `Scope: <question>`; mechanical adds "
    "`Runbook: <commands>`."
)


def parse(text: str, root: Path | None = None) -> tuple[dict[str, str], list[str]]:
    """The values of the grammar's keys, one per key, and the defects of the lines naming one (``root``: ``lint``)."""
    values: dict[str, str] = {}
    defects: list[str] = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        line = LINE.fullmatch(raw.rstrip())
        if line is None:
            key, separator, _ = raw.partition(":")
            if separator and key in GRAMMAR:
                defects.append(f"`{key}:` requires a space before its value")
            continue
        if line.group("key") not in GRAMMAR:
            continue
        key, value = line.group("key"), line.group("value") or ""
        if key in values:
            defects.append(f"`{key}:` is given twice; a brief states each key once")
        elif key == "Waits" and (waits := load_sibling("brief_lint_waits").waits_defect(value, GRAMMAR[key], root)):
            defects.append(waits)
        elif key != "Waits" and GRAMMAR[key].fullmatch(value) is None:
            defects.append(grammar_defect(key, value))
        else:
            values[key] = value
    return values, defects


def grammar_defect(key: str, value: str) -> str:
    """The exact defect of a value its grammar refuses: its free text too long (with both lengths), else the line to
    write. A structured value (``TEXT_AFTER``) names its shape in both: shortened alone it could be refused again."""
    limit = LIST_LIMIT if key == "Failure modes" else TEXT_LIMIT
    prefix = TEXT_AFTER.get(key)
    start = prefix.match(value) if prefix else None
    size = len(value) - (start.end() if start else 0)
    shape = f"write it like `{EXAMPLES.get(key, key + ': <value>')}`"
    if key == "Changes":
        shape = load_sibling("brief_lint_reclass").CHANGES_VALUES
    if size <= limit or key in NO_TEXT:
        return f"`{key}: {value[:80]}` does not match its grammar; {shape}"
    what = "its free text" if start else "it"
    detail = f"`{key}:` is too long: {size} > {limit} characters; shorten {what} to one line of at most {limit}"
    return f"{detail}; {shape}" if prefix else detail


def missing(values: dict[str, str], wanted: dict[str, str], what: str) -> list[str]:
    """One defect per wanted key absent from ``values``, with a filled example of the line to add."""
    return [f"{what} has no valid `{key}:` line ({why}); add one alone on its line, e.g. `{EXAMPLES[key]}`"
            for key, why in wanted.items() if key not in values]


def turn_cap_defects(values: dict[str, str]) -> list[str]:
    """The Handoff cap over MAX_TURNS (at most 3 digits by the grammar, so ``int`` is bounded)."""
    handoff = values.get("Handoff")
    turns = int(handoff.split(" ", 1)[0]) if handoff is not None else 0
    return [f"`Handoff: {turns} tool calls` is over the {MAX_TURNS}-call cap"] if turns > MAX_TURNS else []


def class_defects(values: dict[str, str], text: str) -> list[str]:
    """A critical brief owns a reviewed code PR: no-PR, read-only and docs-only briefs are other classes, and the
    refusal names every line of the class to take (``brief_lint_reclass.py``)."""
    if values.get("Task class") != "critical":
        return []
    advice = load_sibling("brief_lint_reclass")
    owns, scope = values.get("Owns PR", ""), values.get("Scope", "")
    kind = values.get("Changes", "code").split(":", 1)[0]
    if NO_PR.fullmatch(owns) and kind == "docs":  # an explicit docs PR keeps its `Changes: docs` advice
        return [f"`Owns PR: {owns[:60]}` owns no code PR; {advice.changes_defect(kind)}"]
    if NO_PR.fullmatch(owns):
        return [advice.no_pr_defect(f"`Owns PR: {owns[:60]}`")]
    if READ_ONLY.fullmatch(scope):
        return [advice.no_pr_defect(f"`Scope: {scope[:60]}`")]
    mixed = load_sibling("brief_lint_repair").mixed_changes(text, values)  # here: other classes pass without the file
    return [advice.changes_defect(kind)] if kind in advice.NOT_CRITICAL_CHANGES else mixed


def load_sibling(name: str) -> ModuleType:
    """``<name>.py`` beside this script, by path: the hook runs ``python3 -I``, which puts no script directory on
    ``sys.path``."""
    path = Path(__file__).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"brief_lint: cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


def lint(text: str, model: str | None = None, root: Path | None = None) -> list[str]:
    """Every defect of ``text`` as a brief; empty when it passes. ``root`` is the repo whose plans and stop hook
    the brief is checked against (default: the repo this script sits in)."""
    values, defects = parse(text, root)
    defects += missing(values, REQUIRED, "the brief") + turn_cap_defects(values)
    if (klass := values.get("Task class")) is not None:
        defects += missing(values, BY_CLASS[klass], f"a {klass} brief")
    defects += class_defects(values, text)
    defects += load_sibling("brief_lint_weekday").weekday_defects(text)
    defects += load_sibling("brief_lint_shape").shape_defects(values, root or Path(__file__).resolve().parents[1])
    if model is not None and "fable" in model.lower() and klass == "mechanical" and "Tier override" not in values:
        defects.append("a mechanical (runbook) brief on Fable: run it on Opus high or Haiku, or add `Tier override:`")
    return defects


def notes(text: str, root: Path | None, launch: dict[str, object]) -> str:
    """The warnings that never refuse (``brief_lint_notes.py``), their own failure included; ``launch``: tool input."""
    try:
        module = load_sibling("brief_lint_notes")
        return str(module.notes(text, root or Path(__file__).resolve().parents[1], launch, load_sibling))
    except Exception as error:  # noqa: BLE001 - not swallowed: the warning names it
        return f"brief_lint: the brief's warnings were not checked ({type(error).__name__}: {error})."


def file_mode(root: Path) -> str:
    """``agent_rules.brief_lint_mode`` of ``root/.hstack.yaml`` as PyYAML reads it (an unquoted ``off`` is False there);
    warn when absent. PyYAML is imported only for a config that names the key: none is guessed without it."""
    path = root / ".hstack.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return DEFAULT_MODE
    if "brief_lint_mode" not in text:
        return DEFAULT_MODE
    try:
        import yaml

        config = yaml.safe_load(text)
    except ImportError as error:
        raise ValueError(f"brief_lint: {path} names brief_lint_mode but PyYAML is not importable here to read it "
                         f"({error}): install it, or set ${MODE_ENV}") from error
    except yaml.YAMLError as error:
        raise ValueError(f"brief_lint: {path} is not valid YAML: {error}") from error
    rules = config.get("agent_rules") if isinstance(config, dict) else None
    mode = rules.get("brief_lint_mode", DEFAULT_MODE) if isinstance(rules, dict) else DEFAULT_MODE
    return "off" if mode is False else str(mode)


def configured_mode(root: Path) -> str:
    """The rollout mode: ``$HSTACK_BRIEF_LINT_MODE``, else ``file_mode``. An unknown value raises."""
    mode = os.environ.get(MODE_ENV) or file_mode(root)
    if mode not in MODES:
        raise ValueError(f"brief_lint: mode {mode!r} is not one of {', '.join(MODES)} (agent_rules.brief_lint_mode)")
    return mode


def audit_log() -> Path:
    """Where a ``Brief lint override:`` is logged."""
    return Path(os.environ.get(AUDIT_DIR_ENV) or str(Path.home() / ".hstack" / "agent-audit")) / OVERRIDE_LOG


def log_override(reason: str, defects: list[str], log: Path) -> None:
    """Append one override record; a write failure propagates and refuses the launch."""
    log.parent.mkdir(parents=True, exist_ok=True)
    record = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "reason": reason, "defects": defects}
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def hook_launch(raw: str) -> tuple[str, str] | None:
    """(prompt, model) of an Agent launch; None for any other tool or a fork."""
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not isinstance(tool := payload.get("tool_name"), str):
        raise ValueError("the payload is not an object with a string tool_name")
    if tool != "Agent":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        raise ValueError("Agent payload has no tool_input object")
    if tool_input.get("subagent_type") == "fork":
        return None
    prompt, model = tool_input.get("prompt"), tool_input.get("model")
    if not isinstance(prompt, str) or not isinstance(model, str):
        raise ValueError("Agent requires string tool_input.prompt and tool_input.model")
    return prompt, model


def refusal(defects: list[str], *, warn: bool) -> str:
    """The message naming every defect, as a refusal or as a warning."""
    lines = "\n".join(f"- {defect}" for defect in defects)
    head = "Agent brief lint WARNING (the launch goes on; `agent_rules.brief_lint_mode: refuse` would refuse it)"
    head = head if warn else "Agent launch refused by scripts/brief_lint.py"
    return f"{head}:\n{lines}\n{FIX} Or 'Brief lint override: <reason>' (logged)."


def hook_verdict(raw: str, mode: str, log: Path, root: Path | None = None) -> tuple[int, str]:
    """The hook's exit code and message for one payload under ``mode``; an error raises."""
    launch = None if mode == "off" else hook_launch(raw)
    defects, note = (lint(*launch, root), notes(launch[0], root, json.loads(raw)["tool_input"])) if launch else ([], "")
    if not defects:
        return 0, note
    override = honoured_override(launch[0]) if launch else None
    if mode == "warn":
        return 0, f"{refusal(defects, warn=True)}\n{note}".rstrip()
    if override is None:
        return 2, refusal(defects, warn=False)
    log_override(override, defects, log)
    return 0, note


def honoured_override(text: str) -> str | None:
    """The brief's ``Brief lint override:`` reason, None when absent or ambiguous (two lines authorise nothing)."""
    values, defects = parse(text)
    if any(defect.startswith("`Brief lint override:") for defect in defects):
        return None
    return values.get("Brief lint override")


def config_refusal(error: OSError | ValueError, root: Path) -> str:
    """The refusal of a launch whose rollout mode cannot be read, naming the cause."""
    unread = f"configuration {root / '.hstack.yaml'}: {type(error).__name__}: "
    return f"brief_lint hook: launch refused, {'' if isinstance(error, ValueError) else unread}{error}"


def run_hook(raw: str, root: Path, log: Path | None = None) -> tuple[int, str]:
    """``hook_verdict``. In ``refuse`` mode any error refuses (exit 2, named); in ``warn`` it only warns."""
    try:
        mode = configured_mode(root)
    except (OSError, ValueError) as error:
        return 2, config_refusal(error, root)
    try:
        return hook_verdict(raw, mode, audit_log() if log is None else log, root)
    except Exception as error:  # noqa: BLE001 - not swallowed: reported, and refused in refuse mode
        return (2 if mode == "refuse" else 0), f"brief_lint hook: {type(error).__name__}: {error}"


def repaired_hook(raw: str, root: Path, log: Path | None = None) -> tuple[int, str, dict[str, object] | None]:
    """``run_hook``; in ``refuse`` mode the boilerplate lines are repaired first (``brief_lint_repair.py``), and a
    launch that then passes returns its corrected tool input, to send back as ``updatedInput`` with an allow. A repair
    that fails is named, with its cause, before the verdict on the brief as it was given."""
    try:
        refusing = configured_mode(root) == "refuse"
    except (OSError, ValueError) as error:
        return 2, config_refusal(error, root), None
    try:
        fixed = load_sibling("brief_lint_repair").repair_payload(raw, lambda t: parse(t, root)) if refusing else None
    except Exception as error:  # noqa: BLE001 - not swallowed: named in the message, beside the unrepaired verdict
        code, message = run_hook(raw, root, log)
        failed = (f"brief_lint: the repair (brief_lint_repair.py) failed, {type(error).__name__}: {error}; "
                  "the brief was linted as given")
        if code == 0:  # a launch that goes on prints its warning as JSON only: say it on stderr too
            print(failed, file=sys.stderr)
        return code, f"{failed}\n{message}".rstrip(), None
    if fixed is None:
        return (*run_hook(raw, root, log), None)
    repaired_raw, tool_input, keys = fixed
    code, message = run_hook(repaired_raw, root, log)
    if code:
        return code, f"{message}\n{load_sibling('brief_lint_reclass').retry_hint(keys)}", None
    return 0, f"{load_sibling('brief_lint_repair').note(keys)} {message}".rstrip(), tool_input


def hook_output(message: str, updated: dict[str, object] | None) -> str:
    """The hook's stdout JSON: an allow with the corrected input, or a warning shown to the user and the model."""
    output: dict[str, object] = {"hookEventName": "PreToolUse", "additionalContext": message}
    if updated is None:
        return json.dumps({"systemMessage": message, "hookSpecificOutput": output})
    allowed = {"permissionDecision": "allow", "permissionDecisionReason": message, "updatedInput": updated}
    return json.dumps({"hookSpecificOutput": {**output, **allowed}})


def build_parser() -> argparse.ArgumentParser:
    """The CLI: a brief to lint, or --hook for the Agent PreToolUse payload on stdin."""
    parser = argparse.ArgumentParser(description="Lint a subagent brief (exact Key: value lines)")
    parser.add_argument("brief", nargs="?", help="the brief file, or - for stdin")
    parser.add_argument("--model", help="the model the launch sets (fable, opus, sonnet, haiku)")
    parser.add_argument("--effort", help="the effort the launch sets; read by the effort and estimate warnings")
    parser.add_argument("--hook", action="store_true", help="run as the Agent PreToolUse hook (payload on stdin)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.hook:
        code, message, updated = repaired_hook(sys.stdin.read(), Path(__file__).resolve().parents[1])
        if updated is not None:  # repaired: one stderr line, and the corrected brief as updatedInput
            print(message, file=sys.stderr)
        if message and code == 0:  # a warning or a repair: the launch goes on
            print(hook_output(message, updated))
        elif message:
            print(message, file=sys.stderr)
        return code
    if args.brief is None:
        parser.error("a brief file (or -) is required without --hook")
    path = Path(args.brief)
    if args.brief != "-" and not path.is_file():
        print(f"brief_lint: brief file {path} does not exist", file=sys.stderr)
        return 2
    text = sys.stdin.read() if args.brief == "-" else path.read_text(encoding="utf-8")
    defects = lint(text, args.model)
    for defect in defects:
        print(f"brief_lint: {args.brief}: {defect}", file=sys.stderr)
    if note := notes(text, None, {"model": args.model, "effort": args.effort}):
        print(note, file=sys.stderr)
    return 1 if defects else 0


if __name__ == "__main__":
    sys.exit(main())
