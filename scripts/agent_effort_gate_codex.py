#!/usr/bin/env python3
"""Apply the shared task-class gate to the native Codex PreToolUse launch event."""
import importlib.util
import json
import math
import os
import signal
import subprocess
import sys
import time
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
LAUNCH_TOOLS = {"collaborationspawn_agent", "spawn_agent"}
CODEX_CLASSES = ("mechanical", "investigation", "critical")
CODEX_MODELS = {
    "gpt-5.6-luna": "mechanical", "gpt-6-luna": "mechanical", "gpt-6.1-terra": "mechanical",
    "gpt-5.6-terra": "investigation", "gpt-6-sol": "investigation",
    "gpt-6.1-sol": "investigation", "gpt-6.2-sol": "investigation",
    "gpt-5.6-sol": "critical", "gpt-6-astra": "critical", "gpt-6.2-astra": "critical", "gpt-6.3-astra": "critical",
}
CODEX_POLICY = ("Set model and reasoning_effort, and put a Task class: line in message. "
                "Full-history forks inherit their settings; use fork_turns: none for a newly selected model. "
                "Mechanical work has a mechanical model and low ceiling, investigation has a mid model "
                "and medium ceiling. A higher tier needs a logged Tier override: reason.")
CODEX_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def ceiling_text(klass):
    ceiling = GATE.CEILINGS[klass]
    return "none" if ceiling is None else f"{klass} and {ceiling[1]} effort"


def breaches(klass, model, effort):
    ceiling = GATE.CEILINGS[klass]
    if ceiling is None:
        return []
    tier = CODEX_MODELS.get(model)
    asked = effort if effort in CODEX_EFFORTS else None
    problems = [GATE._above(CODEX_CLASSES, tier, klass, "model", model),
                GATE._above(CODEX_EFFORTS, asked, ceiling[1], "effort", effort)]
    return [problem for problem in problems if problem]


def meter(session, args, timeout):
    script = Path(__file__).resolve().with_name("codex_usage_burn.py")
    command = [sys.executable, "-E", "-s", str(script), args[0], "--session", session, *args[1:]]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          start_new_session=True) as proc:
        try:
            output, errors = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise ValueError(f"{args[0]} observation timed out")
    if not output.strip():
        # Every line: an app-server refusal is followed by that server's own stderr, so the last line is not the reason.
        raise ValueError(f"{args[0]} observation failed: {' '.join(errors.split()) or 'no output'}")
    result = json.loads(output)
    if not isinstance(result, dict) or result.get("session") != session:
        raise ValueError(f"{args[0]} returned no observation for the requesting session")
    if proc.returncode != 0 and result.get("verdict") not in {"UNKNOWN", "OVER"}:
        raise ValueError(f"{args[0]} exited {proc.returncode} without a valid refusal")
    if errors.strip():
        if args[0] == "goal-cap":
            print(f"{GATE.PREFIX}: session {session}: {errors.rstrip()}", file=sys.stderr)
        result["diagnostic"] = " ".join(dict.fromkeys(errors.strip().splitlines()))
    return result


def operator_text(kind, body, session):
    if kind != "event_msg":
        return ""
    if body.get("type") == "user_message":
        return body.get("message", "")
    item = body.get("item", {})
    if body.get("type") == "item_completed" and body.get("thread_id") == session and item.get("type") == "UserMessage":
        content = item.get("content", [])
        if len(content) == 1 and content[0].get("type") == "text":
            return content[0].get("text", "")
    return ""


