"""What is already measured about each machine, read once for the memory, use and watch modules.

Nothing is measured here. A machine's free disk, available RAM and CPUs in use are the host totals of the newest line
of its stored actor-budget history (``actor_budgets_history``), written hourly by ``actor_budgets.py history record``
for this host and by ``actor_budgets_remote.py record`` for the CI and research boxes. The 24 h and 7 d CPU means of a
paid box, its price and whether an owner declares it are in the fleet status document the ``fleet_unused_boxes`` row
reads (``fleet_boxes``). A machine whose newest measure is missing, old, damaged or failed carries the reason in
``Reading.problem``, and no number of it is graded.
"""

from __future__ import annotations

import importlib
import importlib.util
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from check_platform import fleet_boxes
from check_platform.actor_budget_remote_rows import last_attempt
from check_platform.actor_budget_rows import BOARD_RUN
from check_platform.context import parse_instant
from check_platform.machine_config import THIS_HOST, Machine, MachinesConfig, parse

CONFIG_NAME = ".hstack.yaml"
GIB = 1024 ** 3
CI, RESEARCH = "ci", "research"
#: Two samples of a process list can add up to a little over all cores; more than this times the cores is no reading.
MOST_CORES = 1.25
RECORD = "python3 scripts/actor_budgets.py history record"
REMOTE_RECORD = "python3 scripts/actor_budgets_remote.py record --host"


@dataclass(frozen=True)
class Inputs:
    """Where to read, as of when; the board's ``Context`` and the scheduled watch both give one."""

    repo_root: Path
    home: Path
    now: datetime
    cost_dir: Path


@dataclass(frozen=True)
class Sample:
    """The CPUs in use at one measure, in percent of the machine's cores."""

    at: datetime
    percent: float


@dataclass(frozen=True)
class Reading:
    """One machine's newest stored measure. ``problem`` says why there is none to grade."""

    name: str
    kind: str  #: ``this_host``, ``ci`` or ``research``
    machine: Machine
    log: Path
    problem: str = ""
    label: str = ""  #: the host name the measure recorded
    at: datetime | None = None
    totals: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    samples: tuple[Sample, ...] = ()
    impossible: tuple[str, ...] = ()  #: the CPU readings of the last 7 days that are none, oldest first

    @property
    def ignored(self) -> str:
        """What the row says of the readings it does not count; ``""`` when there is none."""
        return (f"{len(self.impossible)} impossible CPU reading(s) ignored, newest {self.impossible[-1]}"
                if self.impossible else "")

    @property
    def record(self) -> str:
        return RECORD if self.kind == THIS_HOST else f"{REMOTE_RECORD} {self.name}"

    def total(self, resource: str, key: str) -> float | None:
        return number(self.totals.get(resource, {}).get(key))


@dataclass(frozen=True)
class Fleet:
    """The stored fleet status: its boxes by name, or why it cannot be used."""

    path: Path
    boxes: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    projects: int | None = None
    problem: str = ""


@dataclass(frozen=True)
class Machines:
    config: MachinesConfig
    readings: tuple[Reading, ...]
    fleet: Fleet
    host_disk_floor_gib: float


