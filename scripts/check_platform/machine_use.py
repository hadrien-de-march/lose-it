"""``host`` section: is each machine used as declared, and is every paid machine declared?

Ported from a consumer's reference implementation (the reference-port programme, row a33). :func:`collect` also gives
the ``memory_free`` rows, so one read of the stored measures serves both.

``machine_use/<m>``, one per machine the actor budgets measure. A machine with a CPU share
(``actor_budgets.machines.hosts.<m>.cpu_share_percent``; this host without one: the cores its research floor
reserves) is graded on the newest stored CPU reading: PASS at or over the share; under it, WARN, then FAIL once the
consecutive stored readings show it under for ``under_minutes``. A gap between two readings longer than
``max_age_hours`` ends the run: a recorder outage is never counted as time under. Where the newest measure answered
but holds no CPU reading (a research box), the provider's 24 h mean in the fleet status is graded instead: under it for
a day FAILs, a box with less than a day of samples WARNs. The value carries the 24 h use, PARTIAL when under
:data:`COVERAGE` of the hours were sampled, and a machine whose 7 d mean stays under its share carries the downsize
question with its monthly cost. ``paused`` reads NA. A machine with no share is graded on presence alone: PASS when its
newest measure answered. A machine whose newest measure did not answer is UNKNOWN, whatever the provider says.

``machines_undeclared_use``: FAIL naming each paid box of the fleet status that is neither a measured machine nor
given a role by an owner, with its type and monthly price. A box with no role while an owner could not be read is not
proven undeclared: UNKNOWN when there is no other.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Final

from check_platform import fleet_boxes, memory_free
from check_platform.context import Context, guarded
from check_platform.machine_config import KEY, THIS_HOST
from check_platform.machine_readings import (
    CONFIG_NAME,
    Fleet,
    Inputs,
    Machines,
    Reading,
    Sample,
    absent,
    box_of,
    number,
    read,
)
from check_platform.rows import VALUE_CHARS, Row, Status, unknown_row

SECTION: Final = "host"
PLACE: Final = 90
BLIND_ROW, USE_ROW, UNDECLARED_ROW = "machines", "machine_use/", "machines_undeclared_use"
COVERAGE: Final = 0.83  #: 20 h of 24, 5.8 d of 7: an overnight gap of the recorder is tolerated, a missing day is not
PRESENCE_TARGET: Final = "the machine's newest measure answered (it declares no CPU share)"
UNDECLARED_TARGET: Final = "every paid box is a measured machine or has a role its owner declares"


@dataclass(frozen=True)
class Verdict:
    status: Status
    text: str


def share_of(reading: Reading) -> float | None:
    """The percent of its cores that must be in use; None when it declares none."""
    declared = reading.machine.cpu_share_percent
    if declared is not None or reading.kind != THIS_HOST:
        return declared or None
    reserved, cores = reading.total("cpus", "research_floor"), reading.total("cpus", "capacity")
    return 100 * reserved / cores if reserved and cores else None


def under_run(samples: Sequence[Sample], share: float, gap: timedelta) -> tuple[float, int]:
    """(minutes, readings) of the unbroken run of readings under ``share`` that ends at the newest one."""
    start, count = samples[-1].at, 0
    for sample in reversed(samples):
        if sample.percent >= share or start - sample.at > gap:
            break
        start, count = sample.at, count + 1
    return (samples[-1].at - start).total_seconds() / 60, count


def mean_use(samples: Sequence[Sample], now: datetime, hours: float) -> tuple[float | None, float]:
    """(mean percent, share of the window's hours that hold a reading) over the last ``hours``."""
    inside = [sample for sample in samples if now - timedelta(hours=hours) <= sample.at <= now]
    if not inside:
        return None, 0.0
    sampled = {int((now - sample.at).total_seconds() // 3600) for sample in inside}
    return sum(sample.percent for sample in inside) / len(inside), min(1.0, len(sampled) / hours)


def _box_number(box: Mapping[str, object] | None, key: str) -> float | None:
    return None if box is None else number(box.get(key))


def _day_text(reading: Reading, box: Mapping[str, object] | None, now: datetime) -> str:
    mean, coverage = mean_use(reading.samples, now, 24)
    provider = _box_number(box, "cpu_24h_percent")
    if mean is not None and coverage >= COVERAGE:
        return f"24 h use {mean:.0f} %"
    if provider is not None:
        return f"24 h use {provider:.0f} % (provider)"
    return ("24 h use not measured" if mean is None
            else f"24 h use {mean:.0f} % PARTIAL, {coverage * 24:.0f} h of 24 h sampled")


def _question(reading: Reading, box: Mapping[str, object] | None, share: float, now: datetime) -> str:
    """The downsize question of a machine whose 7 d mean stays under its share, else ``""``."""
    mean, coverage = mean_use(reading.samples, now, 168)
    if coverage < COVERAGE:
        mean, coverage = _box_number(box, "cpu_7d_percent"), (_box_number(box, "cpu_7d_hours") or 0) / 168
    if mean is None or coverage < COVERAGE or mean >= share:
        return ""
    price = _box_number(box, "eur_per_month")
    cost = "no price is known for it" if price is None else f"it costs {price:.2f} EUR/month"
    return f"7 d mean {mean:.0f} % is under its {share:.0f} % share and {cost}: downsize or delete it?"


def _live(reading: Reading, share: float, machines: Machines, day: str, now: datetime) -> Verdict | None:
    """The grade of the newest stored measure's CPU reading; None when that measure holds none: an older reading is
    not the machine's present use."""
    gap = timedelta(hours=machines.config.max_age_hours)
    if not reading.samples or reading.samples[-1].at != reading.at:
        return None
    percent = reading.samples[-1].percent
    text = f"{reading.label}: {percent:.0f} % of its cores in use, share {share:.0f} %"
    if percent >= share:
        return Verdict(Status.PASS, f"{text}; {day}")
    minutes, count = under_run(reading.samples, share, gap)
    limit = reading.machine.under_minutes or machines.config.under_minutes
    return Verdict(Status.FAIL if minutes >= limit else Status.WARN,
                   f"{text}; UNDER for {minutes:.0f} min ({count} stored reading(s), FAIL from {limit:g} min); {day}")


def _older(reading: Reading, now: datetime) -> str:
    """The last CPU reading of a machine that is not graded on it, with its age; ``""`` when none was ever stored."""
    if not reading.samples:
        return ""
    last = reading.samples[-1]
    return f"; last CPU reading {last.percent:.0f} %, {(now - last.at).total_seconds() / 3600:.1f} h old, not graded"


def _daily(reading: Reading, share: float, box: Mapping[str, object] | None, now: datetime) -> Verdict | None:
    """The grade of the provider's 24 h mean, for a machine whose measure holds no CPU reading."""
    percent = _box_number(box, "cpu_24h_percent")
    if percent is None:
        return None
    text = f"{reading.name}: 24 h mean {percent:.0f} % of its cores (provider), share {share:.0f} %"
    older = _older(reading, now)
    if percent >= share:
        return Verdict(Status.PASS, text + older)
    hours = _box_number(box, "cpu_7d_hours")
    if hours is not None and hours < 24 * COVERAGE:  # a box created today: too young to have been under for a day
        return Verdict(Status.WARN, f"{text}; UNDER, over {hours:.0f} h of samples{older}")
    return Verdict(Status.FAIL, f"{text}; UNDER for a day{older}")


def _presence(reading: Reading, box: Mapping[str, object] | None, now: datetime) -> Row:
    rid, evidence = USE_ROW + reading.name, (str(reading.log),)
    if reading.problem:
        return Row(rid, SECTION, Status.UNKNOWN, f"{reading.name}: {reading.problem}"[:VALUE_CHARS], PRESENCE_TARGET,
                   evidence, f"run `{reading.record}` and fix what it reports")
    return Row(rid, SECTION, Status.PASS, f"{reading.label}: answered; {_day_text(reading, box, now)}; no CPU share "
               "declared", PRESENCE_TARGET, evidence)


def _unread(reading: Reading, target: str, fleet: Fleet, now: datetime) -> Row:
    why = reading.problem or ("its newest measure holds no CPU reading; "
                              + (fleet.problem or "the fleet status holds no 24 h mean for it"))
    return Row(USE_ROW + reading.name, SECTION, Status.UNKNOWN, f"{reading.name}: {why}{_older(reading, now)}"[:VALUE_CHARS],
               target, (str(reading.log), str(fleet.path)), f"run `{reading.record}` or `{fleet_boxes.COMMAND}`; set "
               f"`{KEY}.hosts.{reading.name}.provider_name` when the provider gives the machine another name")


def use_row(reading: Reading, machines: Machines, now: datetime) -> Row:
    """The graded row of one machine, saying which stored CPU readings it does not count, whatever its grade."""
    row = _graded(reading, machines, now)
    if not reading.ignored:
        return row
    return replace(row, value=f"{row.value}; {reading.ignored}"[:VALUE_CHARS], evidence=(*row.evidence, reading.ignored))


def _graded(reading: Reading, machines: Machines, now: datetime) -> Row:
    """One machine against its declared share, or its presence when it declares none."""
    rid, share, box = USE_ROW + reading.name, share_of(reading), box_of(reading, machines.fleet)
    if reading.machine.paused:
        return Row(rid, SECTION, Status.NA, f"{reading.name}: PAUSED: {reading.machine.paused}", "no target: paused")
    if share is None:
        return _presence(reading, box, now)
    target = f"at least {share:.0f} % of its cores in use"
    day = _day_text(reading, box, now)
    verdict = None if reading.problem else (
        _live(reading, share, machines, day, now) or _daily(reading, share, box, now))
    if verdict is None:
        return _unread(reading, target, machines.fleet, now)
    question = _question(reading, box, share, now)
    action = "" if verdict.status is Status.PASS else (
        f"give {reading.name} work it may run, or declare why it rests (`{KEY}.hosts.{reading.name}.paused`)"
        + (f"; {question}" if question else ""))
    return Row(rid, SECTION, verdict.status, verdict.text[:VALUE_CHARS], target,
               (str(reading.log), *((question,) if question else ())), action)


def _line(box: Mapping[str, object]) -> str:
    price = _box_number(box, "eur_per_month")
    return f"{box['name']}: {box.get('server_type') or '?'}, {'?' if price is None else f'{price:.2f}'} EUR/month"


def _owner_unread(box: Mapping[str, object]) -> bool:
    """Whether an owner that could have declared this box was not read (the fleet status names it)."""
    unknown = box.get("unknown")
    return any(isinstance(item, dict) and str(item.get("source")).startswith("owner:")
               for item in (unknown if isinstance(unknown, list) else []))


def _unproven_row(unsure: Sequence[str], evidence: tuple[str, ...]) -> Row:
    return Row(UNDECLARED_ROW, SECTION, Status.UNKNOWN,
               f"{len(unsure)} paid boxes have no role while an owner was not read: {'; '.join(unsure)}"[:VALUE_CHARS],
               UNDECLARED_TARGET, (*evidence, *unsure),
               f"repair the owner's role command, then run `{fleet_boxes.COMMAND}`; delete no box on this reading")


def undeclared_row(fleet: Fleet, names: set[str]) -> Row:
    """The paid boxes nobody declares; ``names`` are the provider names of the measured machines."""
    evidence = (str(fleet.path),)
    if fleet.problem:
        return Row(UNDECLARED_ROW, SECTION, Status.UNMEASURED, fleet.problem[:VALUE_CHARS], UNDECLARED_TARGET, evidence,
                   f"run `{fleet_boxes.COMMAND}`")
    if fleet.projects == 0:
        return Row(UNDECLARED_ROW, SECTION, Status.NA, "no provider project is configured, so there is no paid box",
                   "no target", evidence)
    bare = [box for name, box in fleet.boxes.items() if name not in names and not box.get("declared_role")]
    gap = [_line(box) for box in bare if not _owner_unread(box)]
    if bare and not gap:
        return _unproven_row([_line(box) for box in bare], evidence)
    if not gap:
        return Row(UNDECLARED_ROW, SECTION, Status.PASS, f"0 undeclared of {len(fleet.boxes)} paid boxes",
                   UNDECLARED_TARGET, evidence)
    value = f"{len(gap)} undeclared of {len(fleet.boxes)} paid boxes: {'; '.join(gap)}"
    return Row(UNDECLARED_ROW, SECTION, Status.FAIL, value[:VALUE_CHARS], UNDECLARED_TARGET, (*evidence, *gap),
               "declare each box (its owner's role command under `fleet_status.owners`, or a measured machine with its "
               f"`provider_name` under `{KEY}.hosts`), or delete it")


def use_rows(machines: Machines, now: datetime) -> list[Row]:
    """Every machine's use, then the undeclared boxes; the scheduled watch grades exactly these."""
    found: list[Row] = []
    for reading in machines.readings:
        found += guarded(USE_ROW + reading.name, SECTION, PRESENCE_TARGET, partial(use_row, reading, machines, now))
    names = {reading.machine.provider_name or reading.name for reading in machines.readings}
    return found + guarded(UNDECLARED_ROW, SECTION, UNDECLARED_TARGET, lambda: undeclared_row(machines.fleet, names))


def _rows(inputs: Inputs) -> list[Row]:
    if absent(inputs.repo_root / CONFIG_NAME):
        return []
    machines = read(inputs)
    return memory_free.rows(machines) + use_rows(machines, inputs.now)


def collect(ctx: Context) -> list[Row]:
    """The memory and use rows of the board repository's machines; none where it declares no actor budgets (the
    ``host_actor_budgets`` row says so already)."""
    try:
        return _rows(Inputs(ctx.repo_root, ctx.home, ctx.now, ctx.cost_dir))
    except Exception as exc:  # noqa: BLE001 - a refused config reads one UNKNOWN row naming its cause
        return [unknown_row(BLIND_ROW, SECTION, "the declared machines and their stored measures read", exc)]
