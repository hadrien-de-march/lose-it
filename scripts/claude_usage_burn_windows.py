"""``windows``: the ``sessions`` block of ``report --json`` for several windows (1 h and 3 h) ending at ONE instant.

A status table shows the burn over 1 h and over 3 h. Two ``report`` runs end at two instants and read the transcripts
twice; here every window ends at the same instant, the widest is scanned first and the others replay what it kept
(``claude_usage_burn_cache``), so a line is decoded once. Each window is a plain ``scan`` with that window's bounds,
aggregated, labelled and rendered by the report's own code: its figures are the report's.

A window that cannot be counted whole is refused (exit 2, nothing on stdout), never printed as a lower bound: a usage
record that cannot be counted, a transcript that is no regular file, one call under two models, or a label source that
cannot be read. A last line still being written is no failure.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import claude_usage_burn_scan as scanner
from claude_usage_burn_args import positive_number
from claude_usage_burn_labels import deferred_dir, resolve_labels
from claude_usage_burn_model import EXIT_OK, BurnError, JsonObject, ScanResult
from claude_usage_burn_report import _sessions_json

DEFAULT_WINDOWS = (1.0, 3.0)


def add_hours_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--hours", type=positive_number, nargs="+", default=list(DEFAULT_WINDOWS),
                        help="the windows' lengths, all ending at the same instant (default 1 3)")


def _two_models(result: ScanResult) -> str:
    """The sessions that logged a call under two models, which the count alone does not name."""
    called = {f"call {key[1]}": key for key in result.key_sessions}
    found = {"/".join(owner) for where in result.uncounted_at if where in called
             for owner in result.key_sessions[called[where]]}
    return f"; calls under two models logged by {', '.join(sorted(found))}" if found else ""


def window_sessions(args: argparse.Namespace, hours: float, end: datetime) -> list[JsonObject]:
    """One window's sessions block, or a ``BurnError`` naming why the window is not whole."""
    root, start = Path(args.root).expanduser(), end - timedelta(hours=hours)
    span = f"window {scanner.paris_label(start)} -> {scanner.paris_label(end)} under {root}"
    result = scanner.scan(root, start, end, end)  # usage only: no limit record is read
    if result.uncounted():
        raise BurnError(result.uncounted_report(span) + _two_models(result))
    if not result.calls:
        raise BurnError(f"no assistant usage in the {span} ({result.scan_line()})")
    agg = scanner.aggregate(result.calls, start, end)
    labels = resolve_labels(root, deferred_dir(args.sessions_dir), agg.sessions)
    if labels.first_problem:
        raise BurnError(f"session labels under {root} are incomplete: {labels.summary_line()}")
    return _sessions_json(agg, args.weights, labels)


def _name(hours: float) -> str:
    """The key of a window: ``3`` for 3.0, else every digit, so no two windows share one."""
    return str(int(hours)) if float(hours).is_integer() else repr(float(hours))


def cmd_windows(args: argparse.Namespace) -> int:
    end: datetime = args.now or datetime.now(UTC)
    widest_first = sorted(set(args.hours), reverse=True)
    try:
        blocks = {_name(hours): {"sessions": window_sessions(args, hours, end)} for hours in widest_first}
    finally:  # what a refused run read is kept for the next one, and said, too
        cache = scanner.CACHE
        print("windows: " + ("no transcript cache: every line of every window was read" if cache is None else
                             cache.proofs.stats.line()), file=sys.stderr)
    print(json.dumps({"now": end.isoformat(), "windows": blocks}, indent=2, sort_keys=True))
    return EXIT_OK
