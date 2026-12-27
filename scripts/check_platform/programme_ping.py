"""The hourly programme-stall ping: tell a STALLED programme's owner in the room, ONCE per stall.

Ported from a consumer's reference implementation (programme qtp-reference-2026-12, row a4). There, 9 programmes read
STALLED for up to 94 h and no session was told: the check FAILed them on a board nobody owning them read. This tick
runs inside ``scripts/check-platform --archive-tick`` (the hourly scheduled archiver, row a30b), after the archive,
so no new daemon. One tick:

1. ``git fetch origin <branch>``, then ``scripts/standing_programmes_kpi.py --json`` grades every plan of the base
   branch with the check's own functions, over the open PRs read through the board's pinned GitHub account; its
   ``stalled`` list names each STALLED programme, its plan, its declared ``owner`` and its next unbuilt PR;
2. posts a short chat message to the owner in the room (``hstack room post <room> --as <member> --hub <hub>
   --kind chat --to <recipient>``), one point per line so the room's readability lint takes it. The recipient is
   the owner's member in ``check_platform.programme_ping.owner_members`` (a plan owner is a session-role name such
   as ``hstack-platform``, the room member answering for it may be ``platform``), else the owner itself; an owner
   the room has no member for fails naming that key and the room's members, never a guessed recipient;
3. writes ``programme-stalls.json`` in the board's state directory: the stalls it read and the ``pinged`` map,
   the once-per-stall memory.

The room, the sender and the hub are the FIRST ``check_platform.room_listeners`` entry of the rendered config (the
member this repository's sessions answer for); a repository that declares none has the ping off, said on stderr. A
tick that finds the ping off removes its state file, so a stall left open does not silence the next one: a programme
still STALLED when the ping is on again is pinged once more.
A stall is keyed by (programme, owner, next PR): a programme leaves ``pinged`` as soon as a tick reads it not
STALLED, so its next stall pings again, and a new owner or a new next PR of a still-stalled programme is a new
ping. A stalled programme with no owner is never pinged: nobody can be guessed, and the board already FAILs it.

Nothing is swallowed: a failed post is not recorded (the next tick retries it) and makes the tick exit 1, naming
the programme and the room's error; an unreadable read records ``read: unreadable`` with its cause and exits 2; an
unreadable state file stops the tick before any post (resetting it would ping every stall again). A tick another
tick holds the lock of defers with exit 75.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from check_platform.room_listener_config import OWNER_MEMBERS_KEY, RoomListener
from check_platform.rows import MeasureError
from check_platform.watch_state import EXIT_DEFERRED as EXIT_DEFERRED
from check_platform.watch_state import forget

STATE_NAME = "programme-stalls.json"
LOCK_NAME = "programme-ping.lock"
WATCH = "programme ping"
KPI_SCRIPT = "standing_programmes_kpi.py"
SCHEMA = 1
POST_TIMEOUT_SECONDS = 60.0
READ_TIMEOUT_SECONDS = 300.0
PAGE = 100

Pinged = dict[str, dict[str, object]]
#: ``(owner, text)``; raises :class:`PingError` when the room did not take the message.
Poster = Callable[[str, str], None]
GhRunner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


class PingError(RuntimeError):
    """The room did not take a ping, the stalls cannot be read, or the ping state cannot be read."""


@dataclass(frozen=True)
class Stall:
    """One STALLED programme as ``standing_programmes_kpi.py --json`` names it."""

    ident: str
    path: str
    next_pr: str
    owner: str | None
    age_hours: float | None


def message(stall: Stall) -> str:
    """The ping: three short lines, under the room's 200-character line limit for any sane plan path."""
    since = "with no recorded activity" if stall.age_hours is None else f"for {stall.age_hours:.0f} h"
    return "\n".join((f"Programme {stall.ident} is STALLED {since}.",
                      f"Next PR: {stall.next_pr}. Take it, or re-declare programme.in_flight.",
                      f"Plan: {stall.path}"))


def tick(stalls: Sequence[Stall], pinged: Mapping[str, Mapping[str, object]], now: datetime,
         post: Poster) -> tuple[Pinged, list[str], list[str]]:
    """(the new ``pinged`` map, the pings sent, the failed posts). Only a STALLED programme stays in the map."""
    current = {stall.ident: stall for stall in stalls}
    kept: Pinged = {ident: dict(entry) for ident, entry in pinged.items() if ident in current}
    sent: list[str] = []
    failures: list[str] = []
    for ident, stall in current.items():
        entry = kept.get(ident, {})
        if stall.owner is None or (entry.get("owner"), entry.get("next_pr")) == (stall.owner, stall.next_pr):
            continue
        text = message(stall)
        try:
            post(stall.owner, text)
        except PingError as exc:
            failures.append(f"{ident}: {exc}")
            continue
        kept[ident] = {"owner": stall.owner, "next_pr": stall.next_pr, "pinged_at": now.isoformat(), "text": text}
        sent.append(f"{ident} -> {stall.owner}")
    return kept, sent, failures


