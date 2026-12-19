#!/usr/bin/env python3
"""One hourly disk-runway sample, taken by a tick that already runs on the host of the board.

    disk_runway_tick.py [--config scripts/check_platform/config.json] [--min-age-minutes 55] [--max-seconds 30]

``disk_runway_record.py`` appends the samples the board row ``host_disk_runway`` grades and asks to run hourly, but
nothing scheduled it, so on 2026-11-27 the row read UNMEASURED on the host that runs the board. The merge-janitor
tick (``merge-janitor-tick.sh``, every few minutes) calls this helper from its own clone of ``main`` wherever
``check_platform.disk_runway_ledger`` is set. No new timer is installed: the cadence is that tick's.

- The ledger is the one the board reads: ``disk_runway_ledger`` of the board's own rendered config, read through the
  board's own loader (``check_platform.config.load``). There is no second default.
- When this host's newest sample stamped at or before now is younger than ``--min-age-minutes`` (55: hourly, with
  the tick's period as slack), nothing is recorded. A sample stamped after now is not recent: the board excludes it
  too, so it never holds back a write.
- Otherwise it runs ``disk_runway_record.main(["--ledger", <ledger>])``, the recorder's own defaults for the volume
  and the floor.

Exit status: 0 when a sample was recorded, was not due, or the key is unset. 1 when the config is refused, when the
ledger cannot be read (nothing is recorded then: an unknown history is never read as an empty one), or when it holds
a malformed line, each one named even when no sample is due. Else the recorder's own non-zero status. Each failure
is printed on stderr naming the config or the ledger. 2 for a bad argument. The tick reports a failure by logging it
and goes on: a sampling error never fails the merge sweep. ``--max-seconds`` arms SIGALRM, whose default action ends
the process, so a run is bounded.
"""

from __future__ import annotations

import argparse
import signal
import socket
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import disk_runway_record
from check_platform.config import CONFIG_PATH, BoardConfigError, load
from disk_runway_format import read_ledger_bytes, records, resolve_path

PREFIX = "disk_runway_tick"
#: Hourly, with the period of the calling tick (about 5 minutes) as slack.
DEFAULT_MIN_AGE_MINUTES = 55
Recorder = Callable[[Sequence[str]], int]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="disk_runway_tick.py", description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="the rendered board config")
    parser.add_argument("--min-age-minutes", type=int, default=DEFAULT_MIN_AGE_MINUTES, choices=range(1, 1441),
                        metavar="1..1440", help="skip while the newest sample of this host is younger")
    parser.add_argument("--max-seconds", type=int, default=30, choices=range(1, 601), metavar="1..600",
                        help="the wall-clock bound of this run (SIGALRM)")
    return parser


def newest_own_sample(ledger: str, host: str, now: datetime) -> tuple[datetime | None, bool]:
    """The newest instant of a sample of ``host`` in ``ledger`` stamped at or before ``now`` (``None`` when there is
    no ledger or no such sample), and whether a malformed record was named. A later stamp is skipped and named on
    stderr, as the board leaves it unfitted.

    A malformed record is not a sample: it is named here on stderr with its line, so a tick with no sample due still
    reports it, and it never blocks a due sample.
    """
    data = read_ledger_bytes(resolve_path(ledger, file=True))
    if data is None:
        return None, False
    newest: datetime | None = None
    malformed = False
    for record in records(data):
        sample = record.sample
        if sample is None:
            print(f"{PREFIX}: {ledger} line {record.number} is malformed: {record.error}", file=sys.stderr)
            malformed = True
            continue
        if sample.host != host:
            continue
        if sample.at > now:
            print(f"{PREFIX}: {ledger} line {record.number} is stamped {sample.at.isoformat()}, after "
                  f"{now.isoformat()}; it does not count as recent", file=sys.stderr)
        elif newest is None or sample.at > newest:
            newest = sample.at
    return newest, malformed


def main(argv: Sequence[str] | None = None, now: datetime | None = None,
         record: Recorder = disk_runway_record.main) -> int:
    ns = _parser().parse_args(argv)
    signal.alarm(int(ns.max_seconds))
    try:
        return _run(ns, now or datetime.now(UTC), record)
    finally:
        signal.alarm(0)  # a caller in the same process (a test) must not inherit the alarm


def _run(ns: argparse.Namespace, now: datetime, record: Recorder) -> int:
    """Read the ledger the board reads, then sample when due."""
    try:
        ledger = load(ns.config).disk_runway_ledger
    except (BoardConfigError, OSError, ValueError) as exc:
        print(f"{PREFIX}: no sample: the board config {ns.config} is refused: {exc}", file=sys.stderr)
        return 1
    if ledger is None:
        print(f"{PREFIX}: check_platform.disk_runway_ledger is unset in {ns.config}; nothing to record")
        return 0
    return sample_if_due(ledger, int(ns.min_age_minutes), now, record)


def sample_if_due(ledger: str, min_age_minutes: int, now: datetime, record: Recorder) -> int:
    """Record one sample into ``ledger`` unless this host has one younger than ``min_age_minutes``.

    0 = recorded or not due; 1 = the ledger could not be read, so nothing is recorded, or it holds a malformed line
    (named) and the recorder, when it ran, succeeded; else the recorder status.
    """
    try:
        newest, malformed = newest_own_sample(ledger, socket.gethostname(), now)
    except (OSError, ValueError) as exc:
        print(f"{PREFIX}: no sample: cannot read the newest sample of {ledger} ({exc}); an unknown history is not "
              "an empty one", file=sys.stderr)
        return 1
    if newest is not None and now - newest < timedelta(minutes=min_age_minutes):
        print(f"{PREFIX}: skip: the newest sample of {ledger} is from {newest.isoformat()}, under "
              f"{min_age_minutes} min ago")
        return int(malformed)
    try:
        status = record(["--ledger", ledger])
    except SystemExit as exc:  # the recorder refuses a bad argument through argparse
        status = exc.code if isinstance(exc.code, int) else 2
    if status != 0:
        print(f"{PREFIX}: the recorder exited {status} for --ledger {ledger} (see its message above)", file=sys.stderr)
    return status or int(malformed)


if __name__ == "__main__":
    raise SystemExit(main())
