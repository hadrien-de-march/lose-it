#!/usr/bin/env python3
"""Claude Code ``Stop`` hook: a room member whose room reader is dead is made to restart it (hstack#6809).

Room loseit, 2026-12-21: a member that is a Claude Code session had no ``room inbox`` reader. The hub posted its one
stale-reader notice at about 03:14 Paris and nothing restarted the reader for hours: no hub code may type into a
terminal or message a Claude session. This hook runs INSIDE the session, at every end of its turn, cheapest first:

1. ``stop_hook_active`` (this stop already follows a block), or no ``session_id``: allowed.
2. ``HSTACK_ROOM_READER_STOP_HOOK=off``: allowed.
3. The session's room members: every member of a ``<rooms root>/<room>/members.json`` whose ``config.session_id`` is
   this session's. None: allowed, with no hub call and no hstack import. The rooms root is ``$HSTACK_ROOM_ROOT``,
   else the hub's default ``~/.hstack/agent-room``.
4. A member this hook blocked for within the last :data:`REBLOCK_AFTER_S` (``<room>/reader-stop-hook.json``): skipped.
5. The judge, ``hstack.agent_room.reader_stop``, run by the interpreter of the hstack shim (``$HSTACK_ROOM_PYTHON``
   overrides it; ``$HSTACK_ROOM_SHIM`` overrides the shim, default ``~/.local/bin/hstack``) within
   :data:`JUDGE_TIMEOUT_S` (``$HSTACK_ROOM_READER_JUDGE_TIMEOUT_S`` overrides it). It applies the hub's own
   dead-member rule; a dead member blocks the stop ONCE with the exact command that restarts its reader. The judge
   also reads the repository's opt-out, ``agent_rules.room_reader_stop_hook: off`` in its ``.hstack.yaml`` (default
   ``on``), as YAML and by the config validator's own rule: this script never parses YAML by hand (hstack#6811).
   Every dead member of the session is named in that one block (the stop after it is ``stop_hook_active``).

Any error (an unreadable file, a judge that fails or times out, a bad payload) lets the stop through and appends one
line naming it to ``<rooms root>/reader-stop-hook.log``. Exit 0 always: Claude Code reads exit 2 as "keep going".
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

MODE_ENV, ROOT_ENV = "HSTACK_ROOM_READER_STOP_HOOK", "HSTACK_ROOM_ROOT"
PYTHON_ENV, SHIM_ENV = "HSTACK_ROOM_PYTHON", "HSTACK_ROOM_SHIM"
TIMEOUT_ENV = "HSTACK_ROOM_READER_JUDGE_TIMEOUT_S"
MODES = ("on", "off")
STATE_FILE, LOG_FILE = "reader-stop-hook.json", "reader-stop-hook.log"
#: One block per member per this many seconds: a session that cannot restart its reader is never trapped.
REBLOCK_AFTER_S = 600.0
#: The judge's bound: the hook's whole run stays under 3 s on a member, and the stop goes on when it is slow.
JUDGE_TIMEOUT_S = 2.5
JUDGE_MODULE = "hstack.agent_room.reader_stop"
LOG_MAX_BYTES = 1 << 20

def rooms_root() -> Path:
    return Path(os.environ.get(ROOT_ENV) or Path.home() / ".hstack" / "agent-room")


def shim() -> Path:
    return Path(os.environ.get(SHIM_ENV) or Path.home() / ".local" / "bin" / "hstack")


def repo_root() -> Path:
    """The repository the managed copy sits in (``<repo>/scripts/room_reader_stop_hook.py``)."""
    return Path(__file__).resolve().parents[1]


def env_mode() -> str:
    """``$HSTACK_ROOM_READER_STOP_HOOK`` (``on`` when unset); the repository's own opt-out is read by the judge."""
    mode = os.environ.get(MODE_ENV) or "on"
    if mode not in MODES:
        raise ValueError(f"${MODE_ENV} must be one of {MODES}, got {mode!r}")
    return mode


def session_members(root: Path, session: str) -> list[tuple[str, str]]:
    """``(room, member)`` for every member of a local room registered with ``session``; read from the hub's files."""
    found: list[tuple[str, str]] = []
    try:
        rooms = sorted(entry for entry in root.iterdir() if entry.is_dir())
    except FileNotFoundError:
        return []  # no rooms root: this host keeps no room
    except OSError as exc:  # a root it cannot list is not an empty one (hstack#6811)
        raise ValueError(f"{root}: cannot list the rooms ({type(exc).__name__}: {exc})") from exc
    for path in (room / "members.json" for room in rooms):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue  # a folder that is no room (files, a room never registered in)
        except (OSError, ValueError) as exc:
            raise ValueError(f"{path}: unreadable members file ({type(exc).__name__}: {exc})") from exc
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: expected a JSON object of members, got {type(raw).__name__}")
        for name, entry in raw.items():
            config = entry.get("config") if isinstance(entry, dict) else None
            if isinstance(config, dict) and config.get("session_id") == session:
                found.append((path.parent.name, str(name)))
    return found


def _blocks(path: Path) -> dict[str, float]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path}: unreadable block state ({type(exc).__name__}: {exc}); delete it") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a JSON object of member -> epoch seconds; delete it")
    return {str(k): float(v) for k, v in raw.items() if isinstance(v, int | float) and not isinstance(v, bool)}


