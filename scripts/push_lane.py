#!/usr/bin/env python3
"""The host-wide push lane: at most N pushes run their CPU-heavy LOCAL phases at once on one host, FIFO.

Ported from lose-it `scripts/push_lane.py` (origin/main 704a013). `scripts/pr-push.sh` runs two phases
through `run`: the static preflight and the final `git push` (its pre-push hook included). Over the lane new work
QUEUES; nothing running is ever stopped, signalled or slowed.

Mechanics, standard library only (PyYAML to read `.hstack.yaml`), under `~/.<repo.slug>/push-lane/`
(`<repo.env_var_prefix>_PUSH_LANE_DIR` moves it; hstack itself: `~/.hstack/push-lane/`, `HSTACK_PUSH_LANE_DIR`),
never in a worktree. The names and the directory come from the consuming repository's `.hstack.yaml`
(`push_lane_settings.py`), so ONE asset serves every consumer (hstack#6309); no `pr_push_config.py` is needed:

* A member takes the next ticket under an exclusive `flock` on `lane.lock`, and holds an exclusive `flock` on its own
  ticket file `queue/<ticket>.<pid>` from BEFORE the file is visible until it leaves.
* Liveness is the lock: the kernel drops a process's `flock` when it dies (SIGKILL included), so a ticket file whose
  lock another process CAN take belongs to a dead member and the next scan reclaims it. No PID is probed.
* A member is admitted when fewer than N live tickets precede its own and every one of them is admitted already:
  FIFO even with several slots free, no starvation, at most N at once. Past its deadline it is never admitted.
* The admitted command inherits the ticket's lock (a killed supervisor leaves the slot taken until it exits) and
  `<PREFIX>_PUSH_LANE_MEMBER=<its own PID>`: a NESTED `pr-push.sh` under it, even orphaned, takes no second slot.

Config, from `.hstack.yaml` `pr_push` (`lane` = `canonical` (default) or `off`, which makes the lane a no-op for a
consumer that runs its own; `lane_max`, `lane_max_wait_seconds`, `lane_stale_admitted_seconds`; a bad value is refused
naming the file): a waiter past `lane_max_wait_seconds` exits 75 ("no result, retry the same command"),
naming the holders; an admitted member older than `lane_stale_admitted_seconds` is named and no longer counted, so a
hung `git push` cannot close the lane (it is never stopped). `<PREFIX>_PUSH_LANE_SLOTS` overrides
`lane_max` for one run.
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
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

sys.path.insert(0, str(Path(__file__).resolve().parent))

from push_lane_settings import (  # noqa: E402
    DEFAULTS,
    ConfigUnavailableError,
    Names,
    find_root,
    read_guards_settings,
    read_settings,
)

#: hstack's own names, and the defaults of a repository with no `.hstack.yaml`.
MEMBER_ENV = Names().member_env
DIR_ENV = Names().dir_env
SLOTS_ENV = Names().slots_env
POLL_SECONDS = 2.0
OFF_ENV = "PR_PUSH_STATIC_PREFLIGHT"
#: The fleet's "no result, retry the same command" status.
EXIT_RETRY = 75
EXIT_CONFIG = 2
_EXEC_MARKED = 'export "$0=$$" && exec "$@"'  # sh, not Python: a Python exec would leave SIGPIPE ignored


class LaneError(Exception):
    """The lane cannot be read or configured; the message names the file and the cause."""


@dataclass(frozen=True)
class Config:
    slots: int
    max_wait_seconds: float
    stale_admitted_seconds: float
    poll_seconds: float = POLL_SECONDS
    mode: str = "canonical"
    names: Names = Names()


@dataclass(frozen=True)
class Ticket:
    """One live member as a scan sees it."""

    number: int
    pid: int
    phase: str
    admitted_at: float | None


def load_config(env: dict[str, str], start: Path | None = None) -> Config:
    """The lane's config from `.hstack.yaml` `pr_push.lane*`; an unreadable file or a bad value is a LaneError."""
    try:
        names, mode, (slots, max_wait, stale) = read_settings(start or find_root())
    except ConfigUnavailableError as exc:
        if exc.invalid_value or env.get(OFF_ENV) != "off":
            raise LaneError(f"push-lane: the lane config cannot be read: {exc}") from exc
        # PR_PUSH_STATIC_PREFLIGHT=off is the escape hatch for an unreadable .hstack.yaml, never for a bad value.
        print(f"push-lane: WARNING the lane config cannot be read ({exc}); using {DEFAULTS} under {OFF_ENV}=off",
              file=sys.stderr)
        names, mode, (slots, max_wait, stale) = Names(), "canonical", DEFAULTS
    override = env.get(names.slots_env, "")
    if override:
        if not override.isdigit() or int(override) < 1:
            raise LaneError(f"push-lane: {names.slots_env}={override!r} must be a positive integer")
        slots = int(override)
    return Config(slots=slots, max_wait_seconds=float(max_wait), stale_admitted_seconds=float(stale), mode=mode,
                  names=names)


