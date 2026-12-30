"""One pass of the scheduler: read, let queued batches leave, fill the ready queue, say so. It writes nothing on GitHub,
starts no agent and costs no AI."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

from . import authors, batches, decide, render, store
from .config import Room, Settings
from .decide import Queued
from .model import Batch, DrainError, Key, OpenSection, Reading

EXIT_OVER: Final = 75
#: UNVALIDATED: the budget check reads one file and a room post answers in seconds; this bounds a stuck one.
CALL_TIMEOUT_S: Final = 120
Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def _clock() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Drain:
    """What every pass works with; ``measure``, ``pushers``, ``runner`` and ``clock`` are fakes in tests."""

    repo: str
    root: Path
    state: Path
    settings: Settings
    zone: ZoneInfo
    measure: Callable[[datetime], Reading]
    pushers: authors.Pushers
    runner: Runner = subprocess.run
    post: bool = True
    clock: Callable[[], datetime] = _clock

    @property
    def hold(self) -> timedelta:
        return timedelta(hours=self.settings.hold_hours)


def budget(drain: Drain) -> tuple[str, str]:
    """``(OK, OVER or UNKNOWN, its words)`` of this repository's Claude budget. Any other failure raises."""
    script = drain.root / "scripts" / "actor_budgets.py"
    if not script.is_file():
        return "UNKNOWN", f"no {script}"
    argv = [sys.executable, str(script), "check", "--cwd", str(drain.root), "--runtime", "claude", "--resource",
            "ai_percent_per_hour", "--no-measure"]
    done = _run(drain, argv, "budget check")
    text = " ".join(f"{done.stdout or ''} {done.stderr or ''}".split())[:400]
    if done.returncode not in (0, EXIT_OVER):
        raise DrainError(f"budget check `{shlex.join(argv)}` exited {done.returncode}: {text}")
    return "OVER" if done.returncode else "UNKNOWN" if "UNKNOWN" in text else "OK", text


