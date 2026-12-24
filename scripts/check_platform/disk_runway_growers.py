"""The grower clauses of ``host_disk_runway`` (plan row f19d): which declared directories fill the disk.

A version-3 sample carries the PRIVATE bytes of each grower this host declared (``scripts/disk_runway_growers.py``):
the bytes no other file shares, so a shared store, a hard-linked cache or an APFS clone is never named as the grower.
Ported from a consumer repository's ``hosts_runway.py`` ("top private growers over 6 h").

- :func:`top_clause`: each grower's least-squares growth over the row's window, fitted on its own measured readings
  (at least ``MIN_SAMPLES`` distinct instants; a ``null`` reading is skipped, never read as 0), the fastest
  :data:`TOP` that grew named in the action of a WARN or FAIL row, so it says WHAT to reclaim. Only the growers the
  newest sample still declares are ranked: one taken out of the growers file is never named for reclaim.
- :func:`unmeasured_clause`: the growers the newest sample could not measure, named in the VALUE whatever the grade,
  because a PASS row prints no action and a grower that stopped being measured must not go unseen.

A newest sample with no growers (none declared any more, or never) adds nothing: the row reads as it did before
growers.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from fractions import Fraction

from disk_runway_format import Sample

#: How many growers the action names.
TOP = 3
GIB = 1024**3
Fit = Callable[[list[tuple[datetime, int]]], Fraction | None]


def grower_points(window: list[Sample], path: str) -> list[tuple[datetime, int]]:
    """One measured reading of ``path`` per distinct instant, oldest first (the last measured one in ledger order)."""
    latest = {sample.at: grower.private_bytes for sample in window for grower in sample.growers
              if grower.path == path and grower.private_bytes is not None}
    return sorted(latest.items())


def grower_rates(window: list[Sample], fit: Fit) -> list[tuple[str, Fraction]]:
    """Every grower of the newest sample (the window's last) with a rate fitted on the whole window (bytes per hour),
    fastest first, ties by path."""
    paths = sorted({g.path for g in window[-1].growers}) if window else []
    rates = [(path, rate) for path in paths if (rate := fit(grower_points(window, path))) is not None]
    return sorted(rates, key=lambda item: (-item[1], item[0]))


def top_clause(window: list[Sample], fit: Fit, min_samples: int) -> str:
    """``top private growers over 6 h: /a +1.20 GiB/h, ...``; ``""`` when the newest sample has no growers."""
    if not window or not window[-1].growers:
        return ""
    rates = grower_rates(window, fit)
    growing = [(path, rate) for path, rate in rates if rate > 0][:TOP]
    if growing:
        return "top private growers over 6 h: " + ", ".join(f"{p} {float(r / GIB):+.2f} GiB/h" for p, r in growing)
    if rates:
        return f"no declared grower grew in private bytes over 6 h ({len(rates)} fitted)"
    return f"no declared grower has {min_samples} measured private readings in the last 6 h"


def unmeasured_clause(newest: Sample) -> str:
    """``; 2 of 5 growers unmeasured in the newest sample, e.g. /x: <reason>``; ``""`` when every one was measured."""
    missed = [g for g in newest.growers if g.private_bytes is None]
    if not missed:
        return ""
    return (f"; {len(missed)} of {len(newest.growers)} growers unmeasured in the newest sample, e.g. "
            f"{missed[0].path}: {missed[0].reason}")
