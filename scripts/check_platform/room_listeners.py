"""``host`` rows ``room_listener/<room>/<member>``: is each agent-room listener this repository declares up?

OPERATOR ORDER 2026-12-07 ~11:05 Paris, verbatim: "why these fucking listeners are getting down? Add then in your
check-platform", then "and for each repos their own listeners in their own check-platform". A session answers a room
through a ``channel`` member and a listener: a background ``hstack room wait <room> --for <member>`` loop re-armed
after each message, since 2026-12-07 one ``hstack room listen`` that keeps running. On 12-07 one loop stayed down
about 20 minutes and two operator messages sat unseen while no row said so.

One row per ``check_platform.room_listeners`` entry, read-only (it never posts, re-arms or restarts anything):

- FAIL when no live process runs ``hstack room listen <room> ... --for <member>`` (or the older ``room wait``;
  matched word by word, :func:`check_platform.room_listener_reads.is_listener`);
- for a detached listener (``room listen --detach``) whose recorded pid is dead, the value says for how long and what
  the room hub's watchdog does (restarts it, stopped on purpose, gave up past 3 restarts an hour, no recorded command
  line: :mod:`check_platform.room_listener_watchdog`), also while a session's ``room listen`` still follows its inbox
  (that live process is not the dead listener); WARN instead of FAIL for its first 5 min dead while the hub will
  restart it (FAIL still while an operator answer is overdue), with an action that names the automatic restart and
  its ETA instead of a manual re-arm (a second listener beside the one the hub restarts), so only a listener still
  dead past 5 min asks for a re-arm (hstack#6266); the restarts and give-ups are read from the hub's members answer
  (``host_duties``: the hub's own under ``host_duties`` ``local``, the Mac's host agent's report under ``remote``,
  row 4c of docs/plans/room-hub-on-vps.md), and with none fresh no restart is promised;
- WARN while the hub reports an open stale-inbox episode for the member (an unread inbox line and no ``room inbox``
  reader past the room's ``reader_stale_after``, the one wake notice posted), naming since when;
- FAIL when the listener's heartbeat (``~/.hstack/agent-room/<room>/listen-<member>.beat``, written by
  ``hstack room listen`` at least every 30 s) is missing, older than 2 min, or names a dead pid, saying which
  (operator, 2026-12-07 ~17:11 Paris, QTP room #807: *"I want no more failing"*; a listener whose CLI build was
  deleted looped on "No such file or directory" for 1 h 20 while its process still matched): so "no listener" reads
  apart from "slow answer";
- FAIL when an operator message to the member or to no one has had no answer from a member for longer than the
  room's ``answer_deadline`` (``off``: only the process test applies), naming each message and its age (what counts
  as an answer: :func:`check_platform.room_listener_reads.unanswered`);
- for a member the room runner drives (any driver but ``channel``, e.g. ``claude-cli``: ``hstack room run-drivers``
  runs one turn per message addressed to it, and it must run no listener of its own): PASS on the heartbeat the
  runner writes for it (``driver: run-drivers``), FAIL when there is none, or it is older than 2 min, or its pid is
  dead, exactly like a listener (reported by LVM, #376, 2026-12-07: every driven member read "no heartbeat"); FAIL
  also while the heartbeat carries a ``fault``: the member's last request failed (the kill-switch, a refused worktree
  claim, a budget gate), which the runner no longer posts to the room (QTP room #889-#919, 2026-12-08), naming the
  message, its age and the cause, until the member answers a later request; and, while the heartbeat carries
  ``pending`` (requests refused for a transient cause that the runner keeps retrying, a disk floor or a killed
  worker: ``hstack.agent_room.runner_retry``), WARN once the oldest has waited over 10 min and FAIL over 2 h, naming
  its id, cause and start;
- for a member whose config carries a ``typing`` entry now (the hub types its operator messages into its terminal tab,
  ``hstack.agent_room.term_typing``): WARN ``typing failed: <reason>`` while the hub's members answer reports a kept
  typing failure (a shell in the tab, macOS Automation consent missing, no Terminal tab on the tty, the tty gone),
  with the failure's action, until a later message is typed; WARN too when the hub reports no typing state at all;
- FAIL when the hub has no such room, or the member is not a member of it: the declaration is wrong;
- UNKNOWN when the hub does not answer, naming its URL and the fix: an unreachable hub is never green; FAIL instead
  when the local evidence already fails (no listener process, a missing, stale or dead-pid heartbeat), naming both.

No entry declared: one NA row.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from check_platform import room_listener_reads as reads
from check_platform import room_listener_watchdog as watchdog
from check_platform.context import Context, guarded
from check_platform.room_listener_config import RoomListener
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "host"
NONE_ROW = "room_listener"
ROW_PREFIX = "room_listener/"
TARGET = ("a live `hstack room listen <room> --for <member>` process with a heartbeat under 2 min and a live pid (a "
          "member the room runner drives: a run-drivers heartbeat under 2 min with a live pid), and no operator "
          "message to the member or to no one unanswered past the room's answer_deadline")
CONFIG_FIX = "fix `check_platform.room_listeners` in .hstack.yaml (then `hstack sync`)"


@dataclass(frozen=True)
class RoomState:
    """What the hub says about one room: its members by name and driver, its answer deadline, its messages."""

    drivers: dict[str, str]
    deadline: timedelta | None
    messages: list[reads.Json]
    # Per member whose config carries `typing` NOW, the failure THE HUB keeps for it (None: none), read from the
    # hub's members answer, never from this host's disk: the hub may be remote (review of #6030 round 3).
    typing: dict[str, reads.Json | None] = field(default_factory=dict)
    # Per member, its listener watchdog and reader-wake state as the hub serves it (`host_duties`, row 4c of
    # docs/plans/room-hub-on-vps.md): the hub's own under host_duties local, the reporting Mac's under remote.
    duties: dict[str, reads.Json] = field(default_factory=dict)


#: One room's reads of this board run, or why they failed: a hub that is down is asked once per room, not per row.
RoomRead = RoomState | reads.HubUnreachable | reads.HubRefused | MeasureError
Rooms = dict[tuple[str, str], RoomRead]


def _objects(payload: reads.Json, key: str, url: str) -> list[reads.Json]:
    value = payload.get(key)
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise MeasureError(f"GET {url}", f"expected {key!r} as a list of objects; check the hub version")
    return value


def read_room(hub: str, room: str) -> RoomState:
    """The reads a room's rows share (no messages at deadline ``off``); the hub's refusals and silences propagate."""
    members_url, settings_url = reads.room_url(hub, room, "members"), reads.room_url(hub, room, "settings")
    messages_url = reads.room_url(hub, room, "messages?after=0&wait=0")
    members = _objects(reads.hub_get(members_url), "members", members_url)
    drivers = {str(m.get("name")): str(m.get("driver")) for m in members}
    typing = {str(m.get("name")): _typing_failure(m, members_url) for m in members if "typing" in _config(m)}
    duties = {str(m.get("name")): watchdog.duties_of(m, members_url) for m in members}
    settings = reads.hub_get(settings_url).get("settings")
    if not isinstance(settings, dict):
        raise MeasureError(f"GET {settings_url}", "expected 'settings' as an object; check the hub version")
    deadline = reads.deadline_of(settings)
    messages = [] if deadline is None else _objects(reads.hub_get(messages_url), "messages", messages_url)
    return RoomState(drivers, deadline, messages, typing, duties)


def shared_room(item: RoomListener, rooms: Rooms) -> RoomState:
    """The room of ``item``, read at most once per ``rooms``; a read that failed raises the same error again."""
    key = (item.hub, item.room)
    if key not in rooms:
        try:
            rooms[key] = read_room(item.hub, item.room)
        except (reads.HubUnreachable, reads.HubRefused, MeasureError) as exc:
            rooms[key] = exc
    found = rooms[key]
    if isinstance(found, RoomState):
        return found
    raise found


# `hstack.agent_room.typing_report.TYPING_FAILURE`: the board runs without the hstack package on its path.
TYPING_FAILURE = "typing_failure"


def _typing_failure(member: reads.Json, url: str) -> reads.Json | None:
    """The kept typing failure the hub reports for a typing member; a hub that reports none at all is older than
    the typing bridge, which is itself a WARN (never a local substitute)."""
    if TYPING_FAILURE not in member:
        return {"reason": "the hub reports no typing state (a hub older than hstack#6030)",
                "action": "restart the room hub on the current hstack so it reports typing failures"}
    failure = member[TYPING_FAILURE]
    if failure is not None and not (isinstance(failure, dict) and isinstance(failure.get("reason"), str)
                                    and isinstance(failure.get("action"), str)):
        raise MeasureError(f"GET {url}", f"expected {TYPING_FAILURE} with reason and action, or null: {failure!r}")
    return failure


def _config(member: reads.Json) -> reads.Json:
    config = member.get("config", {})
    return config if isinstance(config, dict) else {}


def _row_id(item: RoomListener) -> str:
    return f"{ROW_PREFIX}{item.room}/{item.member}"


def _wrong_declaration(item: RoomListener, value: str) -> Row:
    return Row(_row_id(item), SECTION, Status.FAIL, value[:VALUE_CHARS], TARGET, (item.hub,),
               action=f"{CONFIG_FIX}: declare only a room and member the hub has, or add the member to the room "
                      f"(`hstack room members {item.room} --add {item.member} --driver channel`)")


def _ages(late: list[tuple[int, timedelta]]) -> str:
    return ", ".join(f"#{number} ({int(age.total_seconds() // 60)} min)" for number, age in late)


def _listener(item: RoomListener, argvs: list[list[str]], ctx: Context,
              duties: reads.Json | None) -> tuple[str, str | None]:
    """``(what the row shows, the re-arm action or None)`` from the process list and the heartbeat."""
    rearm = (f"re-arm the listener: the session that owns {item.member} runs `{reads.LISTEN_COMMAND} {item.room} "
             f"--for {item.member} ...` under its streaming monitor")
    if not any(reads.is_listener(argv, item.room, item.member) for argv in argvs):
        dead = watchdog.dead_detail(item.room, item.member, ctx.now, duties)
        return f"listener DOWN{dead}: no live `hstack room listen` (or `wait`) process", rearm
    beat = reads.read_beat(item.room, item.member)
    if beat is not None and beat.get("driver") == reads.RUN_DRIVERS:
        return "listener NOT LISTENING: the heartbeat is the room runner's, no `hstack room listen` wrote it", rearm
    problem = reads.beat_problem(beat, ctx.now)
    if problem is not None:
        # A Claude session's `room listen` only follows the detached listener's inbox: its live process matches,
        # yet the dead detached pid is the listener, so its age and the hub's action still show (review of #6275).
        dead = watchdog.dead_detail(item.room, item.member, ctx.now, duties)
        if dead:
            return f"listener DOWN{dead}: {problem}; the live `room listen` is not the detached listener", rearm
        return f"listener NOT LISTENING: {problem}", rearm
    return "listener up, heartbeat fresh", None


def _whole_minute_after(instant: datetime) -> datetime:
    """``instant`` rounded UP to the minute ``ctx.when`` shows, so a deadline is never shown before it passes."""
    minute = instant.replace(second=0, microsecond=0)
    return minute if minute == instant else minute + timedelta(minutes=1)


def _restart_wait(item: RoomListener, ctx: Context, duties: reads.Json | None) -> str | None:
    """The action while the room hub or a host agent will restart the member's dead detached listener (its first 5
    min dead): wait for that automatic restart, by its ETA, and start no second listener by hand; ``None`` outside
    that grace."""
    grace = watchdog.grace_end(item.room, item.member, ctx.now, duties)
    if grace is None:
        return None
    pid, until, who = grace
    return (f"wait for {who}'s automatic restart of detached pid {pid} at its next sweep (ETA "
            f"{ctx.when(ctx.now + watchdog.SWEEP)}); start no second listener; re-arm by hand only if "
            f"the row still shows it dead after {ctx.when(_whole_minute_after(until))}")


def _driven(item: RoomListener, driver: str, ctx: Context) -> tuple[str, str | None]:
    """``(what the row shows, the restart action or None)`` for a member the room runner drives, from the heartbeat
    ``hstack room run-drivers`` writes for it; its pid is the runner's, so no listener process is looked for."""
    restart = (f"restart the room runner service of {item.room} on {item.hub}, the one `hstack room up --room "
               f"{item.room}` lists (`launchctl kickstart -k gui/$UID/<runner label>`), so it keeps its configured "
               "hub, token file and working directory; it writes the heartbeat of every member it drives")
    beat = reads.read_beat(item.room, item.member)
    if beat is None or beat.get("driver") != reads.RUN_DRIVERS:
        return (f"NOT DRIVEN: {item.member} is a {driver!r} member and no `hstack room run-drivers` heartbeat names "
                "it", restart)
    if reads.beat_hub(beat) != item.hub.rstrip("/"):
        return (f"NOT DRIVEN on {item.hub}: the run-drivers heartbeat is for hub {reads.beat_hub(beat)}", restart)
    problem = reads.beat_problem(beat, ctx.now)
    if problem is not None:
        return f"run-drivers NOT DRIVING: {problem}", restart
    fault = _fault(beat, ctx)
    if fault is not None:
        return (f"run-drivers member FAILED {fault}", "fix the cause named (the runner log holds the whole text); the "
                "row clears when the member answers its next request")
    return f"driven by run-drivers (pid {beat['pid']}), heartbeat fresh", None


