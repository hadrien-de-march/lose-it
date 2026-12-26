#!/usr/bin/env python3
"""One waiting line per machine for the reservation slots of ``gated-pytest.sh --remote`` (``agent_pytest_slots``).

Ported from the reference consumer's ``pytest_offload_line.py`` (qtp-reference-2026-12/n9). Measured there on
2026-12-22: 27 to 30 waiting requests of one machine each polled GitHub and together used about 1.7 of its 16 CPUs.

Each request puts a ticket file in a local folder. Only the request whose TURN it is reads the slots, proves releases
and creates a tag; the others look at the folder every LOOK_SECONDS: no subprocess, no GitHub call.

- Order: first come, first served, in two classes: a request a push waits for goes before an ordinary one, also before
  one that is first and pausing between two passes.
- A turn is one pass: the first in line holds ``turn.lock`` (flock, which the kernel frees when its holder dies) while
  it works, gives it up for the pause after a pass that found no slot, then takes its turn again.
- A ticket counts while its process lives, pid AND start time (``agent_pytest_process``), and its wait can still run:
  one older than WAIT_LIMIT_SECONDS belongs to a process that is stopped or hung. A turn held that long is said, and
  the request that finds it polls by itself.
- A request joins the repository's queue on GitHub (``agent_pytest_queue``) at its first turn, so between machines the
  order is that of those joins. At its turn a request stands for its machine: a GitHub entry of another request of this
  line is not ahead of it, and one whose request ended or gave up is deleted (``Lane.machine``).
- A request that ends with no slot in time leaves its ticket, marked ``left``: it holds nobody up, and the next request
  for the same commit and files takes its place back within RANK_KEPT_SECONDS.
- A request whose wait ends before its first turn, or before its turn comes back after a pause, names the holders the
  line's last whole pass read during its wait.
- A folder that cannot be used (no permission, a full disk, an unreadable ticket) is said on one line, and the request
  polls by itself, as before the line existed. The atomic create on GitHub still decides, between machines too.

Guard tests: tests/test_agent_pytest_line.py
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from agent_pytest_github import push_lock_path, say
from agent_pytest_process import process_start
from agent_pytest_queue import QUEUE_STALE_SECONDS, Pass, Wait
from agent_pytest_slots import DISPATCH_CUTOFF_SECONDS, NOBODY, Lane, Machine, NoSlotInTime, iso

#: The line's folder, one subfolder per GitHub repository; ``off`` makes every request wait by itself.
LINE_DIR_VAR = "HSTACK_AGENT_PYTEST_LINE_DIR"
LINE_OFF = "off"
LINE_FOLDER = "agent-pytest-line"
#: UNVALIDATED (donor): a waiting request looks at the folder this often.
LOOK_SECONDS = 3.0
#: UNVALIDATED (donor): how long a request that ended with no slot keeps its place for the next try of the same work.
RANK_KEPT_SECONDS = 600.0
#: No wait runs longer, so neither does a turn: the slot wait, and what the queue on GitHub allows beside it.
WAIT_LIMIT_SECONDS = QUEUE_STALE_SECONDS
#: The ticket of an ended process stays this long, so a pass can delete its queue entry; past it that entry is stale.
ENDED_KEPT_SECONDS = DISPATCH_CUTOFF_SECONDS + QUEUE_STALE_SECONDS
TICKET_PREFIX = "ticket-"
TICKET_SUFFIX = ".json"
LOCK_NAME = "turn.lock"
WHOLE_PASS_NAME = "last-whole-pass.json"
#: What an unusable folder raises: no permission, a full disk, a file that is not what this module writes.
UNUSABLE = (OSError, ValueError, KeyError, TypeError, AttributeError)


@dataclass(frozen=True)
class Ticket:
    """One request in the line. ``joined`` orders it (wall clock; an earlier try's when it took that place back),
    ``entered`` is when this try began, ``work`` names its commit and files, ``left`` is when it gave up with no slot,
    None while it waits."""

    request: str
    prepush: bool
    joined: float
    entered: float
    pid: int
    start: str
    work: str
    left: float | None = None

    @property
    def rank(self) -> tuple[bool, float, str]:
        return not self.prepush, self.joined, self.request

    def waits(self, now: float) -> bool:
        """Whether its own process still waits: the same pid with another start time is another process."""
        return self.left is None and now - self.entered <= WAIT_LIMIT_SECONDS and process_start(self.pid) == self.start


def work_key(sha: str, files: Sequence[str]) -> str:
    return hashlib.sha256(json.dumps([sha, sorted(files)]).encode()).hexdigest()


def write_json(path: Path, body: object) -> None:
    """Replace ``path`` in one step, so no reader ever sees half a file."""
    partial = path.with_name(f".{path.name}.{os.getpid()}")
    partial.write_text(json.dumps(body), encoding="utf-8")
    partial.replace(path)


def read_ticket(path: Path) -> Ticket | None:
    """The ticket in ``path``, None when it was removed meanwhile; raises ValueError naming a file that is not one."""
    try:
        ticket = Ticket(**json.loads(path.read_text(encoding="utf-8")))
        kinds = [type(value) for value in (ticket.request, ticket.prepush, ticket.pid, ticket.start, ticket.work)]
        if kinds != [str, bool, int, str, str]:
            raise TypeError(f"fields of types {[kind.__name__ for kind in kinds]}")
        left = None if ticket.left is None else float(ticket.left)
        return replace(ticket, joined=float(ticket.joined), entered=float(ticket.entered), left=left)
    except FileNotFoundError:  # its request left between the listing and this read
        return None
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{path} is not a ticket of this line ({exc}): delete it") from exc


@dataclass(frozen=True)
class Line:
    """The folder: its tickets, the turn's lock and the last whole pass that found no slot."""

    folder: Path

    def path(self, request: str) -> Path:
        return self.folder / f"{TICKET_PREFIX}{request}{TICKET_SUFFIX}"

    def write(self, ticket: Ticket) -> None:
        write_json(self.path(ticket.request), asdict(ticket))

    def remove(self, ticket: Ticket) -> bool:
        """Remove the ticket: True when this call did, False when it was gone already."""
        try:
            self.path(ticket.request).unlink()
        except FileNotFoundError:  # the answer says so
            return False
        return True

    def tickets(self) -> Iterator[Ticket]:
        for name in os.listdir(self.folder):
            if name.startswith(TICKET_PREFIX) and name.endswith(TICKET_SUFFIX):
                ticket = read_ticket(self.folder / name)
                if ticket is not None:
                    yield ticket

    def join(self, request: str, prepush: bool, work: str, now: float) -> Ticket:
        """Put a ticket in the line for this process: at the place the same work left, else at the end."""
        self.folder.mkdir(parents=True, exist_ok=True)
        pid = os.getpid()
        start = process_start(pid)
        if start is None:
            raise OSError(f"the start time of this process ({pid}) could not be read")
        ticket = Ticket(request, prepush, self._place_left(work, now), now, pid, start, work)
        self.write(ticket)
        return ticket

    def _place_left(self, work: str, now: float) -> float:
        """The oldest place ``work`` left within RANK_KEPT_SECONDS, else ``now``. Removing the ticket is what takes its
        place back, so of two tries at once only one gets it. Tickets that no longer count are removed on the way."""
        place: float | None = None
        for old in sorted(self.tickets(), key=lambda ticket: ticket.joined):
            if old.left is None:
                if now - old.entered > ENDED_KEPT_SECONDS:
                    self.remove(old)
            elif now - old.left > RANK_KEPT_SECONDS:
                self.remove(old)
            elif place is None and old.work == work and self.remove(old):
                place = old.joined
        return now if place is None else place

    def ahead(self, ticket: Ticket, now: float) -> Iterator[Ticket]:
        """The waiting requests that go before ``ticket``, read one at a time: a look stops at the first."""
        return (other for other in self.tickets() if other.rank < ticket.rank and other.waits(now))

    def machine(self, mine: str, now: float) -> Machine:
        """The other requests of this line by id: those that wait, and those that ended or gave up."""
        others = [(other.request, other.waits(now)) for other in self.tickets() if other.request != mine]
        return (frozenset(request for request, waits in others if waits),
                frozenset(request for request, waits in others if not waits))

    def lock_turn(self, now: float) -> int | None:
        """The turn's lock as an open descriptor (``unlock_turn`` gives it up), None while another request works. The
        file names its holder; raises OSError once a living one has held it longer than any wait runs."""
        descriptor = os.open(self.folder / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(descriptor, 0)
            os.write(descriptor, json.dumps([os.getpid(), process_start(os.getpid()), now]).encode())
        except BlockingIOError:  # why: another request works, which is the answer
            os.close(descriptor)
            self._refuse_stuck_holder(now)
            return None
        except OSError:
            os.close(descriptor)
            raise
        return descriptor

    def _refuse_stuck_holder(self, now: float) -> None:
        record = (self.folder / LOCK_NAME).read_text(encoding="utf-8")
        if not record:  # its holder just took it or is giving it up
            return
        pid, start, since = json.loads(record)
        if now - since > WAIT_LIMIT_SECONDS and process_start(pid) == start:
            raise OSError(f"process {pid} has held the turn since {iso(since)}, longer than any wait runs: it is "
                          "stopped or hung")

    def whole_pass(self) -> tuple[float, list[str]] | None:
        """When the line's last whole pass that found no slot ended, and the holders it read; None before one."""
        path = self.folder / WHOLE_PASS_NAME
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
            return float(body["at"]), [str(holder) for holder in body["holders"]]
        except FileNotFoundError:  # no pass was written there yet
            return None
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{path} is unreadable ({exc}): delete it") from exc


def unlock_turn(descriptor: int) -> None:
    """Give the turn up. The record goes first: a name beside a held lock is always its present holder's."""
    try:
        os.ftruncate(descriptor, 0)
    finally:
        os.close(descriptor)


def _read_since(line: Line, at: float) -> bool:
    """Whether another request of ``line`` read every slot after ``at``. A record that cannot be read is said, and the
    request then names its own pass."""
    try:
        latest = line.whole_pass()
    except UNUSABLE as exc:
        say(f"WARNING: what this machine's line read last is unknown ({type(exc).__name__}: {exc})")
        return False
    return latest is not None and latest[0] > at


class Place:
    """One request's place in the line; without a usable line, every turn is its own at once."""

    def __init__(self, line: Line | None, lane: Lane, wait: Wait) -> None:
        self.line, self.lane, self.wait = line, lane, wait
        self.ticket: Ticket | None = None
        self.lock: int | None = None
        self.entered = lane.wall()

    def join(self, request: str, prepush: bool, work: str) -> None:
        if self.line is None:
            return
        try:
            self.ticket = self.line.join(request, prepush, work, self.entered)
            ahead = len(list(self.line.ahead(self.ticket, self.entered)))
        except UNUSABLE as exc:
            self._alone(exc)
            return
        if ahead:
            say(f"request {request} waits in this machine's line for a test slot: {ahead} before it")

    def wait_turn(self) -> bool:
        """Wait until it is this request's turn, looking at the folder only; False once its wait has ended."""
        while (left := self.wait.left()) > 0:
            if self._my_turn():
                return True
            self.wait.sleep(min(LOOK_SECONDS, left))
        return False

    def pause(self, seconds: float) -> None:
        """The pause between two passes: the turn is given up, so a pre-push request may take it, then waited for. When
        it does not come back in time, or the pause used up the wait, the refusal names what the line read since, not
        this request's own old pass."""
        paused_at = self.lane.wall()
        self._unlock()
        self.wait.sleep(seconds)
        late = self.wait.left() <= 0
        if self.line is not None and (_read_since(self.line, paused_at) if late else not self.wait_turn()):
            raise NoSlotInTime(self.no_turn())

    def machine(self) -> Machine:
        try:
            if self.line is None or self.ticket is None:
                return NOBODY
            return self.line.machine(self.ticket.request, self.lane.wall())
        except UNUSABLE as exc:
            self._alone(exc)
            return NOBODY

    def note(self, look: Pass) -> None:
        """Leave a whole pass that found no slot for the requests whose wait ends before a turn of their own."""
        if self.line is None or look.held is not None or look.note or not look.slots_read:
            return
        try:
            write_json(self.line.folder / WHOLE_PASS_NAME, {"at": self.lane.wall(), "holders": look.holders})
        except UNUSABLE as exc:
            self._alone(exc)

    def no_turn(self) -> str:
        """The refusal of a request whose wait ended while it waited for its turn."""
        seen = "unread: no request of this machine read every slot during this wait"
        try:
            found = None if self.line is None else self.line.whole_pass()
            if found is not None and found[0] >= self.entered:
                seen = f"{'; '.join(found[1]) or 'none held'}, as this machine's line read them at {iso(found[0])}"
        except UNUSABLE as exc:
            self._alone(exc)
        return (f"no agent-pytest slot of {self.lane.slots} came free within the {self.wait.deadline:.0f} s slot wait "
                f"(holders: {seen}); it asked at {iso(self.entered)}, and at {iso(self.lane.wall())} its wait ended "
                "before its turn in this machine's line; not dispatched")

    def leave(self, keeps_rank: bool) -> None:
        """Leave the line and give up the turn. Never raises: it may run with a slot already held."""
        if self.line is not None and self.ticket is not None:
            try:
                if keeps_rank:
                    self.line.write(replace(self.ticket, left=self.lane.wall()))
                else:
                    self.line.remove(self.ticket)
            except UNUSABLE as exc:
                self._alone(exc)
        self._unlock()

    def _my_turn(self) -> bool:
        if self.line is None or self.ticket is None:
            return True
        try:
            now = self.lane.wall()
            if next(self.line.ahead(self.ticket, now), None) is not None:
                return False
            self.lock = self.line.lock_turn(now)
        except UNUSABLE as exc:
            self._alone(exc)
            return True
        return self.lock is not None

    def _unlock(self) -> None:
        lock, self.lock = self.lock, None
        if lock is None:
            return
        try:
            unlock_turn(lock)
        except OSError as exc:  # given up all the same: the lock went with its descriptor
            say(f"WARNING: this machine's waiting line still names this process as the turn's holder ({exc})")

    def _alone(self, exc: Exception) -> None:
        """Go on without the line, said once (``line`` is None from here on); the ticket must not hold others up."""
        line, self.line = self.line, None
        self._unlock()
        if line is None:
            return
        say(f"WARNING: this machine's waiting line {line.folder} cannot be used ({type(exc).__name__}: {exc}); this "
            "request polls GitHub by itself")
        if self.ticket is not None:
            try:
                line.remove(self.ticket)
            except OSError as failed:
                say(f"WARNING: {line.path(self.ticket.request)} could not be removed ({failed}): it counts until this "
                    "process ends")


def line_of(repo: str, wanted: bool = True) -> Line | None:
    """The line of ``repo``'s reservations on this machine: beside the scratch-push lock unless LINE_DIR_VAR names a
    folder; None when that variable (said) or ``agent_pytest.waiting_line: false`` turns it off."""
    named = os.environ.get(LINE_DIR_VAR, "").strip()
    if not wanted:
        return None
    if named == LINE_OFF:
        say(f"{LINE_DIR_VAR}={LINE_OFF}: this request waits for a test slot by itself")
        return None
    return Line((Path(named) if named else push_lock_path().parent / LINE_FOLDER) / repo)


@contextmanager
def standing(line: Line | None, lane: Lane, wait: Wait, request: tuple[str, bool, str]) -> Iterator[Place]:
    """A place in ``line`` while the body runs, for ``request``: its id, whether a push waits for it, its ``work_key``.
    It is given up at the end, slot or not; when no slot came in time it is kept for the same work's next try."""
    place = Place(line, lane, wait)
    keeps_rank = False
    try:
        place.join(*request)
        yield place
    except NoSlotInTime:
        keeps_rank = True
        raise
    finally:
        place.leave(keeps_rank)
