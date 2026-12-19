"""The listener watchdog and reader wakes, as the ``room_listener/<room>/<member>`` rows read them (hstack#6266, row 4c
of docs/plans/room-hub-on-vps.md).

Whoever runs the host duties restarts a dead detached listener (``hstack.agent_room.listener_watchdog``): one whose
pid is recorded in ``<room>/listen-<member>.pid`` with its command line in ``listen-<member>.argv``, never one stopped
on purpose (``listen-<member>.stopped``), at most 3 times an hour. That is the room hub under ``host_duties``
``local``, and the host agent of the Mac under ``remote``. The pid, argv and stop files are this Mac's and are read
here; the restarts, give-ups and open stale-inbox episodes are read from the hub's members answer (each member's
``host_duties``, ``hstack.agent_room.duty_report``), never from a file of this Mac, so a remote hub's rows grade the
state the Mac running the duties reported. This module runs without the hstack package:

- :func:`duties_of` checks a member's ``host_duties``; a hub that reports none is older than row 4c;
- :func:`dead_detail` says how long the recorded listener has been dead (the age of its last heartbeat, which it
  wrote at least every 30 s while alive) and what the duties' runner does about it; with no fresh state from the
  hub (none reported, an unreadable one, a report older than :data:`STALE`), it says so and promises no restart;
- :func:`grace_end` names, for the first :data:`GRACE` of a death that runner will restart, the dead pid, when that
  grace ends and who restarts it: the row WARNs then, telling the operator to wait for the restart (the duties sweep
  every :data:`SWEEP`), and FAILs past it, so a listener brought back within a sweep never reads as a failure;
- :func:`wake_since` gives the start of the member's open stale-inbox episode: an unread inbox line with no
  ``room inbox`` reader, past which the duties posted their one wake notice.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from check_platform import room_listener_reads as reads
from check_platform.rows import MeasureError

GRACE = timedelta(minutes=5)
SWEEP = timedelta(seconds=30)  # `hstack.agent_room.hub.SWEEP_S`, `host_agent.SWEEP_S`: the watchdog runs every sweep
STALE = timedelta(minutes=2)  # four missed sweeps: a host agent that stopped reporting no longer vouches for a restart
DUTIES = "host_duties"  # `hstack.agent_room.duty_report.HOST_DUTIES`
HUB_BY = "hub"
STOPPED = "stopped on purpose (`room listen --stop`), the room hub does not restart it"
TOO_OLD = "the hub reports no listener watchdog state (a hub older than room-hub-on-vps row 4c)"


def duties_of(member: reads.Json, url: str) -> reads.Json:
    """The member's ``host_duties`` from the hub's members answer; one with an ``error`` when the hub has none."""
    if DUTIES not in member:
        return {"by": None, "reported": None, "watchdog": None, "wake_since": None, "error": TOO_OLD}
    duties = member[DUTIES]
    if not isinstance(duties, dict) or not {"by", "reported", "watchdog", "wake_since", "error"} <= set(duties):
        raise MeasureError(f"GET {url}", f"expected {DUTIES} with by, reported, watchdog, wake_since, error: "
                                         f"{str(duties)[:200]}")
    return duties


def _who(duties: reads.Json) -> str:
    return "the room hub" if duties.get("by") == HUB_BY else f"the host agent on {duties.get('by')}"


def unknown(duties: reads.Json | None, now: datetime) -> str | None:
    """Why the hub's duty state vouches for nothing now, or ``None`` when it is fresh."""
    if duties is None:
        return "the hub did not answer, so whether anything restarts it is unknown"
    if duties.get("error"):
        return f"the watchdog state is unknown: {duties['error']}"
    if duties.get("by") is None:
        return "no host agent has reported this room's watchdog state (the hub runs host_duties remote)"
    reported = duties.get("reported")
    if isinstance(reported, str) and now - datetime.fromisoformat(reported) > STALE:
        minutes = int((now - datetime.fromisoformat(reported)).total_seconds() // 60)
        return f"{_who(duties)} last reported its watchdog state {minutes} min ago"
    return None


def _room_file(room: str, name: str) -> Path:
    return reads.ROOM_ROOT / room / name


def _recorded_pid(room: str, member: str) -> int | None:
    path = _room_file(room, f"listen-{member}.pid")
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc
    if not text.isdigit():
        raise MeasureError(f"read {path}", f"expected a process id, found {text[:40]!r}")
    return int(text)


def _dead_for(room: str, member: str, pid: int, now: datetime) -> timedelta | None:
    """How long ``pid`` has been dead: the age of its own last heartbeat; ``None`` without one naming it."""
    beat = reads.read_beat(room, member)
    if beat is None or beat.get("pid") != pid or not isinstance(beat.get("at"), str):
        return None
    return max(timedelta(0), now - datetime.fromisoformat(str(beat["at"])))


def _dead(room: str, member: str) -> int | None:
    pid = _recorded_pid(room, member)
    return None if pid is None or reads.pid_alive(pid) else pid


def _watchdog_does(room: str, member: str, pid: int, duties: reads.Json | None,
                   now: datetime) -> tuple[str, str | None]:
    """``(what is done about the dead listener, who restarts it at the next sweep or None)``."""
    if _room_file(room, f"listen-{member}.stopped").exists():
        return STOPPED, None
    if not _room_file(room, f"listen-{member}.argv").exists():
        return "no recorded command line, the room hub cannot restart it", None
    why = unknown(duties, now)
    if why is not None or duties is None:
        return f"{why}; no automatic restart is assured", None
    watchdog = duties.get("watchdog")
    if isinstance(watchdog, dict) and watchdog.get("gave_up") == pid:
        return f"{_who(duties)} stopped restarting it (3 restarts within the hour)", None
    return f"{_who(duties)} restarts it at its next sweep", _who(duties)


def dead_detail(room: str, member: str, now: datetime, duties: reads.Json | None) -> str:
    """`` (detached pid N dead for M min; <what is done about it>)``, `` (stopped on purpose ...)`` after a completed
    ``room listen --stop`` (which removed the pid file), or ``""`` with no dead recorded listener."""
    if _room_file(room, f"listen-{member}.stopped").exists() and _recorded_pid(room, member) is None:
        return f" ({STOPPED})"
    pid = _dead(room, member)
    if pid is None:
        return ""
    age = _dead_for(room, member, pid, now)
    since = "" if age is None else f" for {int(age.total_seconds() // 60)} min"
    return f" (detached pid {pid} dead{since}; {_watchdog_does(room, member, pid, duties, now)[0]})"


def grace_end(room: str, member: str, now: datetime, duties: reads.Json | None) -> tuple[int, datetime, str] | None:
    """``(dead pid, end of its grace, who restarts it)`` while the member's recorded detached listener died under
    :data:`GRACE` ago and the duties' runner will restart it, else ``None``."""
    pid = _dead(room, member)
    who = None if pid is None else _watchdog_does(room, member, pid, duties, now)[1]
    if pid is None or who is None:
        return None
    age = _dead_for(room, member, pid, now)
    return None if age is None or age > GRACE else (pid, now - age + GRACE, who)


def wake_since(duties: reads.Json | None) -> datetime | None:
    """The start of the member's open stale-inbox episode the hub reports, or ``None``."""
    since = None if duties is None else duties.get("wake_since")
    if since is None:
        return None
    if not isinstance(since, str):
        raise MeasureError("GET <hub>/rooms/<room>/members", f"expected wake_since as an ISO time: {since!r}")
    return datetime.fromisoformat(since)
