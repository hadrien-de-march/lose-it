"""One research box's measure, read from the research brain's own box facts file (actor-budgets-2026-12/8b).

The brain of a research repository already measures each of its boxes and writes ``<facts_dir>/<host>.facts.json``
(``actor_budgets.remote.research``). This module only READS that file, with no ssh and no write, and turns it into the
measure document ``actor_budgets_history.compact`` accepts, so the box goes through the same per-host history, ``report
--host`` and board rows as a CI box (``actor_budgets_remote``). The keys it reads:

* ``at``: the Unix time the brain read the box; the measure's ``taken_at``. Past ``max_age_hours`` the file is refused
  (the brain stopped measuring), never recorded as a fresh reading;
* ``free_gib`` and ``used_gib``: the research volume, the box's disk capacity is their sum. ``used_gib`` is also the
  actor's held disk: it counts each block once, and all of that volume is research. It is the figure of the brain's
  exact walk, read at ``folder_unique_at``, or, when no walk ended (``folder_unique_at`` null or absent, the cause in
  ``folder_unique_error``), the file system's own count, read at ``at``;
* ``mem_available_mib`` (null with ``mem_error`` when the brain could not read it): the RAM left;
* ``folder_gib``, ``folder_gib_started`` and ``folder_unmeasured`` (optional): the research folders by ``du``, shown as
  text (``folder_notes``). Until 2026-12-25 their sum was the held disk: it read 830 GiB on a 500 GiB volume;
* ``floor_gib`` (optional): the disk floor the brain keeps free, carried as the host's research floor.

The facts hold no CPU reading and no RAM per job, so the actor's CPUs and RAM read null with that cause, never 0. The
whole research chain on the box is ONE actor: the configured repository, under no agent (runtime ``none``).
"""
from __future__ import annotations

import datetime
import json
from collections.abc import Mapping
from pathlib import Path

from actor_budgets_remote_probe import GIB, SCHEMA, ProbeError

MIB = 1024 ** 2
NAMES_SHOWN = 3
#: What the disk reading is, kept on its history line: a line with another source is another measure.
DISK_SOURCE = "research volume, used"


def _number(facts: Mapping[str, object], key: str, path: Path, required: bool = True) -> float | None:
    value = facts.get(key)
    if isinstance(value, int | float) and not isinstance(value, bool) and value >= 0:
        return float(value)
    if value is None and not required:
        return None
    raise ProbeError(f"{path}: `{key}` must be a non-negative number, found {value!r}")


def load_facts(path: Path) -> dict[str, object]:
    """The facts object of ``path``; a missing, unreadable or non-object file is refused naming it."""
    try:
        facts: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ProbeError(f"{path}: the research brain wrote no facts file for this box") from exc
    except (OSError, ValueError) as exc:
        raise ProbeError(f"{path}: the facts file is unreadable: {exc}") from exc
    if not isinstance(facts, dict):
        raise ProbeError(f"{path}: the facts file must be a JSON object, found {type(facts).__name__}")
    return facts


def measured_at(facts: Mapping[str, object], path: Path, now: datetime.datetime,
                max_age: datetime.timedelta) -> datetime.datetime:
    """The time the brain measured the box; refused when missing, in the future or older than ``max_age``."""
    epoch = _number(facts, "at", path)
    assert epoch is not None
    taken = datetime.datetime.fromtimestamp(epoch, datetime.UTC)
    if taken > now:
        raise ProbeError(f"{path}: `at` is {taken.isoformat(timespec='seconds')}, in the future of {now.isoformat()}")
    age = now - taken
    if age > max_age:
        raise ProbeError(f"{path}: the facts are {age.total_seconds() / 3600:.1f} h old, past the "
                         f"{max_age.total_seconds() / 3600:g} h bound: the research brain stopped measuring this box")
    return taken


def _hours_before(facts: Mapping[str, object], epoch: float) -> float:
    """Hours from ``epoch`` to the time the brain read the box (``measured_at`` has read ``at``)."""
    at = facts.get("at")
    assert isinstance(at, int | float)
    return (at - epoch) / 3600


