"""The rendered ``room_listeners`` entries of ``config.json``: the agent-room members whose listeners the ``host``
section grades (``check_platform.room_listeners``, read by :mod:`check_platform.room_listeners`).

``hstack sync`` checked each name and resolved the hub default when it wrote the file
(``hstack.check_platform_room_listeners``), so every field is explicit here and a missing or malformed one is a defect
of the file. An absent key (a render older than this knob) is none: the rows are one NA row.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

#: A room or member name as the hub accepts it; the same pattern the policy reader checks.
NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
_HUB_RE = re.compile(r"https?://[A-Za-z0-9.\-\[\]:]+")


@dataclass(frozen=True)
class RoomListener:
    """One agent-room member this repository's sessions answer for, on the hub at ``hub``."""

    room: str
    member: str
    hub: str
    #: Where the room's Telegram mirror runs (``hstack.check_platform_room_listeners.TELEGRAM_MODES``): ``here``
    #: (absent from the render: the default), ``elsewhere`` or ``none``; read by ``room_telegram/<room>``.
    telegram: str = "here"


#: The ``telegram`` values the render writes; the same tuple as ``hstack.check_platform_room_listeners``.
TELEGRAM_MODES = ("here", "elsewhere", "none")


def _is_hub(value: object) -> bool:
    """Whether ``value`` is ``http(s)://<host>[:<port>]``: the characters alone let a missing host or port 65536 by."""
    if not isinstance(value, str) or not _HUB_RE.fullmatch(value):
        return False
    try:
        parts = urlsplit(value)
        return bool(parts.hostname) and not parts.netloc.endswith(":") and parts.port != 0
    except ValueError:  # an unclosed IPv6 bracket, a port that is no number or is past 65535
        return False


def _listener(item: object, path: Path, error: type[Exception]) -> RoomListener:
    room = item.get("room") if isinstance(item, dict) else None
    member = item.get("member") if isinstance(item, dict) else None
    hub = item.get("hub") if isinstance(item, dict) else None
    telegram = item.get("telegram", TELEGRAM_MODES[0]) if isinstance(item, dict) else None
    if not (isinstance(room, str) and NAME_RE.fullmatch(room) and isinstance(member, str)
            and NAME_RE.fullmatch(member) and isinstance(hub, str) and _is_hub(hub)
            and telegram in TELEGRAM_MODES):
        raise error(f"{path}: a 'room_listeners' entry needs a 'room' and a 'member' matching {NAME_RE.pattern!r}, "
                    f"an http(s) 'hub' URL with a host and a valid port, and an optional 'telegram' of {TELEGRAM_MODES}; got {item!r}. "
                    "Re-run `hstack sync`.")
    return RoomListener(room, member, hub, str(telegram))


def read_room_listeners(payload: dict[str, object], path: Path, error: type[Exception]) -> tuple[RoomListener, ...]:
    """``room_listeners``: a list of ``{room, member, hub}``; absent is none. A defect raises ``error``."""
    raw = payload.get("room_listeners", [])
    if not isinstance(raw, list):
        raise error(f"{path}: 'room_listeners' must be a list of objects, got {raw!r}")
    return tuple(_listener(item, path, error) for item in raw)


#: Where the plan-owner to room-member map of the programme-stall ping lives in ``.hstack.yaml``.
OWNER_MEMBERS_KEY = "check_platform.programme_ping.owner_members"


def read_owner_members(payload: dict[str, object], path: Path, error: type[Exception]) -> tuple[tuple[str, str], ...]:
    """``programme_ping.owner_members`` as ``(owner, member)`` pairs; absent is none (an owner is its own member)."""
    block = payload.get("programme_ping", {})
    raw = block.get("owner_members", {}) if isinstance(block, dict) else None
    if not (isinstance(raw, dict) and all(isinstance(key, str) and NAME_RE.fullmatch(key) and isinstance(value, str)
                                          and NAME_RE.fullmatch(value) for key, value in raw.items())):
        raise error(f"{path}: 'programme_ping.owner_members' must map owner names to member names matching "
                    f"{NAME_RE.pattern!r}, got {block!r}. Re-run `hstack sync`.")
    return tuple(sorted(raw.items()))
