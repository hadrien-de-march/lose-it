"""``tick``, ``status`` and ``wait``: start the workers that are due, and say where each request stands.

One tick at a time holds the spool's lock. It starts at most one worker per branch and ``max_workers`` in all, each in
a session of its own, so a worker outlives the tick that started it. An unreadable result holds back its own branch,
an unreadable request (whose branch is unknown) none; either makes the tick exit 2 after the others were started.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from .processes import group_file
from .store import (
    REQUEUED,
    WAITING_STATES,
    Entry,
    Spool,
    branch_busy,
    entries,
    local,
    parse_stamp,
    read_result,
    try_lock,
    utc_stamp,
    write_json,
)

EXIT_PUSHED: Final = 0
EXIT_UNREADABLE: Final = 2
EXIT_NOT_PUSHED: Final = 3
EXIT_TIMEOUT: Final = 4
#: A request that ended this long ago is removed with everything written about it; the outcome lines stay.
KEEP_DAYS: Final = 30

#: Start a worker on one request file.
Starter = Callable[[Path], None]


def _due(entry: Entry, now: datetime) -> bool:
    result = entry.result
    if result is not None and result.state in WAITING_STATES and result.next_after is not None:
        return parse_stamp(result.next_after, entry.id) <= now
    return True  # queued; or `running` with nobody on the branch: its worker died


def plan(spool: Spool, found: Sequence[Entry], workers: int, now: datetime) -> list[Path]:
    """The requests to start: per branch the first one that has not ended, when it is due and no worker has it."""
    starts: list[Path] = []
    seen: set[str] = set()
    busy = 0
    for entry in found:
        if entry.request is None or entry.request.branch in seen or (entry.result is not None and entry.result.final):
            continue
        seen.add(entry.request.branch)
        if branch_busy(spool, entry.request.branch):
            busy += 1
        elif not entry.error and _due(entry, now):
            starts.append(entry.path)
    return starts[:max(0, workers - busy)]


def starter(spool: Spool, command: Sequence[str]) -> Starter:
    """Start ``command <request file>`` in a session of its own, its output in the request's worker log."""
    def start(request: Path) -> None:
        with (spool.folder("logs") / f"{request.stem}.worker.log").open("ab") as log:
            subprocess.Popen([*command, str(request)], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True)
    return start


def prune(spool: Spool, found: Sequence[Entry], now: datetime) -> int:
    """Remove the requests that ended over :data:`KEEP_DAYS` ago. A result goes after its request: alone it is
    never read, while a request without one would be pushed again."""
    old = [entry for entry in found if entry.result is not None and entry.result.final
           and now - parse_stamp(entry.result.updated_at, entry.id) > timedelta(days=KEEP_DAYS)]
    for entry in old:
        log = spool.log_path(entry.id)
        for path in (log, group_file(log), spool.folder("logs") / f"{entry.id}.worker.log",
                     spool.folder("bodies") / f"{entry.id}.md", *spool.folder("notices").glob(f"{entry.id}.*.json"),
                     entry.path, spool.result_path(entry.id)):
            path.unlink(missing_ok=True)
    return len(old)


def tick(spool: Spool, workers: int, start: Starter, now: datetime) -> int:
    spool.ensure()
    with try_lock(spool.root / "tick.lock") as got:
        if not got:
            print("push-spool tick: another tick is running; nothing started")
            return 0
        found = entries(spool)
        for path in plan(spool, found, workers, now):
            start(path)
            print(f"push-spool tick: started a worker for {path.stem}")
        unreadable = [entry for entry in found if entry.error]
        for entry in unreadable:
            print(f"push-spool tick: UNREADABLE {entry.error}", file=sys.stderr)
        prune(spool, found, now)
        write_json(spool.tick_path, {"at": utc_stamp(now)})
    return EXIT_UNREADABLE if unreadable else 0


def status_line(entry: Entry) -> str:
    request, result = entry.request, entry.result
    if request is None or entry.error:
        return f"{entry.id} UNREADABLE {entry.error}"
    lane = "queue" if request.ruling is None else "first"
    number = (result.pr if result else None) or request.pr
    reason = f" {' '.join(result.reason.split())}" if result and result.reason else ""
    return (f"{request.id} {request.branch} {entry.state} {lane} {f'#{number}' if number else 'new'} "
            f"{request.expected_head[:10]} {request.owner_session}{reason}")


def status(spool: Spool, session: str | None) -> int:
    """One line per request in the order they start; with ``session``, only its own and those nobody can read."""
    shown = [entry for entry in entries(spool)
             if session is None or entry.request is None or entry.request.owner_session == session]
    print("\n".join(map(status_line, shown)) or "push-spool: no request")
    return EXIT_UNREADABLE if any(entry.error for entry in shown) else 0


def wait(spool: Spool, request_id: str, seconds: float, zone: str, *, poll: float = 15.0,
         sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> int:
    """Until the request ends or ``seconds`` pass; a wait for GitHub's rate limit is said once, with its time."""
    if not spool.request_path(request_id).is_file():
        print(f"push-spool: no request {request_id} in {spool.root}", file=sys.stderr)
        return EXIT_UNREADABLE
    deadline, told = clock() + seconds, ""
    while True:
        result = read_result(spool, request_id)
        if result is not None and result.final:
            facts = f"PR #{result.pr or '-'} head {result.head or '-'}"
            print(f"{request_id} {result.state} {facts} {result.reason}".rstrip())
            return EXIT_PUSHED if result.state == "pushed" else EXIT_NOT_PUSHED
        state = result.state if result else "queued"
        if result is not None and result.state == REQUEUED and result.next_after is not None:
            state = f"{REQUEUED}, next try at {local(parse_stamp(result.next_after, request_id), zone)}"
        remaining = deadline - clock()
        if remaining <= 0:
            print(f"{request_id} has not ended within {seconds:g} s: {state}")
            return EXIT_TIMEOUT
        if state.startswith(f"{REQUEUED},") and state != told:
            print(f"{request_id} waits for GitHub's rate limit: {state}", flush=True)
            told = state
        sleep(min(poll, remaining))
