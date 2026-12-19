"""One research box's measure, read from the research brain's own box facts file (actor-budgets-2026-12/8b).

The brain of a research repository already measures each of its boxes and writes ``<facts_dir>/<host>.facts.json``
(``actor_budgets.remote.research``). This module only READS that file, with no ssh and no write, and turns it into the
measure document ``actor_budgets_history.compact`` accepts, so the box goes through the same per-host history, ``report
--host`` and board rows as a CI box (``actor_budgets_remote``). The keys it reads:

* ``at``: the Unix time the brain read the box; the measure's ``taken_at``. Past ``max_age_hours`` the file is refused
  (the brain stopped measuring), never recorded as a fresh reading;
* ``free_gib`` and ``used_gib``: the root file system, the box's disk capacity is their sum;
* ``mem_available_mib`` (null with ``mem_error`` when the brain could not read it): the RAM left;
* ``folder_gib`` with ``folder_gib_complete`` and ``folder_unmeasured``: the research folders' GiB, summed as the
  actor's held disk only when the brain measured every folder (a partial sum is a lower bound, so it is unmeasured
  here, never a smaller number);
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


def folders_gib(facts: Mapping[str, object]) -> float | None:
    """The research folders' summed GiB, None unless the brain measured every one (a partial sum is not a reading)."""
    folders = facts.get("folder_gib")
    unmeasured = facts.get("folder_unmeasured")
    if facts.get("folder_gib_complete") is not True or not isinstance(folders, dict) or unmeasured:
        return None
    sizes = list(folders.values())
    if any(not isinstance(size, int | float) or isinstance(size, bool) or size < 0 for size in sizes):
        return None
    return float(sum(sizes))


def _totals(facts: Mapping[str, object], path: Path, held: float | None) -> dict[str, object]:
    free, used = _number(facts, "free_gib", path), _number(facts, "used_gib", path)
    mem = _number(facts, "mem_available_mib", path, required=False)
    assert free is not None and used is not None
    floor = _number(facts, "floor_gib", path, required=False) or 0.0
    disk: dict[str, object] = {"capacity": round(free + used, 1), "free": round(free, 1),
                               "free_bytes": int(free * GIB), "research_floor": floor,
                               "status": "measured" if held is not None else "unmeasured"}
    if held is not None:
        disk.update({"used": round(held, 1), "used_bytes": int(held * GIB), "left": round(free, 1)})
    ram: dict[str, object] = {"research_floor": 0.0}
    if mem is not None:
        ram["left"] = round(mem * MIB / GIB, 1)
    return {"cpus": {"research_floor": 0.0}, "ram_gib": ram, "disk_gib": disk}


def document(name: str, path: Path, repo: str, now: datetime.datetime,
             max_age: datetime.timedelta) -> dict[str, object]:
    """The measure document of research box ``name`` from its facts file ``path``, its chain charged to ``repo``."""
    facts = load_facts(path)
    taken = measured_at(facts, path, now, max_age)
    held = folders_gib(facts)
    disk: dict[str, object] = ({"status": "measured", "private_bytes": int(held * GIB), "net_status": "unmeasured"}
                               if held is not None else {"status": "unmeasured", "net_status": "unmeasured"})
    actor = {"actor": f"{repo} (no agent)", "kind": "repo", "repo": repo, "runtime": "none", "label": "",
             "ai": {"status": "unmeasured"}, "ram_gib": None, "cpus": None, "disk": disk}
    measure: dict[str, object] = {
        "schema": SCHEMA, "taken_at": taken.isoformat(timespec="seconds"), "host": name, "ai_hours": None,
        "disk_window": None, "totals": _totals(facts, path, held), "actors": [actor],
    }
    if held is None:
        measure["unmeasured"] = {"disk_gib": f"{path.name}: incomplete or invalid folder sizes; "
                                 f"folder_unmeasured={facts.get('folder_unmeasured')!r}, "
                                 f"folder_gib_complete={facts.get('folder_gib_complete')!r}"}
    return measure


def disk_errors(measure: Mapping[str, object]) -> list[str]:
    """The cause of an incomplete folder reading of ``document``'s result, empty when the disk was measured."""
    unmeasured = measure.get("unmeasured")
    cause = unmeasured.get("disk_gib") if isinstance(unmeasured, dict) else None
    return [str(cause)] if cause else []
