"""Live CI starvation (section ``ci``): PR gate jobs no box serves, and paid boxes idle beside a queue.

Ported from a consumer's reference implementation (programme qtp-reference-2026-12, row a31), where a half-day of PR
``quality`` jobs waited beside idle paid boxes and nobody noticed until asked. ``ci_pool_tier_wait_<tier>`` and
``ci_pool_queue_wait`` grade p90 over 7 days from the served ledger and GitHub's job timings, so they cannot see a
live episode. These two rows grade the scaler's NEWEST ticks and read the scaler's tick log only: this module makes
NO GitHub call, and it measures nothing the tier rows already measure (it reads no served ledger and no job timing).
``gate_starvation_watch`` sends one notification per episode from the same grading.

* ``ci_pr_gate_wait``: FAIL when the newest tick shows a job of a gate kind
  (``check_platform.gate_starvation.gate_kinds``) that has queued for more than :data:`GATE_WAIT_LIMIT` with no idle
  runner and no booting box to take it. The scaler's line ``oldest waiting job: <kind> <N> s, ...`` gives that job's
  own age; a job held back for a busy fixed runner or a guest slot waits too. A scaler that predates the line gives
  only a deficit per kind (``kind <k>: demand D, ...; deficit F``): the row then grades how long the KIND has had one
  at every tick, which a queue that turns over keeps up and one tick without it resets, and says so.
* ``ci_box_busy_ratio``: FAIL when ONE box has sat awaiting its next config, at every tick for at least
  :data:`BUSY_SUSTAIN` up to the newest one, while its kind had queued jobs the scaler neither held nor found
  unservable, and fewer than :data:`BUSY_RATIO_FLOOR` of the probed boxes were busy. Busy = phase ``running`` and
  named neither idle, booting nor awaiting by the tick's own lines. The SAME box must wait through the streak, with the
  SAME ``jobs_served`` count (the scaler logs no job identity; a box's name and count are what it does log): a box that
  served a job between two ticks was handed work and waits anew, however often a tick finds it between two jobs, and a
  queue that turns over each tick, every job fed within one, is not waste.

A tick is the lines logged up to its ``tick done`` line; a tick without it (a fatal one) is dropped, never graded.
A streak breaks at a tick that does not meet the condition, or at a gap over :data:`MAX_GAP` between ticks (a stopped
scaler is not starvation). UNMEASURED when the newest tick is older than that gap; UNKNOWN when the log cannot be
read, a known line does not parse, or a configured gate kind is not in the newest tick (a renamed kind is not a
healthy lane, and the busy row's count lacks its queue too, so both rows read it); NA without
``check_platform.gate_starvation``. The log is read from its end over the last
:data:`TAIL_BYTES`.
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

from check_platform.context import Context, expand, guarded, parse_instant
from check_platform.gate_starvation_config import GateStarvation
from check_platform.rows import MeasureError, Row, Status

SECTION = "ci"
GATE_ROW = "ci_pr_gate_wait"
BUSY_ROW = "ci_box_busy_ratio"
ROW_IDS: Final = (GATE_ROW, BUSY_ROW)
# UNVALIDATED: operator order 2026-11-30, a wait of more than 10 min for a runner; a box boots in about 3 min.
GATE_WAIT_LIMIT: Final = timedelta(minutes=10)
# UNVALIDATED: operator order 2026-11-30, a box under 70 % busy while jobs queue.
BUSY_RATIO_FLOOR: Final = 0.70
# UNVALIDATED: the same span as the gate limit, so both rows open an episode on the same clock.
BUSY_SUSTAIN: Final = timedelta(minutes=10)
# UNVALIDATED: ticks come about every 90 s; a 10 min silence is a stopped scaler (the CPU adapter's bound).
MAX_GAP: Final = timedelta(seconds=600)
# UNVALIDATED: about 8 h of ticks at the 2026-12-17 log rate, far past both spans.
TAIL_BYTES: Final = 2 * 1024 * 1024
SOURCE = "read the CI scaler's tick log"

_STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) hcloud-ci-scaler: (.*)$")
_PHASE = re.compile(r"^box (\S+): phase=([a-z-]+) ")
_SERVED = re.compile(r"^box \S+: phase=[a-z-]+ jobs_served=(\d+) ")
_KIND = re.compile(r"^kind (\S+): demand (\d+), booting \[(.*?)\], awaiting a config \[(.*?)\] \(reusable \d+\), "
                   r"unservable \[(.*?)\], held for a busy fixed runner \[(.*?)\], held for a pool guest slot "
                   r"\[(.*?)\]; deficit (\d+)\s*$")
_SUPPLY = re.compile(r"^supply: \d+ idle runner\(s\) \[(.*?)\]")
_OLDEST = "oldest waiting job: "
_AGE = re.compile(r"(\S+) (\d+) s")
TARGET_GATE = (f"no queued job of a gate kind waits for a runner or box for more than "
               f"{GATE_WAIT_LIMIT.total_seconds() / 60:.0f} min (OPERATOR 2026-11-30)")
TARGET_BUSY = (f"live CI boxes at least {BUSY_RATIO_FLOOR:.0%} busy whenever jobs they could take queue: no box "
               f"awaits its config beside such a queue for {BUSY_SUSTAIN.total_seconds() / 60:.0f} min "
               "(OPERATOR 2026-11-30)")
ACTION = ("read the scaler's tick log for the starved kind's binding limit ('count cap', 'spend ceiling refuses', a "
          "refused create); raise it under a DECIDED in `linux_runners`, then `hstack sync`")


@dataclass(frozen=True)
class KindLine:
    """One ``kind <k>: ...`` line of a tick: its queue and what serves it."""

    demand: int
    booting: frozenset[str]
    awaiting: frozenset[str]
    held: int  #: unservable, grace-held and guest-held jobs: waiting by design, never starvation
    deficit: int

    def waiting(self) -> int:
        """Queued jobs neither held nor unservable."""
        return max(0, self.demand - self.held)


@dataclass
class Tick:
    """One scaler tick: the boxes it probed and its per-kind lines."""

    at: datetime | None = None
    phases: dict[str, str] = field(default_factory=dict)
    served: dict[str, int] = field(default_factory=dict)  #: box name to the jobs it had served when probed
    idle: set[str] = field(default_factory=set)
    kinds: dict[str, KindLine] = field(default_factory=dict)
    oldest: dict[str, timedelta] | None = None  #: kind to the age of its oldest waiting job; None: a scaler without it

    def not_busy(self) -> set[str]:
        named = {name for line in self.kinds.values() for name in (*line.booting, *line.awaiting)}
        return named | self.idle

    def busy(self) -> int:
        free = self.not_busy()
        return sum(phase == "running" and name not in free for name, phase in self.phases.items())

    def under_floor(self) -> bool:
        return bool(self.phases) and self.busy() < BUSY_RATIO_FLOOR * len(self.phases)

    def stuck_candidates(self) -> dict[str, str]:
        """Box name to kind: awaiting boxes of a kind that has jobs queued and unheld, while under the busy floor."""
        if not self.under_floor():
            return {}
        return {box: kind for kind, line in self.kinds.items() if line.waiting() > 0 for box in line.awaiting}


@dataclass(frozen=True)
class Streak:
    start: datetime
    end: datetime

    @property
    def length(self) -> timedelta:
        return self.end - self.start


def _names(listed: str) -> frozenset[str]:
    return frozenset(name.strip().strip("'\"") for name in listed.split(",") if name.strip())


def _job_count(listed: str, line: str) -> int:
    """How many jobs a held-job list names. The scaler prints a Python list of job NAMES: two jobs may share one,
    and a name may hold a comma (a matrix job), so the entries are counted, never the distinct comma pieces."""
    try:
        jobs = ast.literal_eval(f"[{listed}]")
    except (SyntaxError, ValueError) as exc:
        raise MeasureError(SOURCE, f"a held-job list [{listed[:120]}] does not parse ({exc}): {line[:300]}") from exc
    return len(jobs)


def _kind_line(tick: Tick, body: str, line: str) -> None:
    found = _KIND.match(body)
    if found is None:
        raise MeasureError(SOURCE, f"a 'kind <k>: demand ...' line does not parse: {line[:300]}")
    held = sum(_job_count(found.group(i), line) for i in (5, 6, 7))
    tick.kinds[found.group(1)] = KindLine(int(found.group(2)), _names(found.group(3)), _names(found.group(4)), held,
                                          int(found.group(8)))


def _ages(body: str, line: str) -> dict[str, timedelta]:
    ages = [_AGE.fullmatch(part) for part in body.removeprefix(_OLDEST).split(", ")]
    if None in ages:
        raise MeasureError(SOURCE, f"an 'oldest waiting job: ...' line does not parse: {line[:300]}")
    return {age[1]: timedelta(seconds=int(age[2])) for age in ages if age is not None}


def _fold(tick: Tick, body: str, line: str) -> None:
    if (phase := _PHASE.match(body)) is not None:
        if (served := _SERVED.match(body)) is None:
            raise MeasureError(SOURCE, f"a 'box <name>: phase=...' line carries no jobs_served count: {line[:300]}")
        tick.phases[phase.group(1)] = phase.group(2)
        tick.served[phase.group(1)] = int(served.group(1))
    elif body.startswith("kind ") and ": demand " in body:
        _kind_line(tick, body, line)
    elif body.startswith(_OLDEST):
        tick.oldest = _ages(body, line)
    elif (supply := _SUPPLY.match(body)) is not None:
        tick.idle |= _names(supply.group(1))


def parse_ticks(lines: list[str], *, cut: bool = False) -> list[Tick]:
    """The complete ticks, oldest first. A box line after a kind line opens a new tick (the one before it died before
    its ``tick done`` and is dropped); with ``cut`` the first complete tick may have lost its box lines: dropped."""
    done: list[Tick] = []
    building = Tick()
    for line in lines:
        stamped = _STAMP.match(line)
        if stamped is None:
            continue
        body = stamped.group(2)
        if body.startswith("tick done"):
            building.at = parse_instant(stamped.group(1))
            done.append(building)
            building = Tick()
            continue
        if _PHASE.match(body) and building.kinds:
            building = Tick()
        _fold(building, body, line)
    return done[1:] if cut and done else done


def newest_streak(ticks: list[Tick], holds: Callable[[Tick], bool]) -> Streak | None:
    """The unbroken run of ticks meeting ``holds`` that ends at the newest tick, or None."""
    if not ticks or not holds(ticks[-1]):
        return None
    start = len(ticks) - 1
    while start > 0 and holds(ticks[start - 1]) and _at(ticks[start]) - _at(ticks[start - 1]) <= MAX_GAP:
        start -= 1
    return Streak(_at(ticks[start]), _at(ticks[-1]))


def _at(tick: Tick) -> datetime:
    if tick.at is None:
        raise MeasureError(SOURCE, "a complete tick without its instant")
    return tick.at


def longest_wait(ticks: list[Tick]) -> tuple[str, str, Streak] | None:
    """The box (name, kind, streak) awaiting a config longest, unbroken up to the newest tick, beside queued jobs. A
    box whose served count moved took a job since the tick before: its wait starts again at this one."""
    since: dict[str, datetime] = {}
    previous: Tick | None = None
    for tick in ticks:
        counts = previous.served if previous is not None and _at(tick) - _at(previous) <= MAX_GAP else None
        since = {box: since[box] if counts is not None and box in since and counts.get(box) == tick.served.get(box)
                 else _at(tick) for box in tick.stuck_candidates()}
        previous = tick
    if not since:
        return None
    box, start = min(since.items(), key=lambda item: (item[1], item[0]))
    return box, ticks[-1].stuck_candidates()[box], Streak(start, _at(ticks[-1]))


def tail(path: Path) -> tuple[list[str], bool]:
    """The log's last :data:`TAIL_BYTES` as lines, and whether the read began mid-file (its first line is cut)."""
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - TAIL_BYTES))
            raw = handle.read()
    except OSError as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc
    lines = raw.decode("utf-8", errors="replace").splitlines()
    cut = size > TAIL_BYTES
    return (lines[1:] if cut else lines), cut