def number(value: object) -> float | None:
    """A finite number, else None; a bool is none."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _totals(line: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    totals = line.get("totals")
    if not isinstance(totals, dict):
        return {}
    return {str(key): cell for key, cell in totals.items() if isinstance(cell, dict)}


def _samples(lines: Sequence[Mapping[str, object]], since: datetime) -> tuple[tuple[Sample, ...], tuple[str, ...]]:
    """(the CPU use of every stored line that measured it, so a time under may be as long as the history; the readings
    since ``since`` of more than :data:`MOST_CORES` times the machine's cores, which are no samples)."""
    parse_time = importlib.import_module("actor_budgets_history").parse_time
    found, impossible = [], []
    for line in lines:
        cell, when = _totals(line).get("cpus", {}), parse_time(line.get("taken_at"))
        used, cores = number(cell.get("used")), number(cell.get("capacity"))
        if when is None or used is None or not cores:
            continue
        if used <= MOST_CORES * cores:
            found.append(Sample(when, 100 * used / cores))
        elif when >= since:
            impossible.append(f"{used:.0f} of {cores:.0f} cores at {when.isoformat(timespec='minutes')}")
    return tuple(found), tuple(impossible)


def _failed(attempt: Mapping[str, object] | None, newest: object) -> str:
    """The error of a newest attempt that stored no measure. A partial one that did store it (its folder sizes were
    incomplete) carries that measure's own time: the totals it stored are a reading."""
    if attempt is None or attempt.get("ok") is True or (newest is not None and attempt.get("taken_at") == newest):
        return ""
    return f"the newest attempt failed: {attempt.get('error') or 'no error text recorded'}"


def read_machine(name: str, kind: str, config: MachinesConfig, log: Path, last: Path | None,
                 now: datetime) -> Reading:
    """The newest stored measure of one machine, or the reason it is none."""
    history = importlib.import_module("actor_budgets_history")
    machine = config.of(name)
    try:
        lines, unreadable = history.scan(log)
    except (history.HistoryError, OSError) as exc:
        return Reading(name, kind, machine, log, f"{type(exc).__name__}: {exc}")
    newest = lines[-1] if lines else {}
    at = history.parse_time(newest.get("taken_at"))
    problem = _failed(last_attempt(last), newest.get("taken_at")) if last is not None else ""
    if unreadable:
        problem = problem or f"unreadable history line(s) {', '.join(map(str, unreadable[:10]))} in {log}"
    elif at is None:
        problem = problem or f"no measure was ever recorded in {log}"
    elif at > now + BOARD_RUN:
        problem = problem or f"the newest measure is dated {at.isoformat()}, after now"
    elif now - at > timedelta(hours=config.max_age_hours):
        age = (now - at).total_seconds() / 3600
        problem = problem or f"the newest measure is {age:.1f} h old, over {config.max_age_hours:g} h"
    return Reading(name, kind, machine, log, problem, str(newest.get("host") or name), at, _totals(newest),
                   *_samples(lines, now - timedelta(days=7)))


def read_fleet(inputs: Inputs) -> Fleet:
    """The stored fleet status, at most :data:`fleet_boxes.MAX_AGE` old."""
    path = inputs.cost_dir / fleet_boxes.STATE
    if not path.exists():
        return Fleet(path, problem=f"no fleet status in {path}")
    doc = fleet_boxes._document(path)
    age = inputs.now - parse_instant(str(doc["generated_at"]))
    rows, totals = doc["rows"], doc["totals"]
    projects = totals.get("projects") if isinstance(totals, dict) else None
    if age > fleet_boxes.MAX_AGE:
        return Fleet(path, problem=f"the fleet status is {age.total_seconds() / 3600:.1f} h old")
    fleet_boxes._verdicts(doc, path)  # refuses a row that is not an object with a name
    boxes = {str(row["name"]): row for row in rows} if isinstance(rows, list) else {}
    return Fleet(path, boxes, projects if isinstance(projects, int) else None)


def _fleet(inputs: Inputs) -> Fleet:
    try:
        return read_fleet(inputs)
    except Exception as exc:  # noqa: BLE001 - said on the rows that need it; the measured machines still grade
        return Fleet(inputs.cost_dir / fleet_boxes.STATE, problem=f"{type(exc).__name__}: {exc}")


def box_of(reading: Reading, fleet: Fleet) -> Mapping[str, object] | None:
    """The machine's own row of the fleet status, by its provider name."""
    return fleet.boxes.get(reading.machine.provider_name or reading.name)


def absent(config: Path) -> str:
    """Why no machine is measured from this checkout, or ``""``."""
    for name in ("actor_budgets", "actor_budgets_remote"):
        if importlib.util.find_spec(name) is None:
            return f"this checkout does not ship the measure history reader (`{name}` is missing)"
    if not config.is_file():
        return f"{config} does not exist, so no machine is declared here"
    if "actor_budgets" not in importlib.import_module("actor_resources_config")._load_yaml(config):
        return f"{config} declares no `actor_budgets:` block, so no machine is measured from here"
    return ""


def load_config(config: Path) -> tuple[MachinesConfig, object, object]:
    """(the machines block, the host's budgets, the remote hosts or None); a malformed block raises naming its key."""
    resources = importlib.import_module("actor_resources_config")
    _layout, budgets = importlib.import_module("actor_budgets").load(config)
    loaded = importlib.import_module("actor_budgets_remote").load_optional(config)
    remote = None if loaded is None else loaded[1]
    known = {THIS_HOST, *(host.name for host in (remote.hosts if remote is not None else ()))}
    block = resources._mapping(resources._load_yaml(config).get("actor_budgets"), "actor_budgets", config)
    return parse(block.get("machines"), config, known), budgets, remote


def read(inputs: Inputs) -> Machines:
    """Every machine's newest stored measure and the stored fleet status."""
    path = inputs.repo_root / CONFIG_NAME
    config, budgets, remote = load_config(path)
    history = importlib.import_module("actor_budgets_history")
    log = history.history_path(budgets.history.path, os.environ, inputs.home)  # type: ignore[attr-defined]
    readings = [read_machine(THIS_HOST, THIS_HOST, config, log, None, inputs.now)]
    for host in remote.hosts if remote is not None else ():  # type: ignore[attr-defined]
        readings.append(read_machine(host.name, RESEARCH if host.facts else CI, config,
                                     remote.history(host.name, inputs.home),  # type: ignore[attr-defined]
                                     remote.last(host.name, inputs.home), inputs.now))  # type: ignore[attr-defined]
    raw = importlib.import_module("actor_resources_config")._load_yaml(path).get("host_disk")
    floor = number(raw.get("floor_gib")) if isinstance(raw, dict) else None
    return Machines(config, tuple(readings), _fleet(inputs), floor or 0.0)
