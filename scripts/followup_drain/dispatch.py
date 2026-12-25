"""Launch ONE headless builder for the first waiting batch. Off unless ``followup_drain.dispatch.enabled`` is true.

Every run goes through ``scripts/claude-headless.sh``. The ruled cap on headless runs (hstack#6573) is kept here, over
the starts recorded on this host: 6 an hour, 20 a day, 10 minutes apart, one at a time. A start is recorded right
before the run, with the time of that moment and not of the pass that led to it, so a run that crashes or is held counts
too; an unreadable record launches nothing. The running builder itself
holds the lock file, so no second one starts even when this launcher was killed.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Final

from . import decide, store, tick
from .config import Dispatch, Settings
from .decide import Queued
from .model import DrainError, Reading

SOURCE: Final = "followup-drain"
STARTS: Final = "dispatch_starts.json"
LOCK: Final = ".dispatch.lock"
#: The exit code of ``claude-headless.sh`` when nothing ran: the batch waits for another run.
HELD: Final = 75
STOP_GRACE_S: Final = 30
TAKEN: Final = f"This batch is already taken for you, as `{SOURCE}`: skip step 1 below.\n\n"


@dataclass(frozen=True)
class Launch:
    argv: tuple[str, ...]
    prompt: Path
    log: Path
    cwd: Path
    timeout_s: float
    lock: IO[str]


def load_starts(path: Path) -> list[datetime]:
    if not path.exists():
        return []
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise TypeError(f"it holds a {type(raw).__name__}, not a list")
        return sorted(datetime.fromisoformat(at) for at in raw)
    except (OSError, TypeError, ValueError) as exc:
        raise DrainError(f"the record of headless starts {path} is unreadable ({exc}), so the cap cannot be kept and "
                         "nothing is launched; repair it") from exc


def refusal(starts: Sequence[datetime], now: datetime, cap: Dispatch) -> str | None:
    """Why the cap allows no start now, or ``None``."""
    hour = sum(1 for at in starts if now - at < timedelta(hours=1))
    day = sum(1 for at in starts if now - at < timedelta(days=1))
    if starts and now - starts[-1] < timedelta(minutes=cap.gap_minutes):
        return f"the last start was less than {cap.gap_minutes} min ago"
    if hour >= cap.max_per_hour:
        return f"{hour} starts in the last hour, the cap is {cap.max_per_hour}"
    return f"{day} starts in the last day, the cap is {cap.max_per_day}" if day >= cap.max_per_day else None


@contextmanager
def only_one(path: Path) -> Iterator[IO[str] | None]:
    """The open lock file, or ``None`` while a builder, or its launcher, holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        yield handle


def run_builder(launch: Launch) -> int:
    """Run the builder to its end; past its time its whole process group is stopped, and the code is 124."""
    launch.log.parent.mkdir(parents=True, exist_ok=True)
    with launch.prompt.open("rb") as prompt, launch.log.open("ab") as log:
        child = subprocess.Popen(launch.argv, stdin=prompt, stdout=log, stderr=log, cwd=launch.cwd,
                                 env={**os.environ, "HSTACK_CLAUDE_SOURCE": SOURCE}, start_new_session=True,
                                 pass_fds=(launch.lock.fileno(),))
        try:
            return child.wait(timeout=launch.timeout_s)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=STOP_GRACE_S)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
            return 124


def _all_read(entry: Queued, reading: Reading, settings: Settings) -> bool:
    """Whether every section of the batch was read or, under ``whole_trackers``, every section of its trackers: one
    posted since that cannot be read would be missing from the follow-up."""
    if settings.whole_trackers:
        return not any(reading.tracker_unread(key[0]) for key in entry.keys)
    return not any(reading.is_unread(key) for key in entry.keys)


def _next(drain: tick.Drain, reading: Reading, now: datetime) -> tuple[Queued | None, str]:
    """The first waiting batch, by theme order and then by its place in the queue, that *reading*, taken this moment,
    still shows whole, open and without a builder; or ``None`` and why, also when ``capacity`` builders are in
    flight."""
    kept = decide.reconcile(decide.load(drain.state / store.LEDGER), reading, now, drain.settings).kept
    full = decide.at_capacity(decide.in_flight(reading, kept), drain.settings)
    if full:
        return None, full
    ranked = sorted(kept, key=lambda entry: drain.settings.rank(entry.theme))
    return next((entry for entry in ranked
                 if not entry.taken_by and Path(entry.prompt).is_file()
                 and _all_read(entry, reading, drain.settings)), None), "no waiting batch is free"


def _launch(drain: tick.Drain, entry: Queued, lock: IO[str], now: datetime) -> Launch:
    knobs = drain.settings.dispatch
    argv = ("bash", str(drain.root / "scripts" / "claude-headless.sh"), "-p", "--model", knobs.model, "--effort",
            entry.effort, *knobs.args)
    base = drain.state / "logs" / f"{now:%Y%m%dT%H%M%SZ}-{entry.batch_id}"
    prompt = base.with_suffix(".prompt.md")
    store.write_text(prompt, TAKEN + Path(entry.prompt).read_text(encoding="utf-8"))
    return Launch(argv, prompt, base.with_suffix(".log"), drain.root, knobs.timeout_minutes * 60, lock)


def _build(drain: tick.Drain, entry: Queued, lock: IO[str], now: datetime,
           builder: Callable[[Launch], int]) -> tuple[int, str]:
    starts = load_starts(drain.state / STARTS)
    launch = _launch(drain, entry, lock, now)
    store.take(drain.state, entry.batch_id, SOURCE, now, drain.hold)
    started = drain.clock()  # the reads and the queue's lock take minutes: *now* is older than this start
    recent = [at for at in starts if started - at < timedelta(days=2)]
    store.write_json(drain.state / STARTS, [at.isoformat() for at in [*recent, started]])
    code = builder(launch)
    if code == HELD:
        store.give_back(drain.state, entry.batch_id, SOURCE)
        return 0, f"batch {entry.batch_id} was held by the headless launcher and waits again; log {launch.log}"
    if code != 0:
        return 1, (f"the builder of batch {entry.batch_id} exited {code}; the batch stays taken for "
                   f"{drain.settings.hold_hours} h, then waits again; log {launch.log}")
    return 0, f"the builder of batch {entry.batch_id} ended; log {launch.log}"


def run(drain: tick.Drain, now: datetime, builder: Callable[[Launch], int] = run_builder) -> tuple[int, str]:
    """At most one builder, run to its end: ``(exit code, what happened)``. A reading that left something out still
    launches a batch it read whole, then exits 1 and names what is missing."""
    if not drain.settings.dispatch.enabled:
        return 0, "off: .hstack.yaml does not say `followup_drain.dispatch.enabled: true`; nothing was launched"
    with only_one(drain.state / LOCK) as lock:
        if lock is None:
            return 0, "a builder is still running; one at a time"
        why = refusal(load_starts(drain.state / STARTS), now, drain.settings.dispatch)
        if why is not None:
            return 0, f"nothing launched: {why}"
        state, words = tick.budget(drain)
        if state == "OVER":
            return 0, f"nothing launched: AI budget OVER ({words})"
        reading = drain.measure(now)
        entry, why_none = _next(drain, reading, now)
        code, outcome = (_build(drain, entry, lock, now, builder) if entry
                         else (0, f"nothing launched: {why_none}"))
        if state == "UNKNOWN":
            outcome += f" (AI budget not known: {words})"
        omitted = reading.left_out()
        return (1, f"left out: {'; '.join(omitted)}; {outcome}") if omitted else (code, outcome)
