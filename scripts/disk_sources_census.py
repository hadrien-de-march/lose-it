"""The census of ``disk_sources.py``: one line per host with every source, its reconciliation, its class and its rate.

**Reconciliation** (the accuracy KPI). The sources are a partition of the volume, so ``used - sum(sources)`` is what the
census does not explain. Three figures, never one:

- ``unattributed_gib``: the volume's used bytes less the sum of the measured sources' PRIVATE bytes;
- ``shared_upper_gib``: half of the measured sources' ``apparent - private``, an UPPER bound of what their clones
  occupy once (no source owns cloned bytes privately, yet they are on the disk);
- ``residual_gib``: ``unattributed - shared_upper`` floored at 0, what sharing does not explain (unmeasured sources,
  snapshots, file-system metadata).

A negative ``unattributed_gib`` means a method counted shared bytes in full: it is reported as over-counted, never
clipped. **Class**: the catalogue's first matching rule; a source with none is UNCLASSED and named. **Rate**: measured
from this tool's own history (``disk_sources_history.rate``); with no two readings the source is UNRATED, never 0.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Final

import disk_sources_config as config
import disk_sources_history as history
import disk_sources_local as local

STALE_H: Final = 24.0  # A reading older than a day is shown stale.


def _last_sources(lines: list[dict[str, Any]], host: str) -> dict[str, dict[str, Any]]:
    newest = history.latest(lines, host)
    return dict(newest["sources"]) if newest else {}


def take(host: config.Host, lines: list[dict[str, Any]], budget: local.Budget, now: datetime) -> dict[str, Any]:
    """One census line of ``host`` (not yet appended). ``lines`` is the history read so far."""
    stamp, started = history.stamp(now), time.monotonic()
    sources = local.census(host, _last_sources(lines, host.name), budget, stamp)
    line = {"at": stamp, "at_epoch": now.timestamp(), "host": host.name, "volume": local.volume(host),
            "sources": sources, "walk": {"wall_s": round(time.monotonic() - started, 1)}}
    line["reconcile"] = reconcile(line)
    return line


def _totals(readings: dict[str, dict[str, Any]]) -> dict[str, Any]:
    measured = {name: r for name, r in readings.items() if r.get("gib") is not None}
    total = sum(float(r["gib"]) for r in measured.values())
    apparent = sum(float(r.get("apparent_gib") if r.get("apparent_gib") is not None else r["gib"])
                   for r in measured.values())
    return {"sources": len(readings), "measured": len(measured), "measured_gib": round(total, 3),
            "apparent_gib": round(apparent, 3), "unmeasured": sorted(set(readings) - set(measured)),
            "carried": sum(1 for r in measured.values() if r.get("carried")),
            "lower_bounds": sum(1 for r in measured.values() if not history.exact(r)),
            "methods": sorted({str(r.get("method")) for r in measured.values()})}


def reconcile(line: dict[str, Any]) -> dict[str, Any]:
    """The reconciliation of a census line to its volume (the module docstring's three figures)."""
    out = _totals(line["sources"])
    used = line["volume"].get("used_gib")
    if used is None:
        return {**out, "residual_gib": None, "why": "the volume's used bytes could not be read"}
    unattributed = float(used) - out["measured_gib"]
    shared = max(0.0, (out["apparent_gib"] - out["measured_gib"]) / 2)
    residual = max(0.0, unattributed - shared) if unattributed >= 0 else unattributed
    kind = "unexplained" if unattributed >= 0 else "over-counted: a method counts shared bytes in full"
    return {**out, "used_gib": round(float(used), 3), "unattributed_gib": round(unattributed, 3),
            "shared_upper_gib": round(shared, 3), "residual_gib": round(residual, 3),
            "residual_share": round(residual / float(used), 4) if used else None, "kind": kind}


def rates(line: dict[str, Any], lines: list[dict[str, Any]], window_h: float,
          min_span_h: float) -> dict[str, dict[str, Any]]:
    """{source: {net, gross, basis}} for every source with a measured rate; an UNRATED source is absent."""
    series = history.series(lines, str(line["host"]))
    out: dict[str, dict[str, Any]] = {}
    for name in line["sources"]:
        found = history.rate(series.get(name, []), float(line["at_epoch"]), window_h, min_span_h)
        if found is not None:
            out[name] = {"net": round(found.net, 4), "gross": round(found.gross, 4), "basis": found.basis}
    return out


def _age_h(line: dict[str, Any], reading: dict[str, Any]) -> float | None:
    """Hours since the reading's bytes were read: ``as_of``, or the attempt that gave a lower bound (never stamped)."""
    when = reading.get("as_of") or (reading.get("attempted_at") if reading.get("gib") is not None else None)
    return None if not when else (float(line["at_epoch"]) - history.epoch(when)) / 3600


def _row(catalog: config.Catalog, line: dict[str, Any], name: str, rate: dict[str, Any] | None) -> dict[str, Any]:
    reading = line["sources"][name]
    klass, owner = catalog.classify(name)
    age = _age_h(line, reading)
    return {"source": name, "host": line["host"], "gib": reading.get("gib"),
            "apparent_gib": reading.get("apparent_gib"),
            "rate": None if rate is None else rate["net"], "gross": None if rate is None else rate["gross"],
            "rate_basis": "UNRATED: fewer than two readings" if rate is None else rate["basis"], "class": klass,
            "owner": owner, "method": reading.get("method"), "age_h": None if age is None else round(age, 1),
            "carried": bool(reading.get("carried")), "reason": reading.get("reason"),
            "stale": bool(age is not None and age > STALE_H),
            "lower_bound": reading.get("gib") is not None and not history.exact(reading),  # older partials too
            "private_bytes": reading.get("private_bytes")}


def rows(catalog: config.Catalog, line: dict[str, Any], found: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per source: name, GiB, rate, class, owner, method, age; the largest first, unmeasured last."""
    out = [_row(catalog, line, name, found.get(name)) for name in line["sources"]]
    return sorted(out, key=lambda row: (row["gib"] is None, -(row["gib"] or 0.0), row["source"]))