def read(cfg: GateStarvation, now: datetime, home: Path) -> tuple[Path, list[Tick]]:
    """The scaler log's complete ticks up to ``now``, oldest first; an unreadable file raises naming it, and
    so does a newest tick, when fresh, without a configured gate kind (a stale one is the rows' UNMEASURED)."""
    path = expand(cfg.scaler_log, home)
    lines, cut = tail(path)
    ticks = [tick for tick in parse_ticks(lines, cut=cut) if _at(tick) <= now]
    if ticks and now - _at(ticks[-1]) <= MAX_GAP:
        absent = [kind for kind in cfg.gate_kinds if kind not in ticks[-1].kinds]
        if absent:
            raise MeasureError(SOURCE, f"gate kind(s) {absent} not in the newest tick's kind lines "
                                       f"{sorted(ticks[-1].kinds)}: fix check_platform.gate_starvation.gate_kinds")
    return path, ticks


def _minutes(span: timedelta) -> str:
    return f"{span.total_seconds() / 60:.0f} min"


def _stale(now: datetime, when: Callable[[datetime], str], path: Path, ticks: list[Tick], row_id: str,
           target: str) -> Row | None:
    if ticks and now - _at(ticks[-1]) <= MAX_GAP:
        return None
    newest = when(_at(ticks[-1])) if ticks else "none in the log tail"
    return Row(row_id, SECTION, Status.UNMEASURED, f"no complete scaler tick in the last {_minutes(MAX_GAP)} "
               f"(newest: {newest})", target, (str(path),),
               "the CI box scaler is not ticking: read the scaler's launchd unit and its log, and bring it back")