def _fault(beat: reads.Json, ctx: Context) -> str | None:
    """The failure the runner left on a driven member's heartbeat (``#<id>, <age> ago: <cause>``), or ``None``."""
    fault = beat.get("fault")
    if fault is None:
        return None
    at = fault.get("at") if isinstance(fault, dict) else None
    message, cause = (fault.get("message"), fault.get("cause")) if isinstance(fault, dict) else (None, None)
    if not isinstance(at, str) or not isinstance(message, int) or not isinstance(cause, str):
        raise MeasureError("read <room>/listen-<member>.beat", f"expected a fault with at, message, cause: {fault!r}")
    minutes = max(0, int((ctx.now - datetime.fromisoformat(at)).total_seconds() // 60))
    return f"#{message}, {minutes} min ago: {cause}"


PENDING_WARN, PENDING_FAIL = timedelta(minutes=10), timedelta(hours=2)


def _pending(item: RoomListener, ctx: Context) -> tuple[str, Status] | None:
    """What the runner keeps retrying (``pending`` on the heartbeat): WARN past 10 min, FAIL past 2 h, else ``None``."""
    beat = reads.read_beat(item.room, item.member)
    pending = None if beat is None else beat.get("pending")
    if pending is None:
        return None
    since = pending.get("since") if isinstance(pending, dict) else None
    if not isinstance(pending, dict) or not isinstance(since, str) or not {"count", "oldest", "cause"} <= set(pending):
        raise MeasureError("read <room>/listen-<member>.beat", f"expected pending with count, oldest, cause, since: "
                                                              f"{pending!r}")
    age = ctx.now - datetime.fromisoformat(since)
    if age <= PENDING_WARN:
        return None
    minutes = int(age.total_seconds() // 60)
    text = (f"{pending['count']} request(s) pending, oldest #{pending['oldest']} refused {minutes} min ago: "
            f"{pending['cause']}")
    return text, Status.FAIL if age > PENDING_FAIL else Status.WARN


def _notes(item: RoomListener, state: RoomState, ctx: Context) -> list[tuple[str, str]]:
    """The WARN findings the hub reports for the member, each ``(what the row shows, its action)``: its kept typing
    failure, and its open stale-inbox episode (an unread inbox line and no ``room inbox`` reader, row 4c)."""
    notes: list[tuple[str, str]] = []
    typing = state.typing.get(item.member)
    if typing is not None:
        notes.append((f"typing failed: {typing['reason']}", str(typing["action"])))
    duties = state.duties.get(item.member)
    since = watchdog.wake_since(duties)
    # A hub older than row 4c has no reader-wake state at all: nothing to warn about, unlike an unreadable file.
    error = None if duties is None or duties.get("error") == watchdog.TOO_OLD else duties.get("error")
    stale = None if since is None or error else watchdog.unknown(duties, ctx.now)
    if error or stale:
        # An unreadable state never passes clean, and a stale episode is never shown as current (hstack#6491).
        notes.append((f"reader-wake state unavailable: {error or stale}",
                      "check the hub's and the host agent's duty reports before restarting the reader"))
    elif since is not None:
        notes.append((f"no `room inbox` reader: an inbox line unread since {ctx.when(since)}",
                      f"restart {item.member}'s `room inbox` reader (its session's Monitor); the row clears once "
                      "the line is read"))
    return notes


def grade(item: RoomListener, state: RoomState, argvs: Callable[[], list[list[str]]], ctx: Context) -> Row:
    """The row for one listener from the room's state, the host's process list and the listener's heartbeat (for a
    member the room runner drives, the runner's heartbeat only, and the process list is never read: a failed
    listing leaves a driven row graded)."""
    driver = state.drivers.get(item.member)
    if driver is None:
        return _wrong_declaration(item, f"{item.member} is not a member of room {item.room} on {item.hub}")
    duties = state.duties.get(item.member)
    listener, rearm = _listener(item, argvs(), ctx, duties) if driver == "channel" else _driven(item, driver, ctx)
    late = [] if state.deadline is None else reads.unanswered(state.messages, item.member, ctx.now, state.deadline)
    deadline = "off" if state.deadline is None else f"{int(state.deadline.total_seconds() // 60)} min"
    # A detached listener the room hub (or the Mac's host agent) restarts by itself WARNs for its first 5 min dead
    # (FAIL still while an answer is overdue), its action the wait for that restart, never a manual re-arm, then
    # FAILs asking for one (hstack#6266; DECIDED Option 1 on #6317).
    restarting = _restart_wait(item, ctx, duties) if rearm is not None and driver == "channel" else None
    seen, actions = [listener, f"answer_deadline {deadline}"], [] if rearm is None else [restarting or rearm]
    waiting = None if driver == "channel" or rearm is not None else _pending(item, ctx)
    if waiting is not None:
        seen.append(waiting[0])
        actions.append("clear the cause named (the runner retries on its own and posts the operator one notice)")
    notes = _notes(item, state, ctx)
    for text, action in notes:
        seen.append(text)
        actions.append(action)
    if late:
        seen.append(f"operator message(s) unanswered past the deadline: {_ages(late)}")
        actions.append(f"answer {', '.join(f'#{number}' for number, _ in late)} in {item.room}")
    status = Status.FAIL if rearm is not None or late else (Status.PASS if waiting is None else waiting[1])
    status = Status.WARN if restarting is not None and not late else status
    status = Status.WARN if status == Status.PASS and notes else status
    evidence = (" ".join(reads.PS_ARGV), str(reads.ROOM_ROOT / item.room / f"listen-{item.member}.beat"),
                reads.room_url(item.hub, item.room, "messages"))
    return Row(_row_id(item), SECTION, status, "; ".join(seen)[:VALUE_CHARS], TARGET, evidence,
               action=("; meanwhile, " if restarting is not None else "; then ").join(actions))


def _hub_unknown(item: RoomListener, detail: str) -> Row:
    return Row(_row_id(item), SECTION, Status.UNKNOWN, f"hub {item.hub} did not answer: {detail}"[:VALUE_CHARS],
               TARGET, (item.hub,), action=f"start the room hub on {item.hub} (`hstack room serve`, or its service) "
                                           f"or correct the entry's `hub` ({CONFIG_FIX}), then rerun")


def _hub_down(item: RoomListener, detail: str, argvs: Callable[[], list[list[str]]], ctx: Context) -> Row:
    """The hub did not answer: UNKNOWN while the local evidence is healthy, FAIL naming both when it already fails.
    Without the hub the member's driver is unknown, so a run-drivers heartbeat grades it as driven."""
    hub = _hub_unknown(item, detail)
    try:
        beat = reads.read_beat(item.room, item.member)
        driven = (beat is not None and beat.get("driver") == reads.RUN_DRIVERS
                  and reads.beat_hub(beat) == item.hub.rstrip("/"))  # another hub's runner beat is no evidence here
        local, fix = _driven(item, reads.RUN_DRIVERS, ctx) if driven else _listener(item, argvs(), ctx, None)
    except reads.HublessBeat as exc:
        return _hubless(item, exc, hub)
    except MeasureError as exc:  # the local check failed too: UNKNOWN, naming both causes and both actions
        value = f"{hub.value}; the local check `{exc.command}` failed too: {exc.detail}"
        return Row(_row_id(item), SECTION, Status.UNKNOWN, value[:VALUE_CHARS], TARGET, (item.hub, exc.command),
                   action=f"{hub.action}; and rerun `{exc.command}`, fixing what it reports")
    if fix is None:
        return hub
    return Row(_row_id(item), SECTION, Status.FAIL, f"{local}; {hub.value}"[:VALUE_CHARS], TARGET,
               (" ".join(reads.PS_ARGV), str(reads.ROOM_ROOT / item.room / f"listen-{item.member}.beat"), item.hub),
               action=f"{hub.action}; then {fix}")


HUBLESS_ACTION = "restart the room runner (heartbeat written before the hub field)"


def _hubless(item: RoomListener, exc: reads.HublessBeat, outage: Row | None = None) -> Row:
    """UNKNOWN: an old runner's beat proves no hub (DECIDED on #5975, option A); ``outage``: a down hub's row, kept."""
    value = f"{exc}; the hub it drives on is unknown" + (f"; {outage.value}" if outage else "")
    evidence = (str(reads.ROOM_ROOT / item.room / f"listen-{item.member}.beat"), *(outage.evidence if outage else ()))
    action = f"{HUBLESS_ACTION}: the room runner service of {item.room} on {item.hub}"
    return Row(_row_id(item), SECTION, Status.UNKNOWN, value[:VALUE_CHARS], TARGET, evidence,
               action=action + (f"; and {outage.action}" if outage else ""))


def _row(ctx: Context, item: RoomListener, rooms: Rooms,
         argvs: Callable[[], list[list[str]]]) -> Row:
    try:
        return _graded_row(ctx, item, rooms, argvs)
    except reads.HublessBeat as exc:
        return _hubless(item, exc)


def _graded_row(ctx: Context, item: RoomListener, rooms: Rooms,
                argvs: Callable[[], list[list[str]]]) -> Row:
    try:
        state = shared_room(item, rooms)
    except reads.HubUnreachable as exc:
        return _hub_down(item, str(exc), argvs, ctx)
    except reads.HubRefused as exc:
        if exc.status == 404:
            return _wrong_declaration(item, f"the hub at {item.hub} has no room {item.room}: {exc}")
        raise MeasureError(f"GET {item.hub}", str(exc)) from exc
    return grade(item, state, argvs, ctx)


def collect(ctx: Context, shared: Rooms | None = None) -> list[Row]:
    """The rows; ``shared`` is the hub reads this board run keeps for the rows that grade the same rooms."""
    if not ctx.board.room_listeners:
        return [Row(NONE_ROW, SECTION, Status.NA, "no room listener declared (check_platform.room_listeners)",
                    "no target")]
    rooms: Rooms = {} if shared is None else shared
    listing: list[list[list[str]]] = []

    def argvs() -> list[list[str]]:
        if not listing:
            listing.append(reads.process_argvs())
        return listing[0]

    return [row for item in ctx.board.room_listeners
            for row in guarded(_row_id(item), SECTION, TARGET, lambda item=item: _row(ctx, item, rooms, argvs))]
