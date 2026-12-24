"""``host`` rows ``room_telegram/<room>``: is each declared room listener's room CONNECTED to Telegram, as its hub says?

OPERATOR ORDER 2026-12-09 ~08:35 Paris, verbatim: *"add in check platform a fail if the listener is not connected to
telegram"*. The operator's Telegram message reaches a listener through a chain: Telegram, the room's relay (a
``hstack room telegram --room <room>`` process polling ``getUpdates`` for the room's chat), the hub, the listener.
This row grades the relay's presence, and ``room_inbound`` keeps grading its polling health.

Room-hub-on-vps row 7: the row reads the relay through the room's HUB, never this host's files or process list, so it
grades a relay that runs on another machine (the box). Every relay posts a report to its hub each minute
(``hstack.agent_room.relay_report``; the hub serves them at ``GET /rooms/<room>/relays``,
``hstack.agent_room.hub_relays``; this board imports nothing from hstack, so it reads the answer itself: change both
together). One row per room of ``check_platform.room_listeners``, read-only (it never starts or restarts anything):

- FAIL when no relay of the room ever reported to the hub, when none names a Telegram chat (``group_id``), or when
  the newest report is older than :data:`STALE` (the relay is gone or cannot reach the hub); each names the missing
  link and the command that restores it;
- NA when the room's entries say ``telegram: elsewhere`` (another hub's board grades the relay) or ``telegram: none``
  (a Telegram-less room), from ``.hstack.yaml``;
- UNKNOWN when the hub does not answer or refuses: never a PASS from a hub that cannot be read.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial

from check_platform import room_listener_reads as reads
from check_platform.context import Context, guarded
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "host"
NONE_ROW = "room_telegram"
ROW_PREFIX = "room_telegram/"
#: The launchd label ``hstack room service install --telegram <room>`` writes (``hstack.agent_room.serve``).
SERVICE_LABEL = "com.hstack.agent-room-telegram.{room}"
#: A relay reports every minute (``hstack.agent_room.relay_report.REPORT_S``); five missed reports read it gone.
STALE = timedelta(minutes=5)
TARGET = ("a relay of the room (`hstack room telegram --room <room>`) with a Telegram chat reported to the room's hub "
          f"within {int(STALE.total_seconds() // 60)} min (or the room is declared `telegram: elsewhere` or `none`)")
INSTALL = ("install the room's relay: `hstack room setup` (the repository's `room:` block), or `hstack room service "
           "install --telegram {room} --hub {hub} --hub-bot <bot> --group-id <chat id>`; a relay on an hstack older than its hub "
           "reports (room-hub-on-vps row 7) does not report: restart it on the current hstack")
ELSEWHERE = ("if another hub serves this room's relay, set `telegram: elsewhere` on the room's entries of "
             "`check_platform.room_listeners` (`none` for a Telegram-less room), then `hstack sync`")
START_HUB = "start the room hub on {hub} (`hstack room serve`), then rerun"

Json = dict[str, object]


def relay_reports(hub: str, room: str) -> tuple[str, dict[str, Json]]:
    """The URL read and the relay reports the hub holds for ``room``, by bot; raises
    :class:`room_listener_reads.HubUnreachable` or ``HubRefused`` when the hub cannot be read, and a
    :class:`MeasureError` for an answer of the wrong shape."""
    url = reads.room_url(hub, room, "relays")
    relays = reads.hub_get(url).get("relays")
    if not isinstance(relays, dict) or not all(isinstance(report, dict) for report in relays.values()):
        raise MeasureError(f"GET {url}", "expected 'relays' as an object of reports; check the hub version")
    return url, {str(bot): dict(report) for bot, report in relays.items()}


def hub_unknown(row_id: str, target: str, hub: str, url: str, exc: Exception) -> Row:
    """The UNKNOWN row of a hub that did not answer, or refused."""
    return Row(row_id, SECTION, Status.UNKNOWN, f"hub {hub} did not answer: {exc}"[:VALUE_CHARS], target, (url,),
               action=START_HUB.format(hub=hub))


def has_chat(report: Json) -> bool:
    """Whether a relay report names a Telegram chat: a non-zero integer ``group_id``."""
    chat = report.get("group_id")
    return type(chat) is int and chat != 0


def age(report: Json, now: datetime) -> timedelta:
    """How long ago the hub received ``report``."""
    try:
        return now - datetime.fromisoformat(str(report.get("received")))
    except ValueError as exc:
        raise MeasureError("read the hub's relay report", f"`received` is not an ISO time: {exc}") from exc


def _down(room: str, text: str, action: str, evidence: tuple[str, ...]) -> Row:
    value = f"room {room} NOT connected to Telegram: {text}"
    return Row(f"{ROW_PREFIX}{room}", SECTION, Status.FAIL, value[:VALUE_CHARS], TARGET, evidence, action=action)


def _service_hint(ctx: Context, hub: str, room: str) -> str:
    """How to start the relay again: kick its launchd service when its plist is on this host, else install it."""
    label = SERVICE_LABEL.format(room=room)
    if (ctx.home / "Library" / "LaunchAgents" / f"{label}.plist").is_file():
        return f"`launchctl kickstart -k gui/$(id -u)/{label}`, then read its log for why it stopped"
    return f"restart the room's relay where it runs ({INSTALL.format(room=room, hub=hub)})"


def _who(bot: str, report: Json, now: datetime) -> str:
    return (f"relay {bot} on {report.get('host')} (pid {report.get('pid')}) last reported "
            f"{int(age(report, now).total_seconds() // 60)} min ago")


def grade(ctx: Context, hub: str, room: str, url: str, relays: dict[str, Json]) -> Row:
    """The row of one room from the relay reports its hub holds."""
    if not relays:
        return _down(room, f"no relay of the room ever reported to the hub {hub}",
                     f"{INSTALL.format(room=room, hub=hub)}; {ELSEWHERE}", (url,))
    chats = {bot: report for bot, report in sorted(relays.items()) if has_chat(report)}
    if not chats:
        return _down(room, f"its relay report ({', '.join(sorted(relays))}) names no Telegram chat (group_id)",
                     INSTALL.format(room=room, hub=hub), (url,))
    fresh = [bot for bot, report in chats.items() if age(report, ctx.now) <= STALE]
    if not fresh:
        newest = min(chats, key=lambda bot: age(chats[bot], ctx.now))
        return _down(room, f"{_who(newest, chats[newest], ctx.now)} (hub {hub}): the relay is gone or cannot reach "
                     "its hub", _service_hint(ctx, hub, room), (url,))
    text = (f"{'; '.join(_who(bot, chats[bot], ctx.now) for bot in fresh)} (hub {hub}); its polling health is "
            f"room_inbound/{room}")
    return Row(f"{ROW_PREFIX}{room}", SECTION, Status.PASS, text[:VALUE_CHARS], TARGET, (url,))


def _hub_row(ctx: Context, hub: str, room: str) -> Row:
    try:
        url, relays = relay_reports(hub, room)
    except (reads.HubUnreachable, reads.HubRefused) as exc:
        return hub_unknown(f"{ROW_PREFIX}{room}", TARGET, hub, reads.room_url(hub, room, "relays"), exc)
    return grade(ctx, hub, room, url, relays)


def _room_row(ctx: Context, hub: str, room: str, mode: str) -> Row:
    if mode == "elsewhere":
        return Row(f"{ROW_PREFIX}{room}", SECTION, Status.NA, f"room {room} declares `telegram: elsewhere`: another "
                   "host runs its relay and grades it", "no target")
    if mode == "none":
        return Row(f"{ROW_PREFIX}{room}", SECTION, Status.NA, f"room {room} declares `telegram: none`: a "
                   "Telegram-less room", "no target")
    return _hub_row(ctx, hub, room)


def collect(ctx: Context) -> list[Row]:
    rooms = sorted({(item.hub, item.room, item.telegram) for item in ctx.board.room_listeners})
    if not rooms:
        return [Row(NONE_ROW, SECTION, Status.NA, "no room declared (check_platform.room_listeners)", "no target")]
    return [row for hub, room, mode in rooms
            for row in guarded(f"{ROW_PREFIX}{room}", SECTION, TARGET, partial(_room_row, ctx, hub, room, mode))]
