#!/usr/bin/env python3
"""PostToolUse hook: a subagent is told to checkpoint (local commit + PROGRESS.md) before its tool-call handoff.

loseit-reference-2026-12 row a7 (a reference consumer's ``agent_checkpoint_nudge.py``, operator 2026-12-05: "how can we
not loose work?"). A subagent stops at its brief's ``Handoff: <N> tool calls, PROGRESS.md`` line (N at most 150), and
the next agent only sees what was committed and written to PROGRESS.md. This hook counts each subagent's tool
calls and, ten calls before each handoff bound (50, 90, 140) and then every 50 calls, adds one instruction to its
context: commit locally and bring PROGRESS.md up to date.

A main session (no ``agent_id`` in the payload) is never touched. Stdlib only; any error exits 0 with one line in
``checkpoint-nudge-errors.log``, so a defect here never blocks a tool call. Counts live per subagent in
``$HSTACK_AGENT_AUDIT_DIR/checkpoint-nudge/<agent_id>.json`` (default ``~/.hstack/agent-audit``); every nudge is
appended to ``checkpoint-nudge.jsonl`` beside it.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

AUDIT_DIR_ENV = "HSTACK_AGENT_AUDIT_DIR"
NUDGE_AT = (50, 90, 140)
EVERY_AFTER = 50

TEXT = ("CHECKPOINT ({n} tool calls; handoff bounds are 60 / 100 / 150 by task class, line `Handoff: <N> tool "
        "calls, PROGRESS.md in <folder>`). Before going on: (1) commit your work so far LOCALLY in your worktree "
        "(no push unless your brief says so; never git stash); (2) update PROGRESS.md in your scratch folder with: "
        "worktree path, branch, head sha, PR number if any, what is done, what is next, and any wait in flight. A "
        "new agent takes over from exactly that, in the SAME worktree and branch, so nothing unrecorded survives a "
        "handoff. Then continue.")


def audit_dir() -> Path:
    override = os.environ.get(AUDIT_DIR_ENV)
    return Path(override) if override else Path.home() / ".hstack" / "agent-audit"


def stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def due(count: int) -> bool:
    return count in NUDGE_AT or (count > NUDGE_AT[-1] and (count - NUDGE_AT[-1]) % EVERY_AFTER == 0)


def bump(agent_id: str, state_dir: Path) -> int:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', agent_id)}.json"
    # One advisory lock on the subagent's own file covers the whole read-modify-write, so parallel hooks of the same
    # subagent count once each; other subagents' files are never contended.
    with path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        raw = fh.read()
        count = (json.loads(raw).get("count", 0) if raw.strip() else 0) + 1
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"count": count, "utc": stamp()}))
    return int(count)


def main() -> int:
    payload = json.load(sys.stdin)
    agent_id = str(payload.get("agent_id") or "")
    if not agent_id:
        return 0
    audit = audit_dir()
    count = bump(agent_id, audit / "checkpoint-nudge")
    if not due(count):
        return 0
    with (audit / "checkpoint-nudge.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"utc": stamp(), "agent_id": agent_id, "session_id": payload.get("session_id"),
                             "count": count}) + "\n")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                             "additionalContext": TEXT.format(n=count)}}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # a defect here must never block a tool call; it is logged, not hidden
        try:
            audit_dir().mkdir(parents=True, exist_ok=True)
            with (audit_dir() / "checkpoint-nudge-errors.log").open("a", encoding="utf-8") as fh:
                fh.write(f"{stamp()} {type(exc).__name__}: {exc}\n")
        except OSError as log_exc:
            print(f"hstack/checkpoint-nudge: {type(exc).__name__}: {exc} (log failed: {log_exc})", file=sys.stderr)
        sys.exit(0)
