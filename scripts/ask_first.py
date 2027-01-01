#!/usr/bin/env python3
"""Claude Code PreToolUse hook: four kinds of costly action wait for the user's approval (founders' decision,
2026-12-23, hstack#7339): a session changing its own live guards, deleting for good, paying or signing, and sending in
the user's name. Two commands are refused with the way to do it instead, and a stop or a restart on a production server
runs and is told after it (``ask_first_report.py``). Everything else goes on without a question.

The rules are one table (``ask_first_table``). A match answers ``permissionDecision: ask`` with what changes, the worst
case and whether it can be undone. Claude Code then asks in every permission mode, ``bypassPermissions`` included, and
denies the call in a ``claude -p`` run, where nobody can answer (measured on 2.1.357). Codex has no such answer: there
the call is refused with how to get the approval.

``Write``, ``Edit`` and the connector and browser tools reach this file through their own registration; a Bash call
reaches it through ``agent_bash_guards.py``, so it costs no process of its own.

It guards against a mistake and haste, not against a program that hides what it does: ``docs/ask-first.md`` says what
it does not see. A fault in it asks when the text of the call looks like the first two kinds (``_LOOKS_COSTLY``), and
lets every other call go on, with a note.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ask_first_checks import Call
    from ask_first_table import Rule

FOLDER = Path(__file__).resolve().parent
sys.path.append(str(FOLDER))

PREFIX = "hstack/ask-first"
LOG_NAME = "ask-first.jsonl"
_SHELL_TOOLS = ("Bash", "Monitor")
_TARGET, _NOTE = 160, 300
_LOOKS_COSTLY = re.compile(
    r"\.claude/settings|\.safety-hooks|/hooks/|claude-block-dangerous|agent_bash_guards|ask_first|"
    r"\b(?:hcloud|ovhcloud|nebius)\b.*\b(?:delete|rebuild)\b|\bdropdb\b|\bdrop\s+(?:database|schema|table)\b|"
    r"\bvolume\s+(?:rm|prune)\b|\bdown\b.*\s(?:-v|--volumes)\b|\brm\s+-\w*[rR]|\s-delete\b|\brmtree\(|"
    r"\bgh\s+(?:repo|release|secret)\s+delete\b|\b(?:pkill|killall)\b.*\bpython", re.IGNORECASE)
_NOBODY_TO_ASK = (" This run cannot ask, so the call does not run: leave it, and say in your report that it waits for "
                  "the user's approval in an interactive session.")
_CODEX = (" Codex cannot raise this question. Do not look for another way: ask the user in your reply, and let them "
          "run it or give it to an interactive Claude Code session, whose call asks them.")
Json = dict[str, object]


def question(payload: Json, folder: Path = FOLDER) -> tuple[Json | None, str]:
    """``(the rule that asks and its three lines, a note for the session)``; no rule: ``None``. May raise."""
    from ask_first_table import REPORTED, load_table

    tool, data = str(payload.get("tool_name") or ""), payload.get("tool_input")
    if not isinstance(data, dict):
        return None, ""
    command = data.get("command") if tool in _SHELL_TOOLS else None
    seen_as = "Bash" if isinstance(command, str) else tool
    table = load_table(folder)
    rules = [rule for rule in table.rules if rule.kind != REPORTED
             and any(tool.fullmatch(seen_as) for tool in rule.tools)
             and (not isinstance(command, str) or any(word in command.lower() for word in rule.words))]
    if not rules:
        return None, table.note
    from ask_first_checks import Call
    from ask_first_shell import read_line

    cwd, home = _places(payload)
    line = read_line(command, cwd, home) if isinstance(command, str) else None
    call = Call(tool, data, cwd, home, line, _transcript(payload), table.folders, table.production)
    for rule in rules:
        if target := _touched(rule, call):
            changes = " ".join((rule.changes.replace("{target}", _shown(target)), *_unread(call)))
            return {"rule": rule.id, "kind": rule.kind, "changes": changes, "worst": rule.worst,
                    "undo": rule.undo, **({"instead": rule.instead} if rule.instead else {}),
                    **({"guards": call.guards} if call.guards else {})}, table.note
    return None, " ".join(filter(None, (table.note, *_unread(call))))


def _places(payload: Json) -> tuple[str, str]:
    """The folder the call runs in, and the home folder."""
    return str(payload.get("cwd") or os.getcwd()), os.path.normpath(os.environ.get("HOME") or str(Path.home()))


def _unread(call: Call) -> list[str]:
    """What the checks could not read, once each, secrets hidden."""
    from ask_first_secrets import hidden_text

    return [hidden_text(note)[:_NOTE] for note in dict.fromkeys(call.notes)]


def _touched(rule: Rule, call: Call) -> str:
    """What the call touches under this rule, its secrets hidden, or ``""``: the rule does not ask."""
    from ask_first_checks import CHECKS
    from ask_first_secrets import hidden_text, hidden_words, set_in

    secrets = set_in(call.line.command) if call.line else ()
    if rule.check:
        return hidden_text(CHECKS[rule.check](call), secrets)
    if rule.command is None:
        return call.tool
    for run in call.line.runs if call.line else ():
        if rule.command.match(run.text) and not (rule.unless and rule.unless.search(run.text)):
            return hidden_words(run.words, secrets)
    return ""


def _transcript(payload: Json) -> str:
    """The transcript that holds this caller's earlier calls: a subagent has its own beside its session's."""
    path, agent = str(payload.get("transcript_path") or ""), str(payload.get("agent_id") or "")
    own = f"{path.removesuffix('.jsonl')}/subagents/agent-{agent}.jsonl"
    return own if agent and os.path.isfile(own) else path


def _shown(target: str) -> str:
    text = " ".join(target.split()).replace(str(Path.home()) + "/", "~/")
    return text if len(text) <= _TARGET else text[:_TARGET].rstrip() + "…"


def _reason(found: Json, payload: Json) -> str:
    if "instead" in found:
        return (f"Refused: {found['changes']} Worst case: {found['worst']} Do this instead: {found['instead']} "
                f"(rule {found['rule']})")
    text = (f"Your approval is needed. {found['changes']} Worst case: {found['worst']} "
            f"Can it be undone: {found['undo']} (rule {found['rule']})")
    if "turn_id" in payload:  # the field only Codex sends
        return text + _CODEX
    return text + (_NOBODY_TO_ASK if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk") else "")


def answer(payload: Json, folder: Path = FOLDER) -> Json | None:
    """The hook's output for one call, or ``None``: the call goes on. Never raises."""
    if not isinstance(payload, dict):
        return None
    try:
        found, note = question(payload, folder)
    except Exception as exc:  # a fault asks about the first two kinds and never blocks another call
        found, note = _on_fault(payload, exc)
    guards = found.pop("guards", None) if found else None
    if payload.get("tool_name") == "Bash" and (said := _keep(payload, guards, folder)) not in note:
        note = " ".join(filter(None, (note, said)))
    if found is None:
        return {"systemMessage": f"{PREFIX}: {note}"} if note else None
    decision = "deny" if "turn_id" in payload or "instead" in found else "ask"
    note = " ".join(filter(None, (note, _log(found, payload, decision))))
    output: Json = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                           "permissionDecisionReason": _reason(found, payload)}}
    return {**output, "systemMessage": f"{PREFIX}: {note}"} if note else output


