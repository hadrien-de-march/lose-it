#!/usr/bin/env python3
"""Return a persistent Codex child to its own unfinished shell commands on SubagentStop."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

# The isolated interpreter excludes the script directory. Load the shared audit and switch beside the adapter.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from subagent_stop_wait import OFF_ENV, STATE_DIR, audit_dir, log, save_reported  # noqa: E402

RUNNING = re.compile(r"Process running with session ID ([0-9]+)")
EXITED = re.compile(r"Process exited with code -?[0-9]+")
REMINDER = "hstack/codex-subagent-stop: poll your shell sessions "


@dataclass
class ShellTurn:
    calls: dict[str, tuple[str, int | None]] = field(default_factory=dict)
    pending: set[int] = field(default_factory=set)
    failed_polls: set[int] = field(default_factory=set)
    reminded: set[str] = field(default_factory=set)
    unreadable_exec: bool = False

    def reminder_key(self, handle: int) -> str:
        # A failed poll warrants a corrective turn once, even when the initial reminder was delivered.
        return f"{handle}:failed" if handle in self.failed_polls else str(handle)

    def tool_record(self, body: dict) -> None:
        kind, call_id = body.get("type"), body.get("call_id")
        if kind == "function_call" and body.get("name") in {"exec_command", "write_stdin"}:
            try:
                args = json.loads(body.get("arguments", ""))
            except (TypeError, ValueError):
                args = None
            if not isinstance(args, dict):
                if body["name"] == "exec_command":
                    self.unreadable_exec = True
                return
            self.calls[call_id] = body["name"], args.get("session_id")
        if kind != "function_call_output" or call_id not in self.calls:
            return
        tool, handle = self.calls.pop(call_id)
        self.shell_output(tool, handle, body.get("output"))

    def shell_output(self, tool: str, handle: int | None, output: object) -> None:
        # Only the native header can identify a process. The program controls the text below Output:.
        lines = output.split("\n", 3) if isinstance(output, str) else []
        header = len(lines) >= 3 and lines[0].startswith("Chunk ID: ") and lines[1].startswith("Wall time: ")
        if tool == "write_stdin":
            if type(handle) is not int or handle not in self.pending:
                return
            if header and EXITED.fullmatch(lines[2]):
                self.pending.remove(handle)
                self.failed_polls.discard(handle)
            elif not header or lines[2] != f"Process running with session ID {handle}":
                self.failed_polls.add(handle)
            return
        running = RUNNING.fullmatch(lines[2]) if header else None
        if running:
            self.pending.add(int(running[1]))

    def hook_prompt(self, item: dict) -> None:
        if item.get("type") != "HookPrompt":
            return
        for fragment in item.get("fragments", []):
            text = fragment.get("text", "")
            if fragment.get("hookRunId", "").startswith("subagent-stop:") and text.startswith(REMINDER):
                ids = text[len(REMINDER) :].partition(".")[0]
                self.reminded.update(self.reminder_key(int(number)) for number in ids.split(", ") if number.isdecimal())


def inspect_turn(path: Path, agent: str, turn: str, record: dict) -> ShellTurn:
    result = ShellTurn()
    seen_agent = seen_turn = in_turn = False
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            kind, body = row["type"], row["payload"]
            if kind == "session_meta":
                seen_agent = body.get("id") == agent
                in_turn = False
            elif kind == "event_msg" and body.get("type") == "task_started":
                in_turn = seen_agent and body.get("turn_id") == turn
                seen_turn |= in_turn
            elif in_turn and kind == "response_item":
                result.tool_record(body)
            elif in_turn and kind == "event_msg" and body.get("type") == "item_completed":
                result.hook_prompt(body.get("item", {}))
    if not seen_turn:
        raise ValueError("the child transcript has no matching session and turn")
    record["pending"] = sorted(result.pending)
    if result.unreadable_exec:
        message = "unreadable exec_command arguments; shell completion could not be verified"
        if not result.pending:
            raise ValueError(message)
        diagnostic(record, message)
    return result


def diagnostic(record: dict, message: str) -> None:
    record.setdefault("diagnostics", []).append(f"hstack/codex-subagent-stop: {message}")


def restore_reminders(state: ShellTurn, key: str, active: bool, record: dict) -> None:
    # Legacy rollouts omit HookPrompt. A stop continuation can be due to another hook,
    # so use only reminders this adapter issued for this exact child and turn.
    if state.pending and active:
        try:
            handles = json.loads((audit_dir() / STATE_DIR / f"{key}.json").read_bytes())
            if not isinstance(handles, list) or not all(
                isinstance(h, str) and re.fullmatch(r"[0-9]+(:failed)?", h) for h in handles
            ):
                raise ValueError("invalid shell handle in saved reminder receipt")
            state.reminded.update(handles)
        except FileNotFoundError:
            return  # The continuation can originate from a different hook.
        except (OSError, ValueError, TypeError) as exc:
            diagnostic(record, f"could not read reminder receipt: {exc}")


def decide(event: dict, record: dict) -> str:
    agent, turn = event.get("agent_id"), event.get("turn_id")
    record.update(agent_id=agent, turn_id=turn)
    if os.environ.get(OFF_ENV, "").lower() == "off":
        record["why"] = "disabled"
        return ""
    if not agent or not turn or not event.get("agent_transcript_path"):
        raise ValueError("no child transcript identity is available")
    state = inspect_turn(Path(event["agent_transcript_path"]), agent, turn, record)
    key = "codex-" + hashlib.sha256(json.dumps([agent, turn]).encode()).hexdigest()
    restore_reminders(state, key, event.get("stop_hook_active") is True, record)
    required = {state.reminder_key(handle) for handle in state.pending}
    if required - state.reminded:
        try:
            save_reported(key, required | state.reminded)
        except OSError as exc:
            diagnostic(record, f"could not save reminder receipt: {exc}")
        record.update(decision="block", why="child_has_pending_shell")
        ids = ", ".join(str(n) for n in sorted(state.pending))
        return (
            f"{REMINDER}{ids}. Use write_stdin with empty input and a bounded wait. "
            "Read each exit status and report any unfinished work to your parent."
        )
    record["why"] = "still_unresolved_after_reminder" if state.pending else "no_pending_shell"
    if state.pending:
        record["message"] = f"hstack/codex-subagent-stop: unresolved shell sessions {sorted(state.pending)}"
    return ""


def main(raw: str) -> int:
    record: dict[str, object] = {"runtime": "codex", "decision": "allow"}
    reason = ""
    try:
        event = json.loads(raw)
        if event.get("hook_event_name") != "SubagentStop":
            return 0
        reason = decide(event, record)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        record.update(why="unobservable", detail=str(exc))
        record["message"] = f"hstack/codex-subagent-stop: unable to verify child completion: {exc}"
    try:
        log(record)
    except OSError as exc:
        diagnostic(record, f"could not write the audit: {exc}")
    output = {"decision": "block", "reason": reason} if reason else {}
    messages = [*record.get("diagnostics", [])]
    if record.get("message"):
        messages.append(record["message"])
    if messages:
        output["systemMessage"] = "\n".join(messages)
        print(output["systemMessage"], file=sys.stderr)
    if output:
        print(json.dumps(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.stdin.read()))