def room_members(listener: RoomListener, program: str = "hstack") -> str:
    """The room's member list as ``hstack room members`` prints it, or why it could not be read: error text only."""
    argv = [program, "room", "members", listener.room, "--hub", listener.hub]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=POST_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"<unlisted: {type(exc).__name__}: {exc}>"
    if result.returncode:
        return f"<unlisted, exit {result.returncode}: {(result.stderr or result.stdout).strip()}>"
    return " ".join(result.stdout.split()) or "<none listed>"


def no_member_error(owner: str, member: str, listener: RoomListener, cause: str, members: str) -> PingError:
    """The refusal of an owner the room has no member for: what to set, never a guessed recipient."""
    mapped = "" if member == owner else f" (mapped to @{member})"
    return PingError(f"plan owner {owner!r}{mapped} is no member of room {listener.room}; its members: {members}. "
                     f"Map the owner to the member answering for it under {OWNER_MEMBERS_KEY} in .hstack.yaml "
                     f"(e.g. `{owner}: <member>`), then `hstack sync`. Room said: {cause}")


def room_poster(listener: RoomListener, owner_members: Mapping[str, str] | None = None,
                program: str = "hstack") -> Poster:
    """Post to ``owner``'s member (``owner_members``, else the owner) in the listener's room, as its member, on its
    hub; any failure is a :class:`PingError`, a recipient the room does not know names the config key."""
    mapping = dict(owner_members or {})

    def post(owner: str, text: str) -> None:
        member = mapping.get(owner, owner)
        argv = [program, "room", "post", listener.room, "--as", listener.member, "--hub", listener.hub,
                "--kind", "chat", "--to", member, text]
        try:
            result = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=POST_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PingError(f"hstack room post --to {member} could not run: {type(exc).__name__}: {exc}") from exc
        if result.returncode:
            cause = (result.stderr or result.stdout).strip() or "<no output>"
            if "no member" in cause:
                raise no_member_error(owner, member, listener, cause, room_members(listener, program))
            raise PingError(f"hstack room post {listener.room} --to {member} exited {result.returncode}: {cause}")

    return post


def parse_stalls(block: object) -> list[Stall]:
    """The ``stalled`` list of the KPI script's ``--json`` block; an unreadable one is a :class:`PingError`."""
    if not isinstance(block, dict) or block.get("read") != "ok" or not isinstance(block.get("stalled"), list):
        raise PingError(f"{KPI_SCRIPT} --json gave no readable 'stalled' list: {str(block)[:300]}")
    stalls = []
    for item in block["stalled"]:
        ident, path, next_pr = (item.get(key) if isinstance(item, dict) else None for key in ("id", "path", "next_pr"))
        owner, age = (item.get(key) if isinstance(item, dict) else None for key in ("owner", "age_hours"))
        if not (isinstance(ident, str) and isinstance(path, str) and isinstance(next_pr, str)
                and (owner is None or isinstance(owner, str))
                and (age is None or (isinstance(age, (int, float)) and not isinstance(age, bool)))):
            raise PingError(f"{KPI_SCRIPT} --json: a malformed 'stalled' entry {item!r}")
        stalls.append(Stall(ident, path, next_pr, owner or None, None if age is None else float(age)))
    return stalls


def open_prs(runner: GhRunner, repo: str) -> list[object]:
    """``[{number, body}]`` of the open PRs through the board's pinned account; a full page is refused as partial."""
    try:
        result = runner(["api", f"repos/{repo}/pulls?state=open&per_page={PAGE}", "--jq", "[.[] | {number, body}]"])
        if result.returncode:
            raise PingError(f"gh api repos/{repo}/pulls exited {result.returncode}: {result.stderr.strip()}")
        listing = json.loads(result.stdout)
    except (MeasureError, ValueError) as exc:
        raise PingError(f"gh api repos/{repo}/pulls: {exc}") from exc
    if not isinstance(listing, list) or len(listing) >= PAGE:
        raise PingError(f"gh api repos/{repo}/pulls: expected under {PAGE} open PRs as a list, got "
                        f"{str(listing)[:200]}")
    return listing


