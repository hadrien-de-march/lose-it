"""One room message when the audit of the session reviews stops running, from the hourly ``--archive-tick``.

The audit (``scripts/session_review_audit.py``, a launchd job every 15 minutes) tells the room when its passes fail. A
job that is gone, or that breaks before its first line, tells nothing. Each pass, a failed one too, first replaces the
audit's state file, so the file's age is the age of the last pass. A host whose audit never ran has no such file, and
the watch is off there; a file that this watch saw and that is gone counts as an audit that stopped.

A machine that slept has an old file and a live job. So two ticks at least 30 minutes apart must find the file old, and
unchanged between them. The message is sent once, and once more when a pass ran again. What was told is written before a
post and after it, and a post that failed is sent by the next tick while the audit is still stopped: an audit that runs
again before the room took the message is not told. The watch is off, and forgets what it told, without a
``room_listeners`` entry (said on stderr) and while this checkout's ``review.session.mode`` is off.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Mapping
from datetime import datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from check_platform.config import BoardConfig
from check_platform.programme_ping import PingError, room_poster, write_state
from check_platform.room_listener_config import RoomListener
from check_platform.watch_state import forget, under_lock

STATE_NAME, LOCK_NAME = "session-review-watch.json", "session-review-watch.lock"
WATCH = "session review watch"
RUN_ROOT_ENV = "HSTACK_SESSION_REVIEW_DIR"
#: UNVALIDATED: a judgement. Eight missed passes; and long enough after a wake for the job to have run.
OLD_SECONDS, CONFIRM_SECONDS = 7200.0, 1800.0
Poster = Callable[[str, str], None]
Seen = Mapping[str, object]


def audit_file(repo: str) -> Path:
    """The state file of the audit (``session_review_audit_state.path_of``)."""
    root = os.environ.get(RUN_ROOT_ENV) or str(Path.home() / ".hstack" / "session-review")
    return Path(root) / f"audit.{repo.replace('/', '.')}.json"


def switched_off(root: Path) -> bool:
    """Whether this checkout's ``.hstack.yaml`` says that session reviews are off, which is also the default."""
    import yaml  # noqa: PLC0415 - only a host whose audit has run reads the setting

    path = root / ".hstack.yaml"
    try:
        document: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise ValueError(f"{path} is not valid YAML: {error}") from error
    for key in ("review", "session"):
        document = document.get(key) if isinstance(document, dict) else None
    return not isinstance(document, dict) or document.get("mode", "off") in ("off", False)


def _clock(at: float, zone: str) -> str:
    return f"{datetime.fromtimestamp(at, ZoneInfo(zone)):%d %B, %H:%M %Z}"


def message(changed: float, now: float, zone: str, member: str) -> str:
    """What stopped, what still works and who repairs it."""
    return "\n\n".join((
        "🟠 The comparison of session reviews with their logs has stopped",
        f"What happened: its job last ran on {_clock(changed, zone)}. It should run every 15 minutes.\n"
        "Until it runs again, nobody notices a changed review.",
        "What still works: nothing merges without a review that the server made or checked.",
        f"Who repairs it: the session behind {member}.\n"
        "It reads the job's row on the platform board and the job's log, and installs the job again.",
        f"Details: session_review_audit.py install; docs/session-review.md, \"The audit\".\n⏱ {_clock(now, zone)}"))


def over_message(now: float, zone: str) -> str:
    """Said once when a pass ran again."""
    return f"✅ Over: the job that compares session reviews with their logs runs again.\n\n⏱ {_clock(now, zone)}"


def step(seen: Seen, changed: float, now: float, zone: str, room: RoomListener, post: Poster) -> Seen:
    """What to remember after one look at a file last *changed* then. A post that fails raises: nothing new is kept."""
    if now - changed <= OLD_SECONDS:
        if seen.get("told"):
            post(room.member, over_message(now, zone))
        return {"changed": changed}
    since = seen.get("old_since")
    if seen.get("changed") != changed or not isinstance(since, (int, float)):
        return {"changed": changed, "old_since": now, "told": bool(seen.get("told"))}
    if now - since >= CONFIRM_SECONDS and not seen.get("told"):
        post(room.member, message(changed, now, zone, room.member))
        return {**seen, "told": True}
    return seen


def _load(path: Path) -> Seen:
    if not path.exists():
        return {}
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"expected an object, got {type(raw).__name__}")
    return raw


def _look(kept: Path, file: Path, now: float, zone: str, room: RoomListener, post: Poster) -> int:
    """One look under the watch's lock."""
    seen = _load(kept)
    changed = file.stat().st_mtime if file.exists() else seen.get("changed")
    if not isinstance(changed, (int, float)):
        return 0  # the audit never ran on this host
    write_state(kept, seen)  # a tick that cannot remember says nothing
    write_state(kept, step(seen, changed, now, zone, room, post))
    return 0


def board_tick(state_dir: Path, now: datetime, repo: str, board: BoardConfig, root: Path,
               poster: Callable[[RoomListener], Poster] = room_poster) -> int:
    """The archive tick's look at the audit: 0 looked or off, 1 a post failed, 2 a file that cannot be read or written,
    75 when another tick holds the lock."""
    file, kept = audit_file(repo), state_dir / STATE_NAME
    try:
        if not file.exists() and not kept.exists():
            return 0
        if not board.room_listeners:
            print(f"{WATCH} off: no check_platform.room_listeners entry names a room", file=sys.stderr)
            return forget(kept, LOCK_NAME, WATCH)
        if switched_off(root):
            return forget(kept, LOCK_NAME, WATCH)
        room = board.room_listeners[0]
        return under_lock(kept, LOCK_NAME, WATCH, partial(
            _look, file=file, now=now.timestamp(), zone=board.timezone, room=room, post=poster(room)))
    except PingError as exc:
        print(f"{WATCH} FAILED: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"{WATCH} FAILED: {file}, {kept} or {root / '.hstack.yaml'}: {exc}", file=sys.stderr)
        return 2