def lane_dir(env: dict[str, str], names: Names = Names()) -> Path:
    override = env.get(names.dir_env, "")
    return Path(override) if override else names.home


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
    admitted = body.get("admitted_at")
    phase = body.get("phase")
    return Ticket(number=int(number), pid=int(pid), phase=str(phase or "?"),
                  admitted_at=float(admitted) if isinstance(admitted, (int, float)) else None)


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
    """The admitted tickets before `mine` older than `stale_after`: still running, no longer counted against N."""
    return [t for t in tickets if t.number < mine and t.admitted_at is not None and now - t.admitted_at > stale_after]


def counted_ahead(tickets: list[Ticket], mine: int, now: float, stale_after: float) -> list[Ticket]:
    """The live tickets before `mine` that still count against N: an admitted one past `stale_after` does not."""
    stale = {t.number for t in stale_ahead(tickets, mine, now, stale_after)}  # once per scan: linear, not quadratic
    return [t for t in tickets if t.number < mine and t.number not in stale]


@dataclass
class Membership:
    """This process's ticket: its number, path and the open file whose lock proves it alive."""

    number: int
    path: Path
    handle: TextIO
    phase: str
    queued_at: float
    lock: Path

    def write(self, admitted_at: float | None) -> None:
        body = {"pid": os.getpid(), "phase": self.phase, "ticket": self.number,
                "queued_at": self.queued_at, "admitted_at": admitted_at}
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


def join(root: Path, phase: str) -> Membership:
    """Take the next ticket and make it visible already locked, both under lane.lock (see the module doc)."""
    (root / "queue").mkdir(parents=True, exist_ok=True)
    with _locked(root / "lane.lock"):
        counter = root / "next_ticket"
        text = counter.read_text(encoding="utf-8").strip() if counter.exists() else "0"
        if not text.isdigit():
            raise LaneError(f"push-lane: {counter} holds {text!r}, not a ticket number")
        number = int(text)
        _write_counter(counter, number + 1)
        return _publish(root, number, phase)


def _write_counter(counter: Path, value: int) -> None:
    """Replace the counter atomically (under lane.lock): a member killed mid-write leaves the old number readable."""
    temp = counter.with_name(f".{counter.name}.tmp")  # one stable name: a retry overwrites an interrupted write
    temp.write_text(f"{value}\n", encoding="utf-8")
    os.replace(temp, counter)


