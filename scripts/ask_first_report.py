#!/usr/bin/env python3
"""Claude Code PostToolUse and PostToolUseFailure hook on Bash: a program stopped or restarted by hand on a production
server is told to the user after it ran, never asked before (founders' decision, 2026-12-23, hstack#7339).

One short message: the server, the program, why, and whether it is up again. It goes to the room that carries the
questions of this repository (``~/.hstack/agent-room/ask.json``), with ``hstack room post``. The state is read once more
over the command's own ssh connection, with a read-only command. Without a room, or when the post fails, the session
is told that no message was sent. It never blocks and always exits 0.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

FOLDER = Path(__file__).resolve().parent
sys.path.append(str(FOLDER))

from ask_first_checks import Call  # noqa: E402 -- the sibling directory is appended above
from ask_first_production import Stop, stops  # noqa: E402
from ask_first_secrets import hidden_text, set_in  # noqa: E402
from ask_first_shell import read_line  # noqa: E402
from ask_first_table import REPORTED, load_table  # noqa: E402

PREFIX = "hstack/ask-first"
ROOMS = ".hstack/agent-room/ask.json"
TIMEZONE = "Europe/Paris"
_UP = frozenset({"active", "running", "RUNNING"})
# The other states `systemctl is-active`, `docker inspect` (and podman) and `supervisorctl status` can give. A word
# that is none of them is no state: a login banner, an error printed as output.
_STATES = _UP | frozenset(
    "activating deactivating failed inactive maintenance refreshing reloading unknown "
    "configured created dead exited initialized paused removing restarting stopped stopping "
    "BACKOFF ERROR EXITED FATAL STARTING STOPPED STOPPING UNKNOWN".split())
_ANSWERED = frozenset({0, 3, 4})  # systemctl and supervisorctl end with 3 or 4 for a program that is down
_SSH_FAILED = 255
_MISSING = re.compile(r"no such (?:object|container)", re.IGNORECASE)
_SSH = ("ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8")
_READINGS, _BETWEEN_S, _SSH_S = 3, 4.0, 15.0
# All checks together, then the post: under the 180 s that `.claude/settings.json` gives this hook.
_CHECKS_S, _POST_S = 75.0, 60
_MOST_STOPS, _WHY, _SAID = 5, 200, 160


def state_of(stop: Stop, deadline: float, between_s: float = _BETWEEN_S) -> str:
    """The line of the message that says whether the program is up, by the ``time.monotonic()`` of ``deadline``."""
    if not stop.login or not stop.state:
        return "⏳ Up again: not checked"
    told = "⏳ Up again: not checked, the time for the checks was over"
    for reading in range(_READINGS if stop.restarted else 1):
        if reading:
            time.sleep(max(0.0, min(between_s, deadline - time.monotonic())))
        limit = min(_SSH_S, deadline - time.monotonic())
        if limit < 1:
            break
        try:
            done = subprocess.run([*_SSH, *stop.login, stop.state], capture_output=True, text=True, errors="replace",
                                  timeout=limit, check=False)
        except subprocess.TimeoutExpired:
            return f"⏳ Up again: not known (no answer in {limit:.0f} s)"
        except (OSError, subprocess.SubprocessError) as exc:
            return f"⏳ Up again: not known ({type(exc).__name__})"
        told = _told(stop.state, done.returncode, done.stdout, done.stderr)
        if told.startswith("✅"):
            break
    return told


def _told(command: str, code: int, output: str, errors: str) -> str:
    """What one reading says. It is up only when the command ended well and each state it gave is an up one."""
    rows = [row.split() for row in output.splitlines() if row.strip()]
    if command.startswith("supervisorctl"):  # `app  RUNNING  pid 7, uptime 0:01:00`
        states = ["".join(row[1:2]) for row in rows]
        said = ", ".join(" ".join(row[:2]) for row in rows) if len(rows) > 1 else "".join(states)
    else:
        states = [" ".join(row) for row in rows]
        said = " ".join(states)
    missing = [row.strip() for row in errors.splitlines() if _MISSING.search(row)]
    if missing and set(states) <= _STATES:
        return f"🔴 Not up: {_short('; '.join([*states, *missing]))}"
    if states and set(states) <= _STATES and code in _ANSWERED:
        if not set(states) <= _UP:
            return f"🔴 Not up: {_short(said)}"
        if code == 0:
            return f"✅ Up: {_short(said)}"
    reason = " ".join([row for row in errors.splitlines() if row.strip()][-1:]) or " ".join(output.split())
    asked = "the connection failed" if code == _SSH_FAILED else f"the check ended with {code}"
    return f"⏳ Up again: not known ({asked}: {_short(reason) or 'it said nothing'})"


def _short(text: str) -> str:
    """What a server said, on one line, its secrets hidden."""
    line = hidden_text(" ".join("".join(char if char.isprintable() else " " for char in text).split()))
    return line if len(line) <= _SAID else f"{line[:_SAID]}…"


def states_of(found: list[Stop], checks_s: float = _CHECKS_S, between_s: float = _BETWEEN_S) -> list[str]:
    """``state_of`` for each stop, side by side, all of them under one deadline: the message must leave in time."""
    deadline = time.monotonic() + checks_s
    with ThreadPoolExecutor(max_workers=_MOST_STOPS) as pool:
        return list(pool.map(lambda stop: state_of(stop, deadline, between_s), found))


def message(found: list[tuple[Stop, str]], why: str, failed: bool) -> str:
    """A headline, then one short paragraph per program."""
    now = datetime.now(ZoneInfo(TIMEZONE)).strftime("%H:%M")
    parts = [f"🟠 Production, by hand · {now} {TIMEZONE.rpartition('/')[2]}"]
    for stop, state in found[:_MOST_STOPS]:
        parts.append(f"🟠 {stop.program} · {'RESTARTED' if stop.restarted else 'STOPPED'}\n"
                     f"Server: {stop.server}\nWhy: {why}\n{state}")
    if len(found) > _MOST_STOPS:
        rest = "; ".join(f"{stop.program} on {stop.server}" for stop, _state in found[_MOST_STOPS:])
        parts.append(f"And {len(found) - _MOST_STOPS} more in the same command, not checked: {rest}")
    if failed:
        parts.append("🔴 The command ended with an error, so it may have done only a part.")
    return "\n\n".join(parts)


def _checkouts(cwd: str) -> list[Path]:
    """``cwd`` and, in a linked worktree, the main checkout it belongs to."""
    here = Path(cwd).resolve()
    for folder in (here, *here.parents):
        mark = folder / ".git"
        if mark.is_file():
            main = re.match(r"gitdir:\s*(.+?)/\.git/worktrees/", mark.read_text(encoding="utf-8"))
            return [here, *([Path(main[1]).resolve()] if main else [])]
        if mark.is_dir():
            break
    return [here]


def room_of(cwd: str, home: Path) -> tuple[str, str]:
    """``(room, member)`` of the repository at ``cwd``; raises ``LookupError`` that says why there is none."""
    path = home / ROOMS
    try:
        known = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LookupError(f"{path} cannot be read ({type(exc).__name__})") from exc
    best, target = "", ("", "")
    for start in _checkouts(cwd):
        for key, entry in known.items() if isinstance(known, dict) else ():
            if key[:1] != "/" or not isinstance(entry, dict) or len(key) <= len(best):
                continue
            if Path(key) == start or Path(key) in start.parents:
                best, target = key, (str(entry.get("room") or ""), str(entry.get("member") or ""))
    if not all(target) or any(part[:1] == "-" for part in target):
        raise LookupError(f"{path} names no room for this repository")
    return target


def send(text: str, cwd: str, home: Path, about: str = "this stop") -> str:
    """Post the message; the note for the session says where it went, or that none was sent and why."""
    try:
        room, member = room_of(cwd, home)
        program = shutil.which("hstack")
        if program is None:
            raise LookupError("the `hstack` command is not on the PATH")
        done = subprocess.run([program, "room", "post", room, "--as", member, text], capture_output=True, text=True,
                              timeout=_POST_S, check=False)
        if done.returncode:
            raise LookupError(f"`hstack room post` ended with {done.returncode}: {done.stderr.strip()[-200:]}")
    except (LookupError, OSError, subprocess.SubprocessError) as exc:
        return f"NO message about {about} was sent to the user: {hidden_text(str(exc))}. Tell them in your reply."
    return f"the user was told in the room `{room}` about {about}"


def report(payload: dict[str, object], folder: Path = FOLDER, *, checks_s: float = _CHECKS_S,
           between_s: float = _BETWEEN_S) -> str:
    """The note for the session, ``""`` when the call stopped nothing in production. ``checks_s``: the time all checks
    have together; ``between_s``: the pause between two readings of one program."""
    data = payload.get("tool_input")
    command = data.get("command") if isinstance(data, dict) else None
    if not isinstance(command, str) or not isinstance(data, dict) or "ssh" not in command:
        return ""
    table = load_table(folder)
    if not table.production.servers or not any(rule.kind == REPORTED for rule in table.rules):
        return ""
    home, cwd = Path(os.environ.get("HOME") or Path.home()), str(payload.get("cwd") or os.getcwd())
    call = Call("Bash", data, cwd, str(home), read_line(command, cwd, str(home)), production=table.production)
    line = call.line
    found = stops(line, table.production) if line else []
    if not line or not found:
        return ""
    secrets = set_in(line.command)
    why = " ".join(hidden_text(str(data.get("description") or "the session gave no reason"), secrets).split())[:_WHY]
    shown = [replace(stop, program=hidden_text(stop.program, secrets)) for stop in found]
    states = states_of(found[:_MOST_STOPS], checks_s, between_s) + [""] * len(found[_MOST_STOPS:])
    failed = payload.get("hook_event_name") == "PostToolUseFailure"
    return send(message(list(zip(shown, states)), why, failed), cwd, home)


def main() -> int:
    """Read one hook input; a fault is said to the session and stops nothing."""
    try:
        payload = json.loads(sys.stdin.read())
        note = report(payload) if isinstance(payload, dict) else ""
    except Exception as exc:  # the command has run: a fault here is told, never raised
        note = f"a stop in production could not be looked for ({type(exc).__name__}: {hidden_text(str(exc))[:200]})"
    if note:
        print(json.dumps({"systemMessage": f"{PREFIX}: {note}"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