def operator_reason(transcript, session, reason):
    """Require the same standalone override in a user message of this native session."""
    if not reason or not isinstance(transcript, str):
        return False
    identity, latest = None, None
    with open(transcript, encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            body = row.get("payload", {})
            if row.get("type") == "session_meta":
                identity = body.get("id")
            elif identity == session:
                message = operator_text(row.get("type"), body, session)
                lines = message.splitlines() if isinstance(message, str) else []
                if len(lines) == 1 and lines[0].startswith(GATE.BUDGET_KEY):
                    latest = lines[0][len(GATE.BUDGET_KEY):].strip()
    return identity == session and latest == reason


def launch_measurement(session):
    cap = meter(session, ["goal-cap"], 18)["cap_pct_per_hour"]
    if cap is None:
        return "", {}
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not math.isfinite(cap) or cap < 0:
        raise ValueError("the session goal returned an invalid hourly cap")
    if cap == 0:
        return "the active goal caps overall burn at 0%/h", {"cap_pct_per_hour": cap}
    args = ["budget", "--budget", str(cap), "--launch-admission", "--lookback-hours", "168", "--timeout", "20"]
    reading = meter(session, args, 120)
    if reading.get("cap_pct_per_hour") != cap:
        raise ValueError("meter and goal disagree on the hourly cap")
    if reading["verdict"] == "UNDER":
        return "", reading
    if reading["verdict"] == "OVER":
        rate, hours = reading["pct_per_hour"], reading["hours"]
        summary = f"{rate:g}%/h across {hours:g}h is at or above the {cap:g}%/h cap"
        diagnostic = reading.get("diagnostic", "")
        if summary in diagnostic:
            return diagnostic, reading
        return f"session burn {rate:g}%/h over {hours:g}h is at or above {cap:g}%/h", reading
    reason = reading.get("reason") or "no observation"
    diagnostic = reading.get("diagnostic", "")
    details = diagnostic if reason in diagnostic else " ".join(filter(None, (reason, diagnostic)))
    return f"session burn UNKNOWN under the {cap:g}%/h goal: {details}", reading


def overall_gate(fields, session, transcript):
    if fields["effort"] in CODEX_EFFORTS[:CODEX_EFFORTS.index("medium") + 1]:
        return 0, ""
    try:
        why, evidence = launch_measurement(session)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        why, evidence = f"the active goal or its measured burn could not be established: {exc}", {}
    context = f"{GATE.PREFIX}: session {session}"
    diagnostic = evidence.get("diagnostic", "")
    if not why:
        return 0, f"{context}: {diagnostic}" if diagnostic else ""
    if diagnostic and diagnostic not in why:
        why += " " + diagnostic
    reason = GATE.tagged_value(fields, GATE.BUDGET_KEY)
    if reason:
        try:
            if operator_reason(transcript, session, reason):
                entry = dict(time=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), runtime="codex", session=session,
                             gate="overall", model=fields["model"], effort=fields["effort"], reason=reason,
                             refusal=why, measurement=evidence)
                GATE.append_override(GATE.audit_dir() / GATE.BUDGET_LOG_NAME, entry)
                return 0, f"{GATE.PREFIX}: operator budget override logged for this session: {reason}. {why}"
        except (OSError, TypeError, ValueError) as exc:
            return 2, f"{context}: budget override could not be verified and logged: {exc}. {why}"
    return 2, (f"{context}: high-effort Codex launch refused: {why}. Use medium or lower effort, "
               "or record an operator Budget override: reason in this session and its launch brief.")


def decide(raw, *, goal_budget=False):
    tool, data, session, transcript = GATE.parse_hook_input(raw)
    if tool not in LAUNCH_TOOLS:
        return 0, ""
    native = GATE.launch_fields(data)
    fields = {"model": native.get("model"), "effort": native.get("reasoning_effort"), "prompt": native.get("message")}
    missing = ["reasoning_effort" if key == "effort" else key for key in GATE.missing_fields(fields)]
    if missing:
        return 2, f"{GATE.PREFIX}: spawn_agent launch refused, missing: {', '.join(missing)}. {CODEX_POLICY}"
    if goal_budget:
        return overall_gate(fields, session, transcript)
    code, tier_note = GATE.tier_decision(fields, session, None, tool="spawn_agent", policy=CODEX_POLICY,
                                          breaches_for=breaches, ceiling_for=ceiling_text)
    if code != 0:
        return code, tier_note
    refusal, actor_note = GATE.actor_verdict(raw, fields, session, GATE.audit_dir(),
                                             runtime="codex", breaches_for=breaches)
    return (2 if refusal else 0), " ".join(part for part in (tier_note, refusal, actor_note) if part)


def main():
    try:
        if sys.argv[1:] not in ([], ["--goal-budget"]):
            raise GATE.UnreadableHookInput("invalid launch hook mode")
        code, message = decide(sys.stdin.read(), goal_budget=bool(sys.argv[1:]))
    except GATE.UnreadableHookInput as error:
        code, message = 2, f"{GATE.PREFIX}: malformed Codex launch: {error}"
    # Codex reads a hook's stderr only on exit 2 (hstack#4625). On exit 0 a stdout ``systemMessage`` is the UI's
    # warning and ``hookSpecificOutput.additionalContext`` is what the model sees, so an allowed override's note goes
    # to both; it would otherwise reach no one but the audit file.
    if message and code == 2:
        print(message, file=sys.stderr)
    elif message:
        if sys.argv[1:]:
            print(message, file=sys.stderr)
        context = {"hookEventName": "PreToolUse", "additionalContext": message}
        print(json.dumps({"systemMessage": message, "hookSpecificOutput": context}))
    return code


if __name__ == "__main__":
    sys.exit(main())
