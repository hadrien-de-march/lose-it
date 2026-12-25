"""The reads behind the ``room_listener/<room>/<member>`` rows: the host's process list, the room hub, and which
operator messages no member has answered. Read-only: nothing here posts, re-arms, starts or stops anything.

Every read is a module-level seam (:func:`process_argvs`, :func:`hub_get`) the tests replace with fakes, so no test
lists the real processes or opens a socket.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from check_platform.rows import MeasureError

#: The listing every host has: one line per process, its whole command line (``-ww``: never truncated).
PS_ARGV = ("ps", "-axww", "-o", "command=")
PS_TIMEOUT_SECONDS = 30
HUB_TIMEOUT_SECONDS = 10
OPERATOR, SYSTEM, REACTION = "operator", "room", "reaction"
#: The hub's own default ``answer_deadline`` (``hstack.agent_room.deadline.DEADLINE_DEFAULT``) when a room sets none.
DEFAULT_DEADLINE = "15m"
#: Operator messages older than this are not graded: the row is about a listener that is down NOW.
LOOKBACK = timedelta(hours=24)

#: The subcommands a listener runs: ``listen`` (the sanctioned one, it writes a heartbeat) and the older ``wait``.
LISTENER_COMMANDS = ("listen", "wait")
#: The program the listener runs, and the folder of its stable shim (``hstack.agent_room.listen.SHIM``). Kept apart
#: so this canonical file carries no ``/<repository>`` path: the board census refuses one in every canonical file.
PROGRAM, SHIM_DIR = "hstack", "~/.local/bin"
#: What a session runs to listen: the stable shim, never a build path (hstack's ``docs/agent-room/sessions.md``).
LISTEN_COMMAND = f"{SHIM_DIR}/{PROGRAM} room listen"
#: An interpreter's file name (``python3.14``, macOS's ``Python``), and its option words: the flags before the first one
#: that takes a value (``-c``, ``-m``, ``-W``, ``-X``), that letter, and the value when it is in the same word.
PYTHON_NAME = re.compile(r"python(?:w|\d+(?:\.\d+)*t?)?", re.IGNORECASE)
PYTHON_OPTION = re.compile(r"-[A-Za-z]*?([cmWX])(.*)", re.DOTALL)
#: The options of those subcommands that take no value.
FLAGS = frozenset({"--all"})
#: Where ``hstack room listen`` writes ``<room>/listen-<member>.beat`` (``hstack.agent_room.listen.Beat``: a JSON
#: object with ``at`` (ISO time), ``pid``, ``last_id`` and ``executable``), at least every 30 s.
ROOM_ROOT = Path.home() / ".hstack" / "agent-room"
#: A heartbeat older than this means the listener is gone or stuck.
BEAT_MAX_AGE = timedelta(minutes=2)
#: The ``driver`` of a heartbeat ``hstack room run-drivers`` writes for each member it drives
#: (``hstack.agent_room.runner_beats``): such a member has no listener process, the room runner answers for it.
RUN_DRIVERS = "run-drivers"

#: The call marks the voice-call moderator writes (``hstack.agent_room.model.CALL_MARK`` and ``_VOICE_MARK``, pinned
#: to these by ``tests/test_room_listener_call_turns.py``): this file imports nothing from hstack. The hub stores no
#: structured field on a call turn (``kind`` is ``chat``), so the text mark is the only marker.
CALL_MARK, VOICE_MARK, VS16 = "\N{TELEPHONE RECEIVER}", "\N{MICROPHONE}", "\N{VARIATION SELECTOR-16}"
#: The call summary (``hstack.voice_call.turns.summary_text``): ``📞 Call 18:14-18:19 in QTP: ... (no answer needed)``.
CALL_SUMMARY = re.compile(
    r"^\s*" + CALL_MARK + VS16 + r"?\s*Call (\d\d):(\d\d)-(\d\d):(\d\d) in .*\(no answer needed\)", re.DOTALL)
#: A message this much before the call's start still belongs to it (the summary's minutes are rounded).
CALL_SLACK = timedelta(minutes=1)

Json = dict[str, object]


class HublessBeat(Exception):
    """A run-drivers heartbeat with no ``hub`` field: written by a runner older than the field, so the hub it drives
    is unknown and the row is UNKNOWN until that runner restarts (DECIDED on #5975, option A)."""


class HubUnreachable(Exception):
    """The hub did not answer at all (no listener on the URL, a timeout): the rows are UNKNOWN, never green."""


class HubRefused(Exception):
    """The hub answered with an HTTP error (``status``), e.g. 404 for a room it does not have."""

    def __init__(self, url: str, status: int, detail: str) -> None:
        super().__init__(f"GET {url}: HTTP {status}: {detail}")
        self.status = status


def process_argvs() -> list[list[str]]:
    """Every process's command line split into its argument words, from :data:`PS_ARGV`."""
    try:
        proc = subprocess.run(list(PS_ARGV), capture_output=True, text=True, check=False, timeout=PS_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MeasureError(" ".join(PS_ARGV), f"{type(exc).__name__}: {exc}") from exc
    if proc.returncode != 0:
        raise MeasureError(" ".join(PS_ARGV), f"exit {proc.returncode}: {proc.stderr.strip()[-300:]}")
    return [line.split() for line in proc.stdout.splitlines() if line.strip()]


def hub_get(url: str) -> Json:
    """One GET of the hub, as a JSON object; loopback needs no token (the hub trusts a loopback peer)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=HUB_TIMEOUT_SECONDS) as reply:
            payload = json.loads(reply.read())
    except urllib.error.HTTPError as exc:
        raise HubRefused(url, exc.code, exc.read().decode("utf-8", "replace")[:300]) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise HubUnreachable(f"GET {url}: {type(exc).__name__}: {exc}") from exc
    if not isinstance(payload, dict):
        raise HubUnreachable(f"GET {url}: the hub answered with a non-object")
    return payload


def read_beat(room: str, member: str) -> Json | None:
    """The heartbeat ``room listen`` wrote for ``member`` (:data:`ROOM_ROOT`), ``None`` when there is none."""
    return _json_file(ROOM_ROOT / room / f"listen-{member}.beat", "the heartbeat")


def _json_file(path: Path, what: str) -> Json | None:
    """A JSON object file, ``None`` when it does not exist; unreadable, or not an object, raises MeasureError."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise MeasureError(f"read {path}", f"not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise MeasureError(f"read {path}", f"{what} is not a JSON object")
    return payload


def beat_hub(beat: Json) -> str:
    """The hub a run-drivers heartbeat names (no trailing slash); :class:`HublessBeat` for one with no ``hub``: it
    is never read as any hub's, the loopback one included."""
    if "hub" not in beat:
        raise HublessBeat("the run-drivers heartbeat names no hub (written before the hub field)")
    hub = beat["hub"]
    if not isinstance(hub, str):
        raise MeasureError("read <room>/listen-<member>.beat", f"`hub` is not a URL string: {hub!r}")
    return hub.rstrip("/")


def pid_alive(pid: int) -> bool:
    """Whether a process with ``pid`` exists (signal 0 probes without sending anything)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def beat_problem(beat: Json | None, now: datetime) -> str | None:
    """Why the heartbeat says the listener is not listening, or ``None`` when it is fresh and its pid alive."""
    if beat is None:
        return "no heartbeat: no `hstack room listen` has run for it"
    at, pid = beat.get("at"), beat.get("pid")
    if not isinstance(pid, int) or not isinstance(at, str):
        raise MeasureError("read <room>/listen-<member>.beat", f"expected an `at` time and a `pid`, got {beat!r}")
    if not pid_alive(pid):
        return f"heartbeat pid {pid} is dead"
    age = now - datetime.fromisoformat(at)
    if age > BEAT_MAX_AGE:
        return f"heartbeat {int(age.total_seconds() // 60)} min old (pid {pid})"
    return None


def room_url(hub: str, room: str, tail: str) -> str:
    return f"{hub.rstrip('/')}/rooms/{quote(room)}/{tail}"


def program_index(argv: Sequence[str]) -> int | None:
    """The word that names the program ``argv`` runs: word 0, or, when word 0 is a Python interpreter, its script or
    ``-m`` module, found past the interpreter's own options; ``None`` when it runs neither (``-c`` code, stdin). A
    ``grep``, an editor or a shell whose ARGUMENTS name ``hstack`` runs ``grep``, the editor or the shell."""
    if not PYTHON_NAME.fullmatch(os.path.basename(argv[0])):
        return 0
    index = 1
    while index < len(argv) and argv[index].startswith("-"):
        option = PYTHON_OPTION.fullmatch(argv[index])
        letter, value = option.groups() if option else ("", "")
        if letter == "c" or argv[index] == "-":
            return None
        if letter == "m" or argv[index] == "--":
            return index + 1
        index += 2 if letter and not value else 1
    return index


def _wait_args(words: Sequence[str]) -> tuple[str | None, str | None]:
    """``(room, --for member)`` of the words after ``room wait`` or ``room listen``. Every option takes a value but
    the flags in :data:`FLAGS`, so the room is the first word that is neither an option nor an option's value."""
    room, member, index = None, None, 0
    while index < len(words):
        word = words[index]
        if word.startswith("--for="):
            member = word.removeprefix("--for=")
        elif word.startswith("-") and "=" not in word and word not in FLAGS:
            if word == "--for" and index + 1 < len(words):
                member = words[index + 1]
            index += 1
        elif not word.startswith("-") and room is None:
            room = word
        index += 1
    return room, member


def is_listener(argv: Sequence[str], room: str, member: str) -> bool:
    """Whether ``argv`` is ``hstack room listen|wait <room> --for <member>`` (options in any order), matched word by
    word, never by a substring of the command line."""
    index = program_index(argv)
    if index is None or index + 2 >= len(argv) or os.path.basename(argv[index]) != PROGRAM:
        return False
    return (argv[index + 1] == "room" and argv[index + 2] in LISTENER_COMMANDS
            and _wait_args(argv[index + 3:]) == (room, member))


def deadline_of(settings: Mapping[str, object]) -> timedelta | None:
    """The room's ``answer_deadline`` (``<n>m``), or ``None`` for ``off``; a value it cannot read raises."""
    value = settings.get("answer_deadline", DEFAULT_DEADLINE)
    if value == "off":
        return None
    text = str(value)
    if not (text.endswith("m") and text[:-1].isdigit() and int(text[:-1]) > 0):
        raise MeasureError("GET /rooms/<room>/settings", f"answer_deadline {value!r} is neither `off` nor `<n>m`")
    return timedelta(minutes=int(text[:-1]))


def _answered(messages: Sequence[Json]) -> set[int]:
    """Ids every member message replies to, directly or up its reply chain (a route by the room included). Each id is
    walked once, however long the chain, so a malformed log that loops ends the walk too."""
    by_id = {int(str(m["id"])): m for m in messages}
    answered: set[int] = set()
    for message in messages:
        if message.get("sender") in (OPERATOR, SYSTEM):
            continue
        parent = message.get("in_reply_to")
        while isinstance(parent, int) and parent not in answered:
            answered.add(parent)
            parent = by_id.get(parent, {}).get("in_reply_to")
    return answered


def _for_member(message: Json, member: str) -> bool:
    to = message.get("to")
    return not to or (isinstance(to, list) and member in to)


def _spoke_after(messages: Sequence[Json]) -> dict[str, int]:
    """Each member's newest non-reaction message id (anyone but the operator and the room itself)."""
    newest: dict[str, int] = {}
    for message in messages:
        sender = str(message.get("sender"))
        if sender not in (OPERATOR, SYSTEM) and message.get("kind") != REACTION:
            newest[sender] = max(newest.get(sender, 0), int(str(message["id"])))
    return newest


def _heard(message: Json, chain: set[int], newest: dict[str, int]) -> bool:
    """Whether a member answered ``message``: a reply anywhere down its chain, or a later post by a member it is
    addressed to (any member when it is addressed to no one)."""
    number, to = int(str(message["id"])), message.get("to")
    if number in chain:
        return True
    speakers = newest if not to or not isinstance(to, list) else {name: newest.get(name, 0) for name in map(str, to)}
    return any(last > number for last in speakers.values())


def is_call_turn(message: Mapping[str, object]) -> bool:
    """Whether ``message`` was spoken in a voice call, answered live there (``hstack.agent_room.model.is_call_line``).

    Pure: no I/O, no listener state. Reads the hub message's ``text`` key only: the microphone, then the call mark.
    """
    text = str(message.get("text", "")).lstrip()
    return text.startswith(VOICE_MARK) and text.removeprefix(VOICE_MARK).lstrip(VS16).lstrip().startswith(CALL_MARK)


def _call_window(summary: Mapping[str, object]) -> tuple[datetime, datetime] | None:
    """``(start, end)`` of the call a summary message reports (its ``created_at`` is the hang-up), else ``None``."""
    found = CALL_SUMMARY.match(str(summary.get("text", "")))
    if found is None:
        return None
    first, second, third, fourth = (int(group) for group in found.groups())
    length = timedelta(minutes=(third * 60 + fourth - first * 60 - second) % (24 * 60))
    end = datetime.fromisoformat(str(summary.get("created_at")))
    return end - length - CALL_SLACK, end


def _call_windows(messages: Sequence[Mapping[str, object]]) -> list[tuple[datetime, datetime]]:
    """The window of each call whose summary is in ``messages``."""
    return [window for message in messages if (window := _call_window(message)) is not None]


def _inside_call(message: Mapping[str, object], windows: Sequence[tuple[datetime, datetime]]) -> bool:
    when = datetime.fromisoformat(str(message.get("created_at")))
    return any(start <= when <= end for start, end in windows)


def owed_answer(message: Mapping[str, object], later_messages: Sequence[Mapping[str, object]]) -> bool:
    """Whether ``message`` is owed an answer at all: not a call turn (:func:`is_call_turn`), and not inside the
    window of a call whose summary (``📞 Call HH:MM-HH:MM in <room>: ... (no answer needed)``) is in
    ``later_messages``. Pure. Reads the hub message keys ``text`` and ``created_at`` (ISO time) of ``message``, and
    the same two keys of each summary.
    """
    return not is_call_turn(message) and not _inside_call(message, _call_windows(later_messages))


def unanswered(messages: Sequence[Json], member: str, now: datetime,
               deadline: timedelta) -> list[tuple[int, timedelta]]:
    """``(id, age)`` of each operator message (not a reaction, not a private-chat line) to ``member`` or to no one,
    unanswered past ``deadline`` and within :data:`LOOKBACK`, oldest first.

    Answered: a member's message replies to it anywhere down its reply chain (a reaction and the hub's route
    included), or a member it is addressed to (any member, when it is addressed to no one) posted after it. Measured
    on the live rooms 2026-12-07: sessions often answer a burst of operator lines with ONE reply to its first line, or
    with no reply link at all, so a chain-only reading flagged 8 answered messages across two rooms.
    """
    chain, newest, late = _answered(messages), _spoke_after(messages), []
    windows = _call_windows(messages)  # each summary is parsed once, not once per message
    for message in messages:
        if (message.get("sender") != OPERATOR or message.get("kind") == REACTION or message.get("private")
                or not _for_member(message, member) or is_call_turn(message)
                or _inside_call(message, windows)):
            continue
        age = now - datetime.fromisoformat(str(message.get("created_at")))
        if deadline < age <= LOOKBACK and not _heard(message, chain, newest):
            late.append((int(str(message["id"])), age))
    return late
