"""``host`` section: the CPU floor this host's compute pool keeps free for work outside it.

Heavy work that runs outside the pool can only count on those CPUs if the pool's live config reserves them. No sync or
runtime install writes that file, so a hand edit is what would lose the floor, and nothing else would notice: the pool
keeps admitting, just past it. A consumer with no floor declared reads NA.
"""

from __future__ import annotations

import json
from pathlib import Path

from check_platform.context import Context, guarded
from check_platform.rows import MeasureError, Row, Status

SECTION = "host"
PLACE = 10
ROW = "host_pool_reserve"
#: ``host-compute``'s default config, under the home directory.
CONFIG = Path(".config", "hstack", "compute-pool.json")


def _read(ctx: Context) -> tuple[int, int, object]:
    """``(capacity CPUs, reserved CPUs, reserve_classes or None when absent)`` from the live config."""
    path = ctx.home / CONFIG
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        return int(row["capacity"]["cpu"]), int(row["reserve"]["cpu"]), row.get("reserve_classes")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc


def _row(ctx: Context, floor: int, target: str) -> Row:
    path = ctx.home / CONFIG
    capacity, reserved, classes = _read(ctx)
    value = f"{reserved} of {capacity} CPUs reserved, reserve_classes {classes}"
    if reserved >= floor and classes == []:
        return Row(ROW, SECTION, Status.PASS, value, target, (str(path),))
    return Row(ROW, SECTION, Status.FAIL, value, target, (str(path),),
               action=f"restore reserve.cpu >= {floor} and reserve_classes [] in {path}, then run host-compute "
                      "reconcile-config on an empty queue (docs/host_compute_pool.md)")


def collect(ctx: Context) -> list[Row]:
    floor = ctx.board.host_pool_min_reserve_cpu
    if floor is None:
        return [Row(ROW, SECTION, Status.NA, "no floor declared: check_platform.host_pool_min_reserve_cpu is unset",
                    "no target")]
    target = f"the live pool reserves at least {floor} CPUs and no class may draw on them"
    return guarded(ROW, SECTION, target, lambda: _row(ctx, floor, target))
