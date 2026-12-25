#!/usr/bin/env python3
"""The host-wide push lane: at most N pushes run their CPU-heavy LOCAL phases at once on one host, FIFO.

Ported from lose-it `scripts/push_lane.py` (origin/main 704a013). `scripts/pr-push.sh` runs two phases
through `run`: the static preflight and the final `git push` (its pre-push hook included), whatever the repository. Over
the lane new work QUEUES; nothing running is ever stopped, signalled or slowed.

Mechanics, standard library only (PyYAML to read `.hstack.yaml`), under `~/.host/push-lane/`, one folder for every
repository (`HOST_PUSH_LANE_DIR` moves it; `push_lane_settings.py` reads it and the names):

* A member takes the next ticket under an exclusive `flock` on `lane.lock`, and holds an exclusive `flock` on its own
  ticket file `queue/<ticket>.<pid>` from BEFORE the file is visible until it leaves.
* Liveness is the lock: the kernel drops a process's `flock` when it dies (SIGKILL included), so a ticket file whose
  lock another process CAN take belongs to a dead member and the next scan reclaims it. No PID is probed.
* A member is admitted when fewer than N members of any repository, and fewer than `lane_max` of its own, are, and
  every earlier ticket is admitted already: FIFO even with several places free. One exception: a ticket that waits
  only for its own repository's `lane_max` holds up no other repository.
* The admitted command inherits the ticket's lock (a killed supervisor leaves the place taken until it exits) and
  `HOST_PUSH_LANE_MEMBER` and `<PREFIX>_PUSH_LANE_MEMBER`, both its own PID: a NESTED `pr-push.sh` under it, even
  orphaned or of another repository, takes no second place.

N is the number in the `places` file of that folder, set once per host; without it, half the host's cores and at least
the highest own limit among the live tickets, one N for every waiter. From `.hstack.yaml` `pr_push` (a bad value is
refused naming the file): `lane` = `canonical` (default) or `off`, a no-op; `lane_max`, this repository's own limit
(`<PREFIX>_PUSH_LANE_SLOTS` overrides it for one run); `lane_max_wait_seconds`: a waiter that sees no place freed for
that long exits 75 ("no result, retry the same command"), naming the holders; `lane_stale_admitted_seconds`: a member of
this repository admitted longer ago is named and no longer counted by anyone (its ticket carries the number; a day at
most), so a hung `git push` cannot close the lane (it is never stopped).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

sys.path.insert(0, str(Path(__file__).resolve().parent))

from push_lane_settings import (  # noqa: E402
    DEFAULTS,
    HOST_DIR_ENV,
    HOST_MEMBER_ENV,
    MAX_STALE_SECONDS,
    Config,
    ConfigUnavailableError,
    LaneError,
    Names,
    find_root,
    host_places,
    inherited,
    lane_dir,
    load_config,
    read_guards_settings,
)

#: hstack's own names, and the defaults of a repository with no `.hstack.yaml`.
MEMBER_ENV = Names().member_env
DIR_ENV = Names().dir_env
#: The fleet's "no result, retry the same command" status.
EXIT_RETRY = 75
EXIT_CONFIG = 2
# sh, not Python: a Python exec would leave SIGPIPE ignored
_EXEC_MARKED = 'export "$0=$$" "$1=$$" && shift && exec "$@"'


@dataclass(frozen=True)
class Ticket:
    """One live member as a scan sees it; `limit` is its own repository's `lane_max`, `stale_after` its
    `lane_stale_admitted_seconds` (None in a ticket of a version that did not write it)."""

    number: int
    pid: int
    phase: str
    admitted_at: float | None
    repo: str = Names().slug
    limit: int | None = None
    stale_after: float | None = None

    def stale_bound(self, readers: float) -> float:
        """Seconds it counts once admitted: its own number, else the longer of the default and the reader's."""
        return min(self.stale_after or max(readers, DEFAULTS[2]), MAX_STALE_SECONDS)


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _is_dead(path: Path) -> bool:
    """True when nobody holds the ticket file's lock: its member is gone. A vanished file is not ours to judge."""
    try:
        handle = path.open("r", encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError as exc:  # not ours to judge dead or live: name it rather than crash without the path
        raise LaneError(f"push-lane: cannot read the ticket {path}: {exc}") from exc
    with handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return True


def _read_ticket(path: Path) -> Ticket | None:
    number, _, pid = path.name.partition(".")
    if not (number.isdigit() and pid.isdigit()):
        raise LaneError(f"push-lane: {path} is not a ticket file (<ticket>.<pid>); remove it by hand")
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None  # a member that left between the listing and this read is absent, not live
    except (OSError, ValueError) as exc:  # ticket writes hold lane.lock, as does every scan: no mid-write read
        raise LaneError(f"push-lane: cannot read the ticket {path}: {exc}") from exc
    if not isinstance(body, dict):  # a ticket is an object; any other JSON value is no live member
        raise LaneError(f"push-lane: cannot read the ticket {path}: expected a JSON object, got "
                        f"{type(body).__name__}")
    admitted, phase, limit = body.get("admitted_at"), body.get("phase"), body.get("limit")
    stale = body.get("stale_after", 0)  # `true`, NaN, 0 and a negative number read as not written
    return Ticket(number=int(number), pid=int(pid), phase=str(phase or "?"),
                  admitted_at=float(admitted) if isinstance(admitted, (int, float)) else None,
                  repo=str(body.get("repo") or "?"), limit=limit if isinstance(limit, int) else None,
                  stale_after=stale if type(stale) in (int, float) and stale > 0 else None)


def scan(root: Path) -> list[Ticket]:
    """Every live ticket in ticket order; a dead member's file is reclaimed. Call under lane.lock."""
    live: list[Ticket] = []
    for path in sorted((root / "queue").iterdir()):
        if _is_dead(path):
            path.unlink(missing_ok=True)
            print(f"push-lane: reclaimed the slot of a dead member ({path.name})", file=sys.stderr)
        elif path.exists() and not path.name.startswith(".tmp-"):  # a member that just left is not ahead of anyone
            ticket = _read_ticket(path)
            if ticket is not None:
                live.append(ticket)
    return sorted(live, key=lambda ticket: ticket.number)


def stale_ahead(tickets: list[Ticket], mine: int, now: float, stale_after: float) -> list[Ticket]:
    """The other admitted tickets past their own stale bound: still running, no longer counted against N. `stale_after`
    is the reader's, used only for a ticket that carries none (`Ticket.stale_bound`)."""
    return [t for t in tickets if t.number != mine and t.admitted_at is not None
            and now - t.admitted_at > t.stale_bound(stale_after)]


def counted_ahead(tickets: list[Ticket], mine: int, now: float, stale_after: float) -> list[Ticket]:
    """What `mine` waits behind: the earlier tickets, and a later one another repository was admitted with; an admitted
    one past its stale bound no longer counts."""
    stale = {t.number for t in stale_ahead(tickets, mine, now, stale_after)}  # once per scan: linear, not quadratic
    return [t for t in tickets if t.number not in stale
            and (t.number < mine or (t.number > mine and t.admitted_at is not None))]


def _has_place(ahead: list[Ticket], repo: str, slots: int, places: int) -> bool:
    """Whether a member of `repo` may start: a place on the host, one of its repository's own, and nobody before it but
    pushes that wait only for their own repository's limit."""
    holders = Counter(t.repo for t in ahead if t.admitted_at is not None)
    return holders.total() < places and holders[repo] < slots and all(
        t.admitted_at is not None or (t.repo != repo and t.limit is not None and holders[t.repo] >= t.limit)
        for t in ahead)


@dataclass
class Membership:
    """This process's ticket: its number, path and the open file whose lock proves it alive."""

    number: int
    path: Path
    handle: TextIO
    phase: str
    queued_at: float
    lock: Path
    repo: str
    limit: int | None

    def write(self, admitted_at: float | None, stale_after: float | None = None) -> None:
        body = {"pid": os.getpid(), "phase": self.phase, "ticket": self.number,
                "queued_at": self.queued_at, "admitted_at": admitted_at, "repo": self.repo, "limit": self.limit,
                "stale_after": stale_after}
        self.handle.seek(0)
        self.handle.truncate()
        self.handle.write(json.dumps(body))
        self.handle.flush()

    def leave(self) -> None:
        """Leave under lane.lock (a scanning waiter never sees a ticket going); close even when lane.lock fails."""
        try:
            with _locked(self.lock):
                self.path.unlink(missing_ok=True)
        finally:
            self.handle.close()  # closing drops the lock


def join(root: Path, phase: str, repo: str = Names().slug, limit: int | None = None) -> Membership:
    """Take the next ticket and make it visible already locked, both under lane.lock (see the module doc)."""
    (root / "queue").mkdir(parents=True, exist_ok=True)
    with _locked(root / "lane.lock"):
        counter = root / "next_ticket"
        text = counter.read_text(encoding="utf-8").strip() if counter.exists() else "0"
        if not text.isdigit():
            raise LaneError(f"push-lane: {counter} holds {text!r}, not a ticket number")
        number = int(text)
        _write_counter(counter, number + 1)
        return _publish(root, number, phase, repo, limit)


def _write_counter(counter: Path, value: int) -> None:
    """Replace the counter atomically (under lane.lock): a member killed mid-write leaves the old number readable."""
    temp = counter.with_name(f".{counter.name}.tmp")  # one stable name: a retry overwrites an interrupted write
    temp.write_text(f"{value}\n", encoding="utf-8")
    os.replace(temp, counter)


def _publish(root: Path, number: int, phase: str, repo: str, limit: int | None) -> Membership:
    """Lock and fill the ticket under a temporary name, then rename it visible; a failure closes and removes it."""
    temp = root / "queue" / f".tmp-{os.getpid()}-{number}"
    handle = temp.open("w", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        member = Membership(number=number, path=root / "queue" / f"{number:012d}.{os.getpid()}",
                            handle=handle, phase=phase, queued_at=time.time(), lock=root / "lane.lock",
                            repo=repo, limit=limit)
        member.write(admitted_at=None)
        temp.rename(member.path)
    except BaseException:
        handle.close()
        temp.unlink(missing_ok=True)
        raise
    return member


def _describe(ahead: list[Ticket], now: float) -> str:
    """Who is before a waiter, with the repository of each: the one thing a waiting session cannot see for itself."""
    def state(t: Ticket) -> str:
        return f"admitted {now - t.admitted_at:.0f}s ago" if t.admitted_at else "queued"

    return ", ".join(f"pid {t.pid} ({t.repo} {t.phase}, {state(t)})" for t in ahead) or "none"


def _name_stale(tickets: list[Ticket], member: Membership, now: float, config: Config) -> None:
    """Name each stale holder an admission passes: it still runs, so the lane may now exceed its slots."""
    for t in stale_ahead(tickets, member.number, now, config.stale_admitted_seconds):
        bound = t.stale_bound(config.stale_admitted_seconds)
        print(f"push-lane: {member.phase} admitted past a stale holder: pid {t.pid} ({t.repo} {t.phase}, admitted "
              f"{now - (t.admitted_at or now):.0f}s ago, over the stale bound of {bound:g}s); "
              f"it is never stopped, so the lane may run more than {config.slots} push(es) at once", file=sys.stderr)


def _position(ahead: list[Ticket], repo: str, slots: int, places: int) -> int:
    """The place in the line that moves last, the host's or the repository's; 1 while an earlier ticket holds us."""
    return max(1, len(ahead) - places + 1, sum(t.repo == repo for t in ahead) - slots + 1)


def _host_places(root: Path, tickets: list[Ticket], member: Membership, now: float, config: Config) -> int:
    """`host_places` over the highest limit in the queue, so every waiter gets one number. A stale holder's limit is
    left out: a hung push widens the lane for nobody."""
    stale = stale_ahead(tickets, member.number, now, config.stale_admitted_seconds)
    return host_places(root, max([config.slots, *(t.limit for t in tickets if t.limit and t not in stale)]))


def wait_for_slot(root: Path, member: Membership, config: Config) -> bool:
    """Block until admitted (True), or until no place was freed for `max_wait_seconds` (False): a line that moves never
    times out. Prints the position whenever it changes."""
    deadline, shown, repo = time.monotonic() + config.max_wait_seconds, -1, config.names.slug
    holders: set[int] = set()
    while True:
        with _locked(root / "lane.lock"):
            now, tickets = time.time(), scan(root)
            places = _host_places(root, tickets, member, now, config)
            ahead = counted_ahead(tickets, member.number, now, config.stale_admitted_seconds)
            expired = time.monotonic() >= deadline  # before admitting: a slot freed after the deadline runs nothing
            if not expired and _has_place(ahead, repo, config.slots, places):
                member.write(admitted_at=now, stale_after=config.stale_admitted_seconds)
                _name_stale(tickets, member, now, config)
                return True
        limits = f"slots {config.slots} for {repo}, {places} on this host"
        if expired:
            print(f"push-lane: NOT RUN - {member.phase} waited {config.max_wait_seconds:g}s in which no push slot was "
                  f"freed ({limits}); ahead: {_describe(ahead, now)}", file=sys.stderr)
            return False
        held = {t.number for t in ahead if t.admitted_at is not None}
        if holders - held:
            deadline = time.monotonic() + config.max_wait_seconds
        holders, position = held, _position(ahead, repo, config.slots, places)
        if position != shown:
            print(f"push-lane: {member.phase} waiting, position {position} in the queue ({limits}; "
                  f"ahead: {_describe(ahead, now)})", file=sys.stderr)
            shown = position
        time.sleep(max(0.0, min(config.poll_seconds, deadline - time.monotonic())))


def _exit_status(returncode: int) -> int:
    """A shell status for a return code: death by signal N reads 128 + N (SIGPIPE 141), as bash reports it."""
    return 128 - returncode if returncode < 0 else returncode


def run(command: list[str], phase: str, owner: int, env: dict[str, str], config: Config | None = None,
        repo: Path | None = None) -> int:
    """Run `command` inside the lane: queue for a slot, run it, leave. Exit 75 when the wait passed its deadline."""
    config = config or load_config(env, repo)
    if config.mode == "off":  # `pr_push.lane: off`: this repository runs its own lane; nothing queues here
        return _exit_status(subprocess.run(command, check=False).returncode)
    outer = inherited(env, owner, config.names)
    if outer:
        print(f"push-lane: {phase} runs in the outer push's lane ({outer}); no second slot", file=sys.stderr)
        return _exit_status(subprocess.run(command, check=False).returncode)
    root = lane_dir(env, config.names)
    member = _join_or_name(root, phase, config)
    try:
        if not wait_for_slot(root, member, config):
            return EXIT_RETRY
        return _run_admitted(command, member, config.names)
    finally:
        member.leave()


def _join_or_name(root: Path, phase: str, config: Config) -> Membership:
    """`join`; a folder that cannot be written (another user's file, a full disk) is named with the way round it."""
    try:
        return join(root, phase, config.names.slug, config.slots)
    except OSError as exc:
        raise LaneError(f"push-lane: cannot queue in {root}: {exc}; repair it, or name another folder in "
                        f"{HOST_DIR_ENV}") from exc


def _run_admitted(command: list[str], member: Membership, names: Names) -> int:
    """Run the command holding the ticket lock too; `_EXEC_MARKED` sets both markers to the PID the command keeps."""
    argv = ["/bin/sh", "-c", _EXEC_MARKED, HOST_MEMBER_ENV, names.member_env, *command]
    return _exit_status(subprocess.run(argv, check=False, pass_fds=(member.handle.fileno(),)).returncode)


def status(env: dict[str, str], repo: Path | None = None) -> int:
    """Print the live members, oldest ticket first (read-only apart from reclaiming dead members' files)."""
    root = lane_dir(env, load_config(env, repo).names)
    (root / "queue").mkdir(parents=True, exist_ok=True)
    with _locked(root / "lane.lock"):
        tickets = scan(root)
    for ticket in tickets:
        state = f"admitted {time.time() - ticket.admitted_at:.0f}s ago" if ticket.admitted_at else "queued"
        print(f"{ticket.number}\tpid {ticket.pid}\t{ticket.repo}\t{ticket.phase}\t{state}")
    return 0


def settings(env: dict[str, str], repo: Path | None = None) -> int:
    """Print `<member env name> <lane mode> <guards mode>` for `pr-push.sh` (`run` sets the marker under that name)."""
    config = load_config(env, repo)
    try:
        guards_mode = read_guards_settings(repo or find_root())[1]
    except ConfigUnavailableError as exc:  # unreadable, accepted by the off hatch: the guard set refuses it itself
        if exc.invalid_value:  # a wrong value: no hatch accepts it, and a tags-only push never reaches the guard set
            raise
        guards_mode = "canonical"
    print(f"{config.names.member_env} {config.mode} {guards_mode}")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    run_parser = sub.add_parser("run", help="run a command inside the lane")
    run_parser.add_argument("--phase", required=True, help="what the slot is for, shown to waiters")
    run_parser.add_argument("--owner", required=True, type=int, help="the PID of the pr-push.sh asking")
    run_parser.add_argument("--repo-root", type=Path, help="the repository whose .hstack.yaml sets the lane")
    run_parser.add_argument("command", nargs=argparse.REMAINDER)
    for name, text in (("status", "list the live members"), ("settings", "print the marker env name and the mode")):
        sub.add_parser(name, help=text).add_argument("--repo-root", type=Path)
    args = parser.parse_args(argv)
    env = dict(os.environ)
    try:
        if args.cmd in ("status", "settings"):
            return (status if args.cmd == "status" else settings)(env, args.repo_root)
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            parser.error("run needs a command after --")
        return run(command, args.phase, args.owner, env, repo=args.repo_root)
    except (LaneError, ConfigUnavailableError) as exc:
        print(f"{exc}; nothing was run", file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
