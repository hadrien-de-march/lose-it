#!/usr/bin/env python3
"""Refuse a Grok spawn whose prompt omits Task class, Model, or Effort.

``spawn_subagent`` has no model or effort argument (measured on grok 1.0.106,
2026-12-08: the tool schema is prompt, description, background, isolation,
resume_from, cwd). The parent states the choice on three lines in the prompt.
Those lines are the guard. They do not select the model the child runs. A
skill frontmatter ``model`` and ``effort`` is the setting the child can
actually run under. This adapter does not apply Claude or Codex family
ceilings: a Grok model id is not one of those families.
"""
import importlib.util
import json
import sys
from pathlib import Path


def shared_policy():
    # The hook is invoked with -I. Resolve only the trusted sibling in this installation.
    path = Path(__file__).resolve().with_name("agent_effort_gate.py")
    spec = importlib.util.spec_from_file_location("agent_effort_gate", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load shared launch policy at {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GATE = shared_policy()
LAUNCH_TOOLS = frozenset({"spawn_subagent", "Task"})
STATED = (("Model:", "model"), ("Effort:", "effort"))
POLICY = (
    "Put these lines in the prompt, each alone on its line: "
    "`Task class: mechanical`, `Task class: investigation` or `Task class: critical`, "
    "`Model: <id that `grok models` lists>`, and `Effort: low`, `Effort: medium` or `Effort: high`. "
    "spawn_subagent cannot set the child's model or effort. "
    "A skill frontmatter model and effort is what the child runs under."
)


def stated(fields):
    """The Model and Effort names that the child prompt does not declare."""
    missing = []
    for key, name in STATED:
        if not GATE.tagged_value(fields, key):
            missing.append(name)
    return missing


def decide(raw):
    """``(exit code, message)``. Other tools are ignored. A fork inherits and is exempt."""
    tool, data, _session, _transcript = GATE.parse_hook_input(raw)
    if tool not in LAUNCH_TOOLS:
        return 0, ""
    fields = GATE.launch_fields(data)
    if fields.get("subagent_type") == GATE.EXEMPT_SUBAGENT_TYPE:
        return 0, ""
    # The child sees ``prompt`` only. The shared parser's missing-class text names the description too,
    # which this gate does not read, so a missing class is reported here.
    fields = {"prompt": fields.get("prompt")}
    if GATE.tagged_value(fields, GATE.CLASS_KEY) is None:
        reason = f"no `{GATE.CLASS_KEY}` line in the child prompt"
        return 2, f"{GATE.PREFIX}: spawn_subagent launch refused, {reason}. {POLICY}"
    missing = stated(fields)
    try:
        klass = GATE.task_class(fields)
    except ValueError as error:
        return 2, f"{GATE.PREFIX}: spawn_subagent launch refused, {error}. {POLICY}"
    if missing:
        return 2, (
            f"{GATE.PREFIX}: spawn_subagent launch refused, missing prompt lines: "
            f"{', '.join(missing)} (class {klass}). {POLICY}"
        )
    # Presence is the guard. ceiling_breaches would refuse every Grok id as an unknown Claude family.
    return 0, ""


def emit_deny(message):
    """Stdout JSON is the decision Grok honors at any exit code; exit 2 keeps stderr as the reason."""
    print(json.dumps({"decision": "deny", "reason": message}))
    print(message, file=sys.stderr)


def main():
    try:
        code, message = decide(sys.stdin.read())
    except GATE.UnreadableHookInput as error:
        code, message = 2, f"{GATE.PREFIX}: malformed Grok launch: {error}"
    if message and code == 2:
        emit_deny(message)
    return code


if __name__ == "__main__":
    sys.exit(main())
