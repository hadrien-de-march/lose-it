"""``calibrate --from-desktop-history``: weekly-percent readings from the Claude desktop app's usage history.

The desktop app keeps a sample of the account's usage in ``plan-usage-history.json`` (hstack#3327, point 3): a
top-level object keyed by organisation id (the old shape) or ``{"version": 2, "samples": [...]}``, one flat list
filtered by each sample's ``org`` (the shape the app writes now). A sample is ``{"t", "org", "u": {"sd", "xu"}}``
(older ones also carry ``fh``) where ``sd`` is the seven-day (weekly) percent.
The samples carry no weekly reset instant, so a drop in ``sd`` between two samples is the only rollover signal;
``_week_segments`` already starts a new segment on a lower reading and never fits across it.
"""

from __future__ import annotations

import argparse
import json
import math
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from claude_usage_burn_calib import (
    Reading,
    append_reading,
    calibration_lines,
    compute_calibration,
    load_readings,
    opens_a_week,
    own_readings,
)
from claude_usage_burn_meter import refuse_incomplete
from claude_usage_burn_model import EXIT_OK, BurnError, Tally, Weights
from claude_usage_burn_owner import own_calls
from claude_usage_burn_scan import scan
from claude_usage_burn_sources import load_config
from claude_usage_burn_who import desktop_account, namer

DEFAULT_DESKTOP_HISTORY = "~/Library/Application Support/Claude/plan-usage-history.json"
# Epoch milliseconds are ~1.7e12 and epoch seconds ~1.7e9 today; the cut-off sits far from both.
MILLISECONDS_FROM = 1e11


@dataclass(frozen=True)
class DesktopSample:
    at: datetime
    weekly_percent: float


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _sample_of(entry: object, index: int, where: str) -> DesktopSample:
    """One sample; the failure names the file and the position, never the sample's values."""
    usage = entry.get("u") if isinstance(entry, dict) else None
    stamp = _number(entry.get("t")) if isinstance(entry, dict) else None
    percent = _number(usage.get("sd")) if isinstance(usage, dict) else None
    if stamp is None or stamp <= 0:
        raise BurnError(f"{where}: sample {index} has no positive numeric 't'")
    if percent is None or not 0 <= percent <= 100:
        raise BurnError(f"{where}: sample {index} has no numeric 'u.sd' between 0 and 100")
    seconds = stamp / 1000 if stamp >= MILLISECONDS_FROM else stamp
    try:
        return DesktopSample(datetime.fromtimestamp(seconds, UTC), percent)
    except (OverflowError, OSError, ValueError) as exc:
        raise BurnError(f"{where}: sample {index} has an unreadable 't': {exc}") from exc


def _flat_entries(loaded: dict[str, object], org: str, path: Path) -> list[object]:
    """Version 2: one flat list, each sample naming its org; an unknown version or an org-less sample is refused."""
    version = loaded.get("version")
    if type(version) is not int or version != 2:
        raise BurnError(f"desktop usage history {path}: expected integer version 2, found {version!r}")
    samples = loaded.get("samples")
    if not isinstance(samples, list):
        raise BurnError(f"desktop usage history {path}: version 2 has no 'samples' list (found keys {sorted(loaded)})")
    entries: list[object] = []
    for index, sample in enumerate(samples):
        if not isinstance(sample, dict) or not isinstance(sample.get("org"), str):
            raise BurnError(f"desktop usage history {path}: sample {index} requires a string 'org'")
        if sample["org"] == org:
            entries.append(sample)
    return entries


def _entries_of(loaded: object, org: str, path: Path, sources: str) -> list[object]:
    """The raw samples of ``org``: the version 2 flat list filtered by ``org``, or the old object keyed by org id."""
    if not isinstance(loaded, dict):
        raise BurnError(f"desktop usage history {path} is not a JSON object (found {type(loaded).__name__})")
    if "samples" in loaded or "version" in loaded:
        entries = _flat_entries(loaded, org, path)
    elif org in loaded:
        entries = loaded[org]
        if not isinstance(entries, list):
            raise BurnError(f"desktop usage history {path}: the entry for 'desktop_org' is not a list of samples")
    else:
        entries = []
    if not entries:
        raise BurnError(f"desktop usage history {path} has no entry for the 'desktop_org' set in {sources}")
    return entries


def load_desktop_samples(path: Path, org: str, sources: str) -> list[DesktopSample]:
    """The configured org's samples, oldest first; other orgs' entries are never read."""
    try:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # UnicodeDecodeError is a ValueError
        raise BurnError(f"cannot read desktop usage history {path}: {exc}") from exc
    entries = _entries_of(loaded, org, path, sources)
    samples = sorted((_sample_of(e, i, str(path)) for i, e in enumerate(entries)), key=lambda s: s.at)
    unique: dict[datetime, DesktopSample] = {}
    for sample in samples:
        if unique.setdefault(sample.at, sample) != sample:
            raise BurnError(f"desktop usage history {path}: two samples at {sample.at.isoformat()} disagree")
    return list(unique.values())