def read_stalls(repo_root: Path, branch: str, listing: list[object], now: datetime) -> list[Stall]:
    """``origin/<branch>`` fetched, then the KPI script's stalls over ``listing``; a failure is a :class:`PingError`."""
    fetched = subprocess.run(["git", "-C", str(repo_root), "fetch", "--quiet", "origin", branch],
                             capture_output=True, text=True, check=False, timeout=READ_TIMEOUT_SECONDS)
    if fetched.returncode:
        raise PingError(f"git fetch origin {branch} in {repo_root} exited {fetched.returncode}: "
                        f"{fetched.stderr.strip()}")
    with tempfile.TemporaryDirectory(prefix="programme-ping-") as scratch:
        listing_path = Path(scratch) / "open-prs.json"  # a file: bodies add up past Linux's 128 KiB argv cap
        listing_path.write_text(json.dumps(listing), encoding="utf-8")
        argv = [sys.executable, str(repo_root / "scripts" / KPI_SCRIPT), "--repo-root", str(repo_root),
                "--base-ref", f"origin/{branch}", "--open-prs-file", str(listing_path), "--now", now.isoformat(),
                "--json"]
        result = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=READ_TIMEOUT_SECONDS)
    if result.returncode not in (0, 1):
        raise PingError(f"{KPI_SCRIPT} exited {result.returncode}: {(result.stderr or result.stdout).strip()[-300:]}")
    try:
        return parse_stalls(json.loads(result.stdout))
    except ValueError as exc:
        raise PingError(f"{KPI_SCRIPT} --json printed no JSON: {exc}") from exc


def load_pinged(path: Path) -> Pinged:
    """The ``pinged`` map of the state file; none yet is empty, an unreadable one is a :class:`PingError`."""
    if not path.exists():
        return {}
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise PingError(f"{path}: unreadable ping state ({exc}); repair it by hand, never reset it (every stall "
                        "would be pinged again)") from exc
    pinged = raw.get("pinged") if isinstance(raw, dict) else None
    if not isinstance(pinged, dict) or not all(isinstance(entry, dict) for entry in pinged.values()):
        raise PingError(f"{path}: 'pinged' must map programme ids to objects, got {pinged!r}")
    return {str(ident): dict(entry) for ident, entry in pinged.items()}


def write_state(path: Path, payload: Mapping[str, object]) -> None:
    """Replace the state file atomically, so a reader never sees half a record."""
    partial = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    partial.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(partial, path)


def _stall_json(stall: Stall) -> dict[str, object]:
    return {"id": stall.ident, "path": stall.path, "next_pr": stall.next_pr, "owner": stall.owner,
            "age_hours": stall.age_hours}


def _locked_tick(path: Path, now: datetime, read: Callable[[], list[Stall]], post: Poster) -> int:
    try:
        pinged = load_pinged(path)
    except PingError as exc:
        print(f"programme ping FAILED: {exc}", file=sys.stderr)
        return 2
    base: dict[str, object] = {"schema": SCHEMA, "measured_at": now.isoformat()}
    try:
        stalls = read()
    except (PingError, OSError, subprocess.TimeoutExpired) as exc:
        write_state(path, {**base, "read": "unreadable", "cause": str(exc), "pinged": pinged})
        print(f"programme ping: UNREADABLE {exc}", file=sys.stderr)
        return 2
    kept, sent, failures = tick(stalls, pinged, now, post)
    write_state(path, {**base, "read": "ok", "stalled": [_stall_json(s) for s in stalls], "pinged": kept,
                       "sent": sent, "failures": failures})
    lines = [*(f"programme ping sent: {item}" for item in sent), *(f"programme ping FAILED: {f}" for f in failures)]
    for line in lines:
        print(line, file=sys.stderr)
    return 1 if failures else 0


def run(state_dir: Path, now: datetime, read: Callable[[], list[Stall]], post: Poster) -> int:
    """One tick under its own lock: 0 every owed ping sent, 1 a post failed, 2 an unreadable input, 75 busy."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / LOCK_NAME).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("programme ping deferred: another tick holds its lock", file=sys.stderr)
            return EXIT_DEFERRED
        return _locked_tick(state_dir / STATE_NAME, now, read, post)


def board_tick(state_dir: Path, now: datetime, repo_root: Path, repo: str, branch: str,
               listeners: Sequence[RoomListener], runner: GhRunner,
               owner_members: Mapping[str, str] | None = None) -> int:
    """The archive tick's ping: off (said on stderr, its state removed) with no room listener or no KPI script, else
    :func:`run`."""
    if not listeners:
        print("programme ping off: no check_platform.room_listeners entry names a room to post in", file=sys.stderr)
        return forget(state_dir / STATE_NAME, LOCK_NAME, WATCH)
    if not (repo_root / "scripts" / KPI_SCRIPT).is_file():
        print(f"programme ping off: scripts/{KPI_SCRIPT} is not shipped in {repo_root}", file=sys.stderr)
        return forget(state_dir / STATE_NAME, LOCK_NAME, WATCH)
    return run(state_dir, now, lambda: read_stalls(repo_root, branch, open_prs(runner, repo), now),
               room_poster(listeners[0], owner_members))


def after_archive(archive_code: int, ping_code: int) -> int:
    """The tick's exit: the archive's own failure first, then the ping's; a deferred or clean archive never hides
    a failed ping, which the ping already named on stderr."""
    if archive_code not in (0, EXIT_DEFERRED):
        return archive_code
    return ping_code or archive_code