def _publish(root: Path, number: int, phase: str) -> Membership:
    """Lock and fill the ticket under a temporary name, then rename it visible; a failure closes and removes it."""
    temp = root / "queue" / f".tmp-{os.getpid()}-{number}"
    handle = temp.open("w", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        member = Membership(number=number, path=root / "queue" / f"{number:012d}.{os.getpid()}",
                            handle=handle, phase=phase, queued_at=time.time(), lock=root / "lane.lock")
        member.write(admitted_at=None)
        temp.rename(member.path)
    except BaseException:
        handle.close()
        temp.unlink(missing_ok=True)
        raise
    return member


def _describe(ahead: list[Ticket], now: float) -> str:
    return ", ".join(f"pid {t.pid} ({t.phase}, " + (f"admitted {now - t.admitted_at:.0f}s ago)" if t.admitted_at
                                                     else "queued)") for t in ahead) or "none"


def _name_stale(tickets: list[Ticket], member: Membership, now: float, config: Config) -> None:
    """Name each stale holder an admission passes: it still runs, so the lane may now exceed its slots."""
    for t in stale_ahead(tickets, member.number, now, config.stale_admitted_seconds):
        print(f"push-lane: {member.phase} admitted past a stale holder: pid {t.pid} ({t.phase}, admitted "
              f"{now - (t.admitted_at or now):.0f}s ago, over the stale bound of {config.stale_admitted_seconds:g}s); "
              f"it is never stopped, so the lane may run more than {config.slots} push(es) at once", file=sys.stderr)


def wait_for_slot(root: Path, member: Membership, config: Config) -> bool:
    """Block until admitted (True) or past the deadline (False); print the position whenever it changes."""
    deadline, shown = time.monotonic() + config.max_wait_seconds, -1
    while True:
        with _locked(root / "lane.lock"):
            now, tickets = time.time(), scan(root)
            ahead = counted_ahead(tickets, member.number, now, config.stale_admitted_seconds)
            expired = time.monotonic() >= deadline  # before admitting: a slot freed after the deadline runs nothing
            if not expired and len(ahead) < config.slots and all(t.admitted_at is not None for t in ahead):
                member.write(admitted_at=now)
                _name_stale(tickets, member, now, config)
                return True
        if expired:
            print(f"push-lane: NOT RUN - {member.phase} waited {config.max_wait_seconds:g}s for a push slot "
                  f"(slots {config.slots}); ahead: {_describe(ahead, now)}", file=sys.stderr)
            return False
        position = max(1, len(ahead) - config.slots + 1)  # a queued earlier ticket holds us at 1 with slots free
        if position != shown:
            print(f"push-lane: {member.phase} waiting, position {position} in the queue (slots {config.slots}; "
                  f"ahead: {_describe(ahead, now)})", file=sys.stderr)
            shown = position
        time.sleep(max(0.0, min(config.poll_seconds, deadline - time.monotonic())))


def ancestors(pid: int) -> set[int]:
    """The PIDs above `pid` (its parent, grandparent, ...) from one `ps` listing; a failed `ps` is a LaneError."""
    proc = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise LaneError(f"push-lane: `ps -A -o pid=,ppid=` exited {proc.returncode}: {proc.stderr.strip()}")
    parent = {int(a): int(b) for a, b in (line.split() for line in proc.stdout.splitlines() if line.strip())}
    found: set[int] = set()
    current = parent.get(pid, 0)
    while current > 1 and current not in found:
        found.add(current)
        current = parent.get(current, 0)
    return found


def inherited(env: dict[str, str], owner: int, names: Names = Names()) -> bool:
    """True when an OUTER pr-push.sh (a live ancestor other than `owner`) already holds this subtree's lane."""
    member_env = names.member_env
    marker = env.get(member_env, "")
    if not marker or marker == str(owner):
        return False
    if marker.isdigit() and int(marker) in ancestors(os.getpid()):
        return True
    print(f"push-lane: WARNING: {member_env}={marker!r} names no live ancestor of this push; taking a slot",
          file=sys.stderr)
    return False


def _exit_status(returncode: int) -> int:
    """A shell status for a return code: death by signal N reads 128 + N (SIGPIPE 141), as bash reports it."""
    return 128 - returncode if returncode < 0 else returncode


def run(command: list[str], phase: str, owner: int, env: dict[str, str], config: Config | None = None,
        repo: Path | None = None) -> int:
    """Run `command` inside the lane: queue for a slot, run it, leave. Exit 75 when the wait passed its deadline."""
    config = config or load_config(env, repo)
    if config.mode == "off":  # `pr_push.lane: off`: this repository runs its own lane; nothing queues here
        return _exit_status(subprocess.run(command, check=False).returncode)
    if inherited(env, owner, config.names):
        print(f"push-lane: {phase} runs in the outer push's lane ({config.names.member_env}="
              f"{env[config.names.member_env]}); no second slot", file=sys.stderr)
        return _exit_status(subprocess.run(command, check=False).returncode)
    root = lane_dir(env, config.names)
    member = join(root, phase)
    try:
        if not wait_for_slot(root, member, config):
            return EXIT_RETRY
        return _run_admitted(command, member, config.names)
    finally:
        member.leave()


def _run_admitted(command: list[str], member: Membership, names: Names) -> int:
    """Run the command holding the ticket lock too; `_EXEC_MARKED` sets the marker to the PID the command keeps."""
    argv = ["/bin/sh", "-c", _EXEC_MARKED, names.member_env, *command]
    return _exit_status(subprocess.run(argv, check=False, pass_fds=(member.handle.fileno(),)).returncode)


def status(env: dict[str, str], repo: Path | None = None) -> int:
    """Print the live members, oldest ticket first (read-only apart from reclaiming dead members' files)."""
    root = lane_dir(env, load_config(env, repo).names)
    (root / "queue").mkdir(parents=True, exist_ok=True)
    with _locked(root / "lane.lock"):
        tickets = scan(root)
    now = time.time()
    for ticket in tickets:
        state = f"admitted {now - ticket.admitted_at:.0f}s ago" if ticket.admitted_at else "queued"
        print(f"{ticket.number}\tpid {ticket.pid}\t{ticket.phase}\t{state}")
    return 0


def settings(env: dict[str, str], repo: Path | None = None) -> int:
    """Print `<member env name> <lane mode> <guards mode>` for `pr-push.sh` (`run` sets the marker under that name)."""
    config = load_config(env, repo)
    try:
        guards_mode = read_guards_settings(repo or find_root())[1]
    except ConfigUnavailableError:  # accepted by the off hatch: the guard set reads and refuses it itself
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
        if args.cmd == "status":
            return status(env, args.repo_root)
        if args.cmd == "settings":
            return settings(env, args.repo_root)
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            parser.error("run needs a command after --")
        return run(command, args.phase, args.owner, env, repo=args.repo_root)
    except LaneError as exc:
        print(f"{exc}; nothing was run", file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
