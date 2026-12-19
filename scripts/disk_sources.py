#!/usr/bin/env python3
"""Every source that fills a host's disk: measured in private bytes, reconciled to the volume, ranked for reclaim.

    disk_sources.py census   [--host H]... [--budget-seconds 600] [--walk-seconds 20] [--max-walk-seconds 600]
                             [--top 25]
    disk_sources.py optimize [--host H]... [--horizon 24]
    (both: [--catalog FILE] [--state ~/.hstack/disk-sources] [--home ~] [--json])

- ``census``: one line per host, every source in PRIVATE bytes with its class, owner and measured rate, reconciled
  to the volume's used bytes, the residual named (``disk_sources_census``); appended to ``<state>/readings.jsonl``.
  ``--json`` gives each host's whole line and its ``rows`` (every source, its class, owner and rate status; never
  cut to ``--top``). A source that could not be read whole is named on stderr with its host and reason.
- ``optimize``: the catalogue's standard optimizations sized on the newest census and ranked by GiB per AI %
  (``disk_sources_optimize``); writes nothing.

The catalogue (``disk_sources_config``): ``--catalog``, else ``<state>/catalog.json``, else the shipped generic default.
Standard library only; the census lowers its own CPU and disk priority first. Nothing here deletes, moves or
compresses a file: the tool measures and ranks, and the executors it names apply. Exit 0 on success; 1 when a host
could not be read or the catalogue or history is malformed (named on stderr; the other hosts are still written); 2 on
bad arguments; 3 when every host was read but a source could not be read whole (unreadable entries, a lower bound, an
incomplete listing, a source past its own bound, or one not reached before the census budget ran out; each named on
stderr, the census still written).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from typing import Any

import disk_sources_census as census_mod
import disk_sources_config as config
import disk_sources_history as history
import disk_sources_local as local
import disk_sources_optimize as optimize_mod
import disk_sources_table as table

KEEP_DAYS = 30  # A month of hourly lines; the history is a disk source too and trims itself.
PARTIAL_EXIT = 3
#: The reasons a source was not read whole this census: unreadable entries, a listing cut short, a source past its
#: own bound, or one the census budget ran out before (``not reached``, its last reading carried or null).
READ_ERRORS = ("unreadable", "incomplete", "top files bound ", "walk bound ", local.NOT_REACHED)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("command", choices=("census", "optimize"))
    parser.add_argument("--catalog", default=None, help="the catalogue (default: <state>/catalog.json, else shipped)")
    parser.add_argument("--state", default=None, help=f"the state folder (default: {config.DEFAULT_STATE})")
    parser.add_argument("--home", default=None, help="the home folder `~` stands for (default: this user's)")
    parser.add_argument("--host", action="append", default=None, help="a host of the catalogue (repeatable)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--top", type=int, default=25)
    parser.add_argument("--budget-seconds", type=float, default=600.0)
    parser.add_argument("--walk-seconds", type=float, default=20.0)
    parser.add_argument("--max-walk-seconds", type=float, default=600.0)
    parser.add_argument("--horizon", type=float, default=24.0, help="optimize: hours a stopped rise is counted over")
    parser.add_argument("--window-hours", type=float, default=history.DEFAULT_WINDOW_H)
    parser.add_argument("--min-span-hours", type=float, default=history.DEFAULT_MIN_SPAN_H)
    return parser


class Run:
    """One invocation: the catalogue, its state folder, the hosts asked for and the history read once."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        home = args.home or os.path.expanduser("~")
        self.state = config.state_dir(args.state, home)
        self.catalog = config.load(config.catalog_path(args.catalog, self.state), home)
        unknown = [name for name in args.host or [] if name not in self.catalog.hosts]
        if unknown:
            declared = sorted(self.catalog.hosts)
            raise config.CatalogError(f"{self.catalog.path}: no host {unknown} (declared: {declared})")
        self.hosts = [self.catalog.hosts[name] for name in (args.host or self.catalog.hosts)]
        self.lines = history.read_lines(self.state / history.READINGS)

    def rows_of(self, line: dict[str, Any]) -> list[dict[str, Any]]:
        found = census_mod.rates(line, self.lines, self.args.window_hours, self.args.min_span_hours)
        return census_mod.rows(self.catalog, line, found)

    def emit(self, documents: list[Any], tables: list[str]) -> None:
        print(json.dumps(documents, ensure_ascii=False, indent=1) if self.args.json else "\n\n".join(tables))


def _read_errors(line: dict[str, Any]) -> int:
    """Name on stderr every source of ``line`` whose reading failed to read its tree whole; their count."""
    found = 0
    for name, reading in line["sources"].items():
        reason = str(reading.get("reason") or "")
        if reason.startswith(READ_ERRORS):
            print(f"disk_sources census: host {line['host']}: source {name}: {reason}", file=sys.stderr)
            found += 1
    return found


def _census(run: Run) -> int:
    priority = local.lower_priority()
    budget = local.Budget(run.args.walk_seconds, run.args.max_walk_seconds, run.args.budget_seconds)
    documents, tables, failed, partial = [], [], 0, 0
    for host in run.hosts:
        try:
            line = census_mod.take(host, run.lines, budget, datetime.now(UTC))
        except (OSError, ValueError) as exc:
            print(f"disk_sources census: host {host.name}: {exc}", file=sys.stderr)
            failed += 1
            continue
        line["walk"]["priority"] = priority
        history.append_line(run.state / history.READINGS, line)
        run.lines.append(line)
        partial += _read_errors(line)
        rows = run.rows_of(line)
        documents.append({**line, "rows": rows})
        tables.append(table.census(rows, line["reconcile"], host.label, run.args.top))
    history.trim(run.state / history.READINGS, KEEP_DAYS, datetime.now(UTC).timestamp())
    run.emit(documents, tables)
    return 1 if failed else PARTIAL_EXIT if partial else 0


def _optimize(run: Run) -> int:
    documents, tables, missing = [], [], 0
    for host in run.hosts:
        line = history.latest(run.lines, host.name)
        if line is None:
            print(f"disk_sources optimize: {run.state / history.READINGS}: no census of host {host.name} yet; "
                  f"run `disk_sources.py census --host {host.name}`", file=sys.stderr)
            missing += 1
            continue
        ranked = optimize_mod.ranked(run.catalog.optimizations, run.rows_of(line), run.args.horizon)
        documents.append({"host": host.name, "census_at": line["at"], "horizon_h": run.args.horizon,
                          "optimizations": ranked})
        tables.append(table.optimizations(ranked, host.label, run.args.horizon))
    run.emit(documents, tables)
    return 1 if missing else 0


COMMANDS = {"census": _census, "optimize": _optimize}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return COMMANDS[args.command](Run(args))
    except (config.CatalogError, history.HistoryError) as exc:
        print(f"disk_sources {args.command}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