def _starved(kind: str) -> Callable[[Tick], bool]:
    return lambda tick: kind in tick.kinds and tick.kinds[kind].deficit > 0


def _gate_waits(cfg: GateStarvation, when: Callable[[datetime], str],
                ticks: list[Tick]) -> dict[str, tuple[timedelta, str]]:
    """Gate kind -> how long it has waited, and that in words; a kind where nothing waits is left out."""
    newest = ticks[-1]
    if newest.oldest is not None:
        return {kind: (age, f"{kind}: the oldest waiting job has queued for {_minutes(age)}, deficit "
                            f"{newest.kinds[kind].deficit}")
                for kind in cfg.gate_kinds if (age := newest.oldest[kind])}
    held = {kind: s for kind in cfg.gate_kinds if (s := newest_streak(ticks, _starved(kind))) is not None}
    return {kind: (s.length, f"{kind}: deficit {newest.kinds[kind].deficit} now, at least "
                             f"{min(t.kinds[kind].deficit for t in ticks if _at(t) >= s.start)} at every tick; "
                             f"unserved for {_minutes(s.length)} (since {when(s.start)}; this scaler logs no job's "
                             "own wait)")
            for kind, s in held.items()}


def gate_row(cfg: GateStarvation, now: datetime, when: Callable[[datetime], str], path: Path,
             ticks: list[Tick]) -> Row:
    if (stale := _stale(now, when, path, ticks, GATE_ROW, TARGET_GATE)) is not None:
        return stale
    newest = ticks[-1]
    waits = _gate_waits(cfg, when, ticks)
    if not waits:
        seen = "no job of a gate kind waits" if newest.oldest is not None else (
            "no gate kind has a deficit; this scaler logs no job's own wait, so a held job does not show,")
        return Row(GATE_ROW, SECTION, Status.PASS, f"{seen} at {when(_at(newest))}", TARGET_GATE, (str(path),))
    value = "; ".join(said for _wait, said in waits.values())
    breach = any(wait > GATE_WAIT_LIMIT for wait, _said in waits.values())
    return Row(GATE_ROW, SECTION, Status.FAIL if breach else Status.PASS, value, TARGET_GATE, (str(path),),
               ACTION if breach else "")