def volume_used(facts: Mapping[str, object], path: Path, now: datetime.datetime,
                max_age: datetime.timedelta) -> tuple[float, str]:
    """(the research volume's used GiB, its text). A figure of the exact walk is older than ``at``: refused when it is
    itself past ``max_age`` at ``now``, however fresh the facts are. Without a walk the figure is as old as the facts."""
    used, read_at = _number(facts, "used_gib", path), _number(facts, "folder_unique_at", path, required=False)
    assert used is not None
    if read_at is None:
        cause = " ".join(str(facts.get("folder_unique_error") or "no cause recorded").split())
        return used, f"{DISK_SOURCE} {used:.1f} GiB, read with the facts; no exact walk ended: {cause}"
    hours, bound = _hours_before(facts, read_at), max_age.total_seconds() / 3600
    age = (now.timestamp() - read_at) / 3600
    if age > bound:
        raise ProbeError(f"{path}: `used_gib` was read {hours:.1f} h before the facts and is {age:.1f} h old, past the "
                         f"{bound:g} h bound: the box has given no newer reading of its volume")
    return used, f"{DISK_SOURCE} {used:.1f} GiB, read {hours:.1f} h before the facts"


def _unsized(unmeasured: Mapping[object, object]) -> str:
    """The folders with no size under the cause the box recorded: at most ``NAMES_SHOWN`` causes, and names of each."""
    causes: dict[str, list[str]] = {}
    for name, cause in sorted((str(name), cause) for name, cause in unmeasured.items()):
        causes.setdefault(" ".join(str(cause or "no cause recorded").split()), []).append(name)
    shown = []
    for cause, names in list(causes.items())[:NAMES_SHOWN]:
        more = f" and {len(names) - NAMES_SHOWN} more" if len(names) > NAMES_SHOWN else ""
        shown.append(f"{', '.join(names[:NAMES_SHOWN])}{more} ({cause})")
    if others := sum(len(names) for names in list(causes.values())[NAMES_SHOWN:]):
        shown.append(f"{others} more for other causes")
    return f"{len(unmeasured)} folder(s) with no size: {', '.join(shown)}"


def folder_notes(facts: Mapping[str, object]) -> list[str]:
    """The largest research folder and the folders with no size, each with its cause, as text only: ``du`` counts a
    block that copies share once in EACH folder, so these sizes are never added up."""
    folders, unmeasured, started = (facts.get(key) for key in ("folder_gib", "folder_unmeasured", "folder_gib_started"))
    sizes = {str(name): float(size) for name, size in folders.items()
             if isinstance(size, int | float)} if isinstance(folders, dict) else {}
    notes = []
    if sizes:
        largest = max(sizes, key=lambda name: sizes[name])
        since = (f", walk started {_hours_before(facts, started):.1f} h before the facts"
                 if isinstance(started, int | float) else "")
        notes.append(f"largest folder {largest}, {sizes[largest]:.1f} GiB with the blocks it shares{since}")
    if isinstance(unmeasured, dict) and unmeasured:
        notes.append(_unsized(unmeasured))
    return notes


def _totals(facts: Mapping[str, object], path: Path, used: float) -> dict[str, object]:
    free = _number(facts, "free_gib", path)
    mem = _number(facts, "mem_available_mib", path, required=False)
    assert free is not None
    floor = _number(facts, "floor_gib", path, required=False) or 0.0
    disk: dict[str, object] = {"capacity": round(free + used, 1), "free": round(free, 1),
                               "free_bytes": int(free * GIB), "research_floor": floor,
                               "status": "measured", "used": round(used, 1), "used_bytes": int(used * GIB),
                               "left": round(free, 1)}
    ram: dict[str, object] = {"research_floor": 0.0}
    if mem is not None:
        ram["left"] = round(mem * MIB / GIB, 1)
    return {"cpus": {"research_floor": 0.0}, "ram_gib": ram, "disk_gib": disk}


def document(name: str, path: Path, repo: str, now: datetime.datetime,
             max_age: datetime.timedelta) -> dict[str, object]:
    """The measure document of research box ``name`` from its facts file ``path``, its chain charged to ``repo``."""
    facts = load_facts(path)
    taken = measured_at(facts, path, now, max_age)
    used, said = volume_used(facts, path, now, max_age)
    disk: dict[str, object] = {"status": "measured", "private_bytes": int(used * GIB), "net_status": "unmeasured",
                               "source": DISK_SOURCE}
    actor = {"actor": f"{repo} (no agent)", "kind": "repo", "repo": repo, "runtime": "none", "label": "",
             "ai": {"status": "unmeasured"}, "ram_gib": None, "cpus": None, "disk": disk}
    return {
        "schema": SCHEMA, "taken_at": taken.isoformat(timespec="seconds"), "host": name, "ai_hours": None,
        "disk_window": None, "totals": _totals(facts, path, used), "actors": [actor],
        "disk_notes": [said, *folder_notes(facts)],
    }