def _run(drain: Drain, argv: Sequence[str], what: str) -> subprocess.CompletedProcess[str]:
    try:
        return drain.runner(list(argv), capture_output=True, text=True, check=False, timeout=CALL_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DrainError(f"{what} did not run to its end: {exc}") from exc


def to_plan(reading: Reading, taken: Sequence[Queued], settings: Settings) -> tuple[list[Batch], list[str]]:
    """The ranked batches of the sections nobody builds and no entry of *taken* (queued or reserved) holds, and a line
    per tracker whose free sections wait for its others."""
    kept = {key for entry in taken for key in entry.keys}
    free, waits = batches.whole_only(reading, [one for one in reading.free() if one.key not in kept], settings)
    return batches.plan(free, settings), waits


def _again(drain: Drain, entry: Queued, sections: Mapping[Key, OpenSection]) -> tuple[Queued, str] | None:
    """A waiting batch's prompt when its file is gone and every section could be read."""
    if entry.taken_by or Path(entry.prompt).is_file() or not all(key in sections for key in entry.keys):
        return None
    batch = Batch(entry.theme, entry.owner, tuple(sections[key] for key in entry.keys))
    return entry, render.prompt(batch, entry.effort, drain.repo, drain.settings)


def _new(drain: Drain, batch: Batch, now: datetime) -> tuple[Queued, str]:
    name, effort = decide.batch_id(batch), decide.effort(batch)
    path = store.prompt_path(drain.state, name, now)
    entry = Queued(name, batch.owner, batch.theme, batch.keys, now, str(path), effort)
    return entry, render.prompt(batch, effort, drain.repo, drain.settings)


def _hstack() -> str | None:
    """The hstack CLI, looked up as ``claude-headless.sh`` does: a launchd job's PATH has no ``~/.local/bin``."""
    own = Path.home() / ".local" / "bin" / "hstack"
    return os.environ.get("HSTACK_CLI") or (str(own) if own.is_file() else shutil.which("hstack"))


def _room(drain: Drain, room: Room, verb: str, *words: str) -> str:
    """What ``hstack room <verb>`` printed; one that could not run or was refused raises naming it."""
    program = _hstack()
    if program is None:
        raise DrainError(f"hstack room {verb} {room.name} was not run: no `hstack` in ~/.local/bin or on PATH")
    done = _run(drain, [program, "room", verb, room.name, *words], f"hstack room {verb} {room.name}")
    if done.returncode != 0:
        raise DrainError(f"hstack room {verb} {room.name} exited {done.returncode}: "
                         f"{(done.stderr or done.stdout or '').strip()[-300:]}")
    return done.stdout or ""


def _post(drain: Drain, new: Sequence[tuple[Queued, Batch]], now: datetime) -> list[str]:
    """Tell the room of the *new* batches; the line that was not sent, with its cause. They are queued either way."""
    room = drain.settings.room
    if room is None or not new or not drain.post:
        return []
    try:
        _room(drain, room, "post", "--as", room.member, render.room_text(new, now, drain.zone))
    except DrainError as exc:
        return [f"the room line of {len(new)} new batch(es) was not sent: {exc}"]
    return []


def to_authors(drain: Drain, reading: Reading, queued: Sequence[Queued], now: datetime) -> authors.Kept:
    """The sections that stay with their authors (``authors.py``), for a pass and for ``plan``; *queued* are the batches
    that wait or are taken, and the reservations. It writes and posts nothing."""
    rule, room = drain.settings.author_first, drain.settings.room
    if not rule.enabled:
        return authors.Kept()

    def living() -> Mapping[str, str]:
        if room is None:
            raise DrainError("no room is configured (`followup_drain.room`)")
        return authors.member_states(_room(drain, room, "status", "--members", "--json"))

    taken = {*reading.held, *(key for entry in queued for key in entry.keys)}
    ask = authors.Ask(drain.pushers, living, room.member if room else "")
    return authors.leave(reading, taken, authors.load(drain.state, rule, now), ask, rule, now)


def _tell(drain: Drain, kept: authors.Kept, now: datetime) -> list[str]:
    """Write the marks, then send each author that is due its one line; the lines that were not sent, with their cause.
    A section is marked as told right after its line landed: a failed line is tried again at the next pass, and a crash
    between the two sends it twice rather than never."""
    authors.save(drain.state, kept, now)
    room, told = drain.settings.room, kept.after.told
    unsent: list[str] = []
    if room is None or not drain.post:
        return unsent
    for who, sections in sorted(kept.due.items()):
        text = render.author_text(sections, drain.repo, drain.settings.author_first.author_hours, now, drain.zone)
        try:
            _room(drain, room, "post", "--as", room.member, "--to", who, text)
        except DrainError as exc:
            unsent.append(f"the line to the author {who} was not sent and is tried again at the next pass: {exc}")
            continue
        told |= {one.key for one in sections}
        authors.save_told(drain.state, told)
    return unsent


def describe(writes: store.Writes, new: Sequence[Queued], reason: str, drain: Drain) -> str:
    """What the tick queued or why nothing, then each batch that left and each reservation."""
    named = ", ".join(f"{q.batch_id} ({q.theme}, {q.effort} effort): {q.prompt}" for q in new)
    parts = [f"queued {len(new)}: {named}" if new else f"nothing queued: {reason}"]
    parts += [f"batch {entry.batch_id} left: {why}" for entry, why in writes.gone]
    parts += [f"kept {len(q.keys)} section(s) of batch {q.batch_id} out of the plan until "
              f"{render.local(q.queued_at + drain.hold, drain.zone)}" for q in writes.reserved]
    return "; ".join(parts)


def run(drain: Drain, now: datetime) -> tuple[str, Reading]:
    """One pass under the caller's lock: its one-line outcome and the reading it stood on. A pass that left something
    out queues the rest, and its state says exit 1 and names what is missing. A room line that was not sent raises, once
    the queue is written."""
    state, words = budget(drain)
    entries, reserved = decide.load(drain.state / store.LEDGER), decide.load(drain.state / store.RESERVED)
    reading = drain.measure(now)
    book = decide.reconcile(entries, reading, now, drain.settings)
    reserved = list(decide.reserve(reserved, book.gone, reading, now, drain.hold))
    running = decide.in_flight(reading, book.kept)
    kept = to_authors(drain, reading, [*book.kept, *reserved], now)
    planned, waits = to_plan(kept.over(reading), [*book.kept, *reserved], drain.settings)
    choice = (decide.Choice((), f"AI budget OVER ({words})") if state == "OVER"
              else decide.choose(planned, running, book.kept, drain.settings, now))
    sections = {section.key: section for section in reading.sections}
    again = [found for entry in book.kept if (found := _again(drain, entry, sections)) is not None]
    new = [_new(drain, batch, now) for batch in choice.batches]
    entries = [*book.kept, *(entry for entry, _text in new)]
    writes = store.Writes(book.gone, (*again, *new), tuple(entries), tuple(reserved))
    store.apply(writes, drain.state)
    unsent = _tell(drain, kept, now)
    outcome = "; ".join([describe(writes, [entry for entry, _text in new], choice.reason, drain),
                         *kept.words(drain.zone)])
    outcome += f"; {len(waits)} tracker(s) with free sections wait: `{render.COMMAND} plan` says why" if waits else ""
    omitted = reading.left_out()
    outcome = f"left out: {'; '.join(omitted)}; {outcome}" if omitted else outcome
    store.write_state(drain.state, now, 1 if omitted else 0, outcome, running, entries)
    unsent += _post(drain, [(entry, batch) for (entry, _text), batch in zip(new, choice.batches)], now)
    if unsent:
        raise DrainError("; ".join(unsent))
    return outcome + (f" (AI budget not known: {words})" if state == "UNKNOWN" else ""), reading