def busy_row(now: datetime, when: Callable[[datetime], str], path: Path, ticks: list[Tick]) -> Row:
    if (stale := _stale(now, when, path, ticks, BUSY_ROW, TARGET_BUSY)) is not None:
        return stale
    newest = ticks[-1]
    value = (f"{newest.busy()} of {len(newest.phases)} probed boxes busy "
             f"({newest.busy() / len(newest.phases):.0%})" if newest.phases else "no probed box")
    value += f" at {when(_at(newest))}, {sum(k.waiting() for k in newest.kinds.values())} job(s) queued and not held"
    wait = longest_wait(ticks)
    if wait is None:
        return Row(BUSY_ROW, SECTION, Status.PASS, value + "; no box awaiting beside such a queue under the floor",
                   TARGET_BUSY, (str(path),))
    box, kind, streak = wait
    value += (f"; under {BUSY_RATIO_FLOOR:.0%} with box {box} ({kind}) awaiting its config beside queued jobs for "
              f"{_minutes(streak.length)} (since {when(streak.start)})")
    breach = streak.length >= BUSY_SUSTAIN
    return Row(BUSY_ROW, SECTION, Status.FAIL if breach else Status.PASS, value, TARGET_BUSY, (str(path),),
               ACTION if breach else "")


def grade(cfg: GateStarvation, now: datetime, home: Path, when: Callable[[datetime], str]) -> list[Row]:
    """Both rows from ONE read of the log; each failure is its own row's UNKNOWN."""
    cache: list[tuple[Path, list[Tick]]] = []

    def source() -> tuple[Path, list[Tick]]:
        if not cache:
            cache.append(read(cfg, now, home))
        return cache[0]

    return [*guarded(GATE_ROW, SECTION, TARGET_GATE, lambda: gate_row(cfg, now, when, *source())),
            *guarded(BUSY_ROW, SECTION, TARGET_BUSY, lambda: busy_row(now, when, *source()))]


def when_in(zone: str) -> Callable[[datetime], str]:
    """``18:18 Paris 2026-10-13`` in ``zone``, the format of ``Context.when``, for a caller with no context."""
    place = zone.rsplit("/", 1)[-1].replace("_", " ")

    def when(instant: datetime) -> str:
        local = instant.astimezone(ZoneInfo(zone))
        return f"{local:%H:%M} {place} {local:%Y-%m-%d}"

    return when


def collect(ctx: Context) -> list[Row]:
    cfg = ctx.board.gate_starvation
    if cfg is None:
        return [Row(row_id, SECTION, Status.NA, "no scaler log declared: check_platform.gate_starvation is unset",
                    "no target") for row_id in ROW_IDS]
    if not cfg.gate_kinds:
        return [Row(row_id, SECTION, Status.NA, "no gate kind declared: check_platform.gate_starvation.gate_kinds is "
                    "empty", "no target") for row_id in ROW_IDS]
    return grade(cfg, ctx.now, ctx.home, ctx.when)
