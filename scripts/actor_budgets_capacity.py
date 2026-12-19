"""Capacity-share budgets of the remote CI hosts and the generated block they go in (actor-budgets-2026-12/8c).

OPERATOR 2026-12-10 16:43 Paris, "Capacity now, peak on 12-17" (DECIDED on hstack#5607, comment 7591556439): a CI box's
runner actors each get an equal share of the box's RAM, CPUs and disk now, and ``actor_budgets_rebase.py`` re-bases them
to the 7-day measured peak x 1.5 on 2026-12-17. Both write ``actor_budgets.remote.budgets`` of ``.hstack.yaml`` between
the two marker lines below, and nothing else of that file.

The runner actors of a host are the repo x none rows its newest history line holds (``other processes`` is no actor
with a budget). A share is the capacity divided by their count, rounded DOWN to a tenth, so the shares never sum above
the box. A resource the host's newest measure holds no capacity for gets no budget, never 0.
"""
from __future__ import annotations

import json
import math
from collections.abc import Mapping

#: The resources of a CI box a runner is budgeted for; the box's ``totals`` hold their capacity under these keys.
CAPACITY_RESOURCES = ("ram_gib", "cpus", "disk_gib")
RULING = "https://github.com/hadrien-de-march/hstack/issues/5607#issuecomment-7591556439"
BEGIN = "    # BEGIN generated remote budgets (scripts/actor_budgets_capacity.py, scripts/actor_budgets_rebase.py)"
END = "    # END generated remote budgets"
Budgets = dict[str, dict[str, dict[str, object]]]


class CapacityError(Exception):
    """A history or a config could not be used; the message names what is wrong."""


def runner_repos(line: Mapping[str, object]) -> list[str]:
    """The repos of the runner actors (``repo`` kind, runtime ``none``) of one history line, sorted."""
    rows = line.get("actors")
    found = {str(row.get("repo")) for row in rows if isinstance(row, dict) and row.get("kind") == "repo"
             and row.get("runtime") == "none" and row.get("repo")} if isinstance(rows, list) else set()
    return sorted(found)


def capacity_of(line: Mapping[str, object]) -> dict[str, float]:
    """The box's capacity per resource from the totals of one history line; a resource with none is left out."""
    totals = line.get("totals")
    found: dict[str, float] = {}
    for name in CAPACITY_RESOURCES:
        cell = totals.get(name) if isinstance(totals, dict) else None
        value = cell.get("capacity") if isinstance(cell, dict) else None
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
            found[name] = float(value)
    return found


def floor_tenth(value: float) -> float:
    return math.floor(round(value * 10, 6)) / 10


def ceil_tenth(value: float) -> float:
    return math.ceil(round(value * 10, 6)) / 10


def capacity_shares(line: Mapping[str, object]) -> dict[str, dict[str, float]]:
    """``{repo: {resource: share}}``: the capacity of the line's box split equally over its runner actors."""
    repos, capacity = runner_repos(line), capacity_of(line)
    if not repos:
        return {}
    return {repo: {name: floor_tenth(value / len(repos)) for name, value in capacity.items()} for repo in repos}


def entry(limits: Mapping[str, float], basis: str) -> dict[str, object]:
    """One budget entry: its limits (a limit of 0 or less is dropped), ``basis`` and ``decided``."""
    held: dict[str, object] = {name: limits[name] for name in CAPACITY_RESOURCES if limits.get(name, 0) > 0}
    if not held:
        raise CapacityError(f"an entry with basis {basis!r} budgets no resource")
    return {**held, "basis": basis, "decided": RULING}


def render(budgets: Budgets) -> str:
    """The marked block, ``    budgets:`` and the entries under it; ``{}`` when no host has an entry."""
    lines = [BEGIN]
    if not budgets:
        lines.append("    budgets: {}")
    else:
        lines.append("    budgets:")
        for host in sorted(budgets):
            lines.append(f"      {host}:")
            for repo in sorted(budgets[host]):
                lines.append(f"        {repo}:")
                lines.append("          none:")
                lines.extend(f"            {key}: {json.dumps(value)}" for key, value in budgets[host][repo].items())
    lines.append(END)
    return "\n".join(lines) + "\n"


def replace_block(text: str, block: str) -> str:
    """``text`` with the one marked block replaced; a file without exactly one marker pair is refused."""
    if text.count(BEGIN) != 1 or text.count(END) != 1 or text.index(BEGIN) > text.index(END):
        raise CapacityError("`.hstack.yaml` must hold exactly one BEGIN and one END generated remote budgets marker "
                            "line, BEGIN first")
    head, rest = text.split(BEGIN, 1)
    tail = rest.split(END, 1)[1]
    return head + block.rstrip("\n") + tail


def capacity_budgets(newest_by_host: Mapping[str, Mapping[str, object]], day: str) -> Budgets:
    """Every host's runner actors at their capacity share, with the basis of ``day`` (``2026-12-10``)."""
    found: Budgets = {}
    for host, line in newest_by_host.items():
        shares = capacity_shares(line)
        if shares:
            found[host] = {repo: entry(limits, f"capacity share of {host}, {day}: the box's RAM, CPUs and disk "
                                       f"split equally over its {len(shares)} runner actor(s)")
                           for repo, limits in shares.items()}
    return found