def _bucket_effective(instants: list[datetime], root: Path, weights: Weights, account: str,
                      name_of: Callable[[str], str]) -> tuple[list[float], str]:
    """ONE transcript scan over the whole span, ``account``'s calls split at ``instants`` into half-open buckets."""
    result = scan(root, instants[0], instants[-1], instants[0])
    refuse_incomplete(result, f"desktop history of account {account} in {root}")
    tallies = [Tally() for _ in instants[1:]]
    calls, others, unnamed = own_calls(result.calls, root, account, name_of)
    for call in calls:
        tallies[bisect_right(instants, call.ts) - 1].add(call)
    note = f"calls of account {account}: {len(calls)} ({others} of other accounts left out, {unnamed} naming no " \
        "account counted in)"
    return [t.effective(weights) for t in tallies], f"{note}; {result.scan_line()}"


def desktop_readings(
    samples: list[DesktopSample], previous: Reading | None, root: Path, weights: Weights, account: str,
    name_of: Callable[[str], str],
) -> tuple[list[Reading], str]:
    """Readings for the samples after ``previous`` (or all, the first being the baseline) and the scan note."""
    fresh = [s for s in samples if previous is None or s.at > previous.at]
    readings: list[Reading] = []
    if previous is None and fresh:
        readings.append(Reading(fresh[0].at, fresh[0].weekly_percent, None, weights, account=account))
        fresh = fresh[1:]
    if not fresh:
        return readings, "no transcript scan: no sample after the last recorded reading"
    start = previous.at if previous is not None else readings[0].at
    effective, note = _bucket_effective([start, *(s.at for s in fresh)], root, weights, account, name_of)
    readings += [Reading(s.at, s.weekly_percent, e, weights, account=account)
                 for s, e in zip(fresh, effective, strict=True)]
    return readings, note


def _refuse_manual_reading(args: argparse.Namespace) -> None:
    given = (("--weekly-percent", args.weekly_percent), ("--at", args.at), ("--week-resets-at", args.week_resets_at))
    for flag, value in given:
        if value is not None:
            raise BurnError(f"--from-desktop-history takes the readings from the file; drop {flag}")


def _refuse_lost_rollover(samples: list[DesktopSample], own: list[Reading], last: Reading | None) -> None:
    """The file is appended in time order, so a sample older than its last record (another account's) is left out. One
    that shows the account's week starting again must not be, when the first sample stored would then join the week of
    the account's last reading: that pair would span the reset."""
    first = next((s for s in samples if last is not None and s.at > last.at), None)
    if not own or last is None or first is None:
        return
    if opens_a_week(own, Reading(first.at, first.weekly_percent, None, own[-1].weights, account=own[-1].account)):
        return
    percent = own[-1].weekly_percent
    for sample in (s for s in samples if own[-1].at < s.at <= first.at):
        if sample.weekly_percent < percent:
            raise BurnError(f"the week of account {own[-1].account} started again by {sample.at.isoformat()} "
                            f"({percent:g}% to {sample.weekly_percent:g}%), around the last recorded reading "
                            f"({last.at.isoformat()}, account {last.account}): importing the later samples would pair "
                            "two weeks; record one reading with `calibrate --weekly-percent P --week-resets-at T`; "
                            "nothing was recorded")
        percent = sample.weekly_percent


def cmd_calibrate_desktop(args: argparse.Namespace) -> int:
    _refuse_manual_reading(args)
    config = load_config(args.sources)
    if not config.desktop_org:
        raise BurnError(f"{args.sources}: no 'desktop_org' set; --from-desktop-history will not guess an org")
    account = desktop_account(args, config.desktop_org)
    history = Path(args.desktop_history).expanduser()
    samples = load_desktop_samples(history, config.desktop_org, args.sources)
    state = Path(args.state_file).expanduser()
    existing = load_readings(state)
    own = own_readings(existing, account)
    _refuse_lost_rollover(samples, own, existing[-1] if existing else None)
    later = [s for s in samples if not existing or s.at > existing[-1].at]  # the file is in time order
    new, note = desktop_readings(later, own[-1] if own else None, Path(args.root).expanduser(), args.weights,
                                 account, namer(args.sources))
    for reading in new:
        append_reading(state, reading)
    drops = sum(1 for a, b in zip(samples, samples[1:], strict=False) if b.weekly_percent < a.weekly_percent)
    print(f"imported {len(new)} of {len(samples)} desktop sample(s) from {history} into {state}")
    print(f"{drops} weekly rollover(s) seen as a drop in the weekly percent: no fit across them")
    print(note)
    calibration = compute_calibration([*existing, *new], args.weights, account=account)
    for line in calibration_lines(calibration, args.weights, percents=False):
        print(line)
    return EXIT_OK