def recently_blocked(root: Path, room: str, member: str, now: float) -> bool:
    at = _blocks(root / room / STATE_FILE).get(member)
    return at is not None and 0 <= now - at < REBLOCK_AFTER_S


def remember_block(root: Path, room: str, member: str, now: float) -> None:
    path = root / room / STATE_FILE
    blocks = _blocks(path)
    blocks[member] = now
    staging = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    staging.write_text(json.dumps(blocks) + "\n", encoding="utf-8")
    os.replace(staging, path)


def interpreter() -> str:
    """The Python that imports hstack: ``$HSTACK_ROOM_PYTHON``, else the ``#!`` interpreter of the shim."""
    override = os.environ.get(PYTHON_ENV)
    if override:
        return override
    program = shim()
    with program.open(encoding="utf-8", errors="replace") as handle:
        first = handle.readline().strip()
    found = first[2:].strip() if first.startswith("#!") else ""
    if not found or " " in found or not Path(found).is_file():
        raise ValueError(f"{program}: its first line {first[:120]!r} names no interpreter file; set ${PYTHON_ENV}")
    return found


def judge_timeout() -> float:
    """``$HSTACK_ROOM_READER_JUDGE_TIMEOUT_S`` (a positive number of seconds), else :data:`JUDGE_TIMEOUT_S`."""
    raw = os.environ.get(TIMEOUT_ENV)
    value = float(raw) if raw else JUDGE_TIMEOUT_S
    if not value > 0:
        raise ValueError(f"${TIMEOUT_ENV} must be a positive number of seconds, got {raw!r}")
    return value


def judge(root: Path, room: str, member: str) -> str | None:
    """The block text for ``member`` of ``room`` when the judge finds its reader dead, else ``None``."""
    command = [interpreter(), "-P", "-m", JUDGE_MODULE, str(root), room, member, "--shim", str(shim()),
               "--repo", str(repo_root())]
    done = subprocess.run(command, capture_output=True, text=True, timeout=judge_timeout(), check=False,
                          stdin=subprocess.DEVNULL)
    if done.returncode != 0:
        raise RuntimeError(f"{JUDGE_MODULE} exited {done.returncode}: {done.stderr.strip()[-400:]}")
    found = json.loads(done.stdout)
    reason = found.get("reason") if isinstance(found, dict) else None
    return reason if isinstance(reason, str) and reason else None


def decide(payload: object, root: Path, now: float) -> str | None:
    """The block reason, or ``None`` to let the stop through; raises on anything it cannot read."""
    if not isinstance(payload, dict):
        raise ValueError(f"the hook payload is a {type(payload).__name__}, not a JSON object")
    session = payload.get("session_id")
    if payload.get("stop_hook_active") is True or not isinstance(session, str) or not session:
        return None
    if env_mode() == "off":
        return None
    # Every member is judged before one block names them all: the stop that follows a block is stop_hook_active and
    # skips the whole check, so a reader left out here would stay dead until another turn (hstack#6811).
    dead: list[tuple[str, str, str]] = []
    for room, member in session_members(root, session):
        if not recently_blocked(root, room, member, now):
            reason = judge(root, room, member)
            if reason is not None:
                dead.append((room, member, reason))
    reasons: list[str] = []
    for room, member, reason in dead:
        warning = _remember(root, room, member, now, session)
        reasons.append(f"{reason} {warning}" if warning else reason)
    return "\n\n".join(reasons) or None


def _remember(root: Path, room: str, member: str, now: float, session: str) -> str | None:
    """Record the block's cooldown; a cooldown that cannot be written is logged and the reminder is still given, so
    one unwritable room never hides another's block (hstack#6811 round 2). The failure is also returned as a warning
    for that member's reason: without its cooldown the reminder may come back at the very next stop (hstack#6766)."""
    try:
        remember_block(root, room, member, now)
    except (OSError, ValueError) as exc:
        log(root, session, f"block given without its cooldown for {room}/{member}: {type(exc).__name__}: {exc}")
        return (f"Warning: the cooldown for {room}/{member} could not be saved ({type(exc).__name__}: {exc}), so "
                "this reminder may repeat at your next stop.")
    return None


def log(root: Path, session: object, line: str) -> None:
    """One line in ``<root>/reader-stop-hook.log`` (rotated to ``.1`` past 1 MiB); stderr when it cannot be written."""
    text = f"{datetime.now(UTC).isoformat(timespec='seconds')} session={session} {line}\n"
    path = root / LOG_FILE
    try:
        if path.is_file() and path.stat().st_size > LOG_MAX_BYTES:
            os.replace(path, path.with_name(LOG_FILE + ".1"))
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text)
    except OSError as exc:
        print(f"room_reader_stop_hook: {text.strip()} (log {path} unwritable: {exc})", file=sys.stderr)


def main(stdin: str) -> int:
    root, payload = rooms_root(), None
    try:
        payload = json.loads(stdin or "{}")
        reason = decide(payload, root, time.time())
    except Exception as exc:  # noqa: BLE001 - fail open: any error lets the stop through, logged
        session = payload.get("session_id") if isinstance(payload, dict) else None
        log(root, session, f"the stop is allowed: {type(exc).__name__}: {exc}")
        return 0
    if reason is not None:
        print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.stdin.read()))