def _keep(payload: Json, guards: object, folder: Path) -> str:
    """Hold a copy of each live guard before the command runs, and write down the ones the user is asked about, so that
    one it deletes comes back (``ask_first_kept.py``). A repository that turned the kind off gets no copies. A fault is
    said and stops nothing."""
    try:
        from ask_first_kept import keep, note_question
        from ask_first_table import load_table
        if not any(rule.check == "guard_files" for rule in load_table(folder).rules):
            return ""
        cwd, home = _places(payload)
        said = keep(cwd, home)
        if isinstance(guards, list):
            note_question(guards, payload, home)
    except Exception as exc:
        return f"no copy of the live guards was made ({type(exc).__name__}{_fault_text(exc)})"
    return said


def _on_fault(payload: Json, exc: Exception) -> tuple[Json | None, str]:
    """A call this hook could not read: asked when its text looks like the first two kinds, else let go on."""
    said = f"this call could not be checked ({type(exc).__name__}{_fault_text(exc)})"
    data = payload.get("tool_input")
    fields = data if isinstance(data, dict) else {}
    text = " ".join(str(fields.get(key) or "") for key in ("command", "file_path", "notebook_path"))
    if not _LOOKS_COSTLY.search(text):
        return None, f"{said}; it goes on"
    return {"rule": "unchecked", "kind": "unchecked", "changes": f"{said[0].upper()}{said[1:]}, and its text looks "
            "like a change of a live guard or a delete.",
            "worst": "a guard is switched off, or data is deleted for good.",
            "undo": "I cannot tell: read the call itself."}, ""


def _fault_text(exc: Exception) -> str:
    """What the fault says, its secrets hidden; nothing when the module that hides them is the one missing."""
    try:
        from ask_first_secrets import hidden_text
    except (ImportError, SyntaxError):
        return ""
    return ": " + hidden_text(str(exc))[:200]


def call_digest(payload: Json) -> str:
    """The digest the room's permission hook binds an answer to (``permission_grants.call_digest``), so a question in
    this log and an answer there can be matched."""
    tool, data = str(payload.get("tool_name") or ""), payload.get("tool_input")
    if tool == "Bash" and isinstance(data, dict):
        data = {key: value for key, value in data.items() if key != "description"}
    text = json.dumps({"tool": tool, "input": data, "cwd": str(payload.get("cwd") or os.getcwd())}, ensure_ascii=False,
                      sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _log(found: Json, payload: Json, decision: str) -> str:
    """Add the question to the audit log; a log that cannot be written is said, and the question stands."""
    folder = Path(os.environ.get("HSTACK_AGENT_AUDIT_DIR") or Path.home() / ".hstack" / "agent-audit")
    entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "decision": decision, **found,
             "tool": payload.get("tool_name"), "session": payload.get("session_id"), "cwd": payload.get("cwd"),
             "call": call_digest(payload)}
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / LOG_NAME).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError as exc:
        return f"the question could not be written to {folder / LOG_NAME}: {exc}"
    return ""


def main() -> int:
    """Read one hook input, print the answer if there is one. Always exit 0: a refusal is in the answer."""
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError as exc:
        print(json.dumps({"systemMessage": f"{PREFIX}: the hook input is not JSON ({exc}); the call goes on"}))
        return 0
    output = answer(payload)
    if output is not None:
        print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
