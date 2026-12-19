"""Read the archived retired-runner usage into the Codex budget, counting each event once (#3406).

The format, the config and the allowlist live in ``codex_usage_burn_archive.py``. Here every record whose
collection ended inside the budget's lookback becomes one more budget source; a ``gap`` or a damaged file becomes a
FAILED source, so the accounts it can affect stay INCOMPLETE / UNKNOWN; a ``partial`` record is counted AND adds a
FAILED source for its account, since its box is deleted. Archived events and readings are then
merged with the live ones by event identity, so a box that was read live and archived later is counted once.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from claude_usage_burn_model import BurnError
from claude_usage_burn_sources import Collected, Source
from codex_usage_burn_archive import COMPLETE, GAP, archive_directory, load_record, since_of, until_of

#: An archived copy of an event is a duplicate only if EVERY measured field agrees (cache_write included).
_SAME_EVENT = ("at", "session", "model", "input", "cache_read", "output", "cache_write", "reasoning", "review_id")
_SAME_READING = ("at", "slot", "used_percent", "resets_at")


def _identity(record: Mapping[str, object]) -> tuple[object, object, object]:
    """Whose coverage a record speaks for: the box, the EXACT home and the account its usage belongs to. Each is
    needed: a root names a home only on one box, and an account that changed between attempts is another claim."""
    return record["server"]["id"], record["source"]["root"], record["source"]["account"]


def _covers(later: Mapping[str, object], gap: Mapping[str, object]) -> bool:
    """``later`` closes ``gap`` only if it collected for the same box, home and account over a window that contains
    the gap's: it must begin no later and end no earlier."""
    return (later["status"] != GAP and _identity(later) == _identity(gap)
            and since_of(later) <= since_of(gap) and until_of(later) >= until_of(gap))


def _superseded(record: Mapping[str, object], others: list[dict[str, object]]) -> bool:
    """A gap is closed by a LATER attempt that did collect over the same coverage (see :func:`_covers`). A success
    for another account, home or box leaves the gap standing: nothing was recovered for the account that failed."""
    return record["status"] == GAP and any(_covers(other, record) for other in others)


def _incomplete(record: Mapping[str, object], origin: Source) -> list[Collected]:
    """A record that is not complete, as a failed source of its own account; a complete one gives nothing.

    The live budget reads an unterminated last line (``partial_tail``) as an append still in progress, which is right
    for a box that is still writing. A retired box is deleted, so whatever its reader skipped can never be read and
    the account's coverage is UNKNOWN for good. The counters the record does hold are still counted beside it."""
    if record["status"] == COMPLETE:
        return []
    data = record["data"]
    skipped = (f"malformed {data['malformed']}, unterminated tail {data['partial_tail']}, "
               f"pending review tail {len(data.get('pending_review_tail', []))}")
    reason = (f"archive {record['file']} is {record['status']} ({skipped}) and its box is deleted, so what the reader "
              f"skipped can never be read; coverage of account {origin.account or 'unattributed'} UNKNOWN")
    return [Collected(Source(f"{origin.name} (incomplete)", origin.root, origin.ssh, origin.account), None, reason)]


def _collected(record: Mapping[str, object], since: datetime) -> list[Collected]:
    source = record["source"]
    # The budget groups, reports and invalidates by source NAME, so the name is the record's own file name: unique
    # per box, home, account and attempt. A name shared by two records would let one account's failure speak for
    # another's data, or collapse two attempts into one.
    origin = Source(f"archive {record['file']}", source["root"], f"archive:{source['ssh']}", source["account"])
    if record["status"] == GAP:
        return [Collected(origin, None, f"archive gap recorded {until_of(record).isoformat()}: {record['gap']}")]
    data = dict(record["data"])
    data["rows"] = [row for row in data["rows"] if row["at"] >= since.timestamp()]
    return [Collected(origin, data), *_incomplete(record, origin)]


def _unavailable(directory: Path, cause: OSError) -> Collected:
    """A configured archive that cannot be listed is UNKNOWN coverage, never an empty archive: a typo, an unmounted
    volume or a regular file in its place would otherwise erase every retired runner from the budget in silence."""
    reason = (f"configured archive directory {directory} cannot be read ({cause}); retired-runner usage coverage "
              "UNKNOWN -- fix ephemeral_archive.dir / --archive-dir or the mount, or mkdir it if none was archived yet")
    sys.stderr.write(f"codex_usage_burn: ARCHIVE UNAVAILABLE {directory}: {reason}\n")
    return Collected(Source("archive directory", str(directory), "archive:unavailable"), None, reason)


def read_archives(directory: Path, since: datetime) -> list[Collected]:
    """Every record whose collection ended inside the lookback, as budget sources. Damaged files are failed
    sources with no account, so they invalidate every account rather than silently shrinking coverage."""
    try:
        names = sorted(path for path in directory.iterdir() if path.suffix == ".json")
    except OSError as exc:
        return [_unavailable(directory, exc)]
    records, failed = [], []
    for path in names:
        try:
            record = load_record(path)
        except BurnError as exc:
            unreadable = Source(f"archive file {path.name}", str(path), "archive:unreadable")
            failed.append(Collected(unreadable, None, str(exc)))
            continue
        if until_of(record) >= since:
            records.append(record)
    results = failed + [part for r in records if not _superseded(r, records) for part in _collected(r, since)]
    for result in results:
        if result.data is None:
            sys.stderr.write(f"codex_usage_burn: ARCHIVE GAP {result.source.name}: {result.failure}\n")
    return results


def _account(source: Source) -> str:
    return source.account or f"unattributed ({source.name})"


def _fresh(items: list[dict], seen: dict, account: str, identity: tuple[str, ...], same: tuple[str, ...]) -> list[dict]:
    """Items not already held for ``account``. Copies that agree are dropped; a copy that DISAGREES is kept, so
    the budget's own conflicting-event check still fires instead of the archive choosing a side."""
    kept = []
    for item in items:
        key = (account, *(item.get(field) for field in identity))
        prior = seen.get(key)
        if prior is not None and all(prior.get(field) == item.get(field) for field in same):
            continue
        seen.setdefault(key, item)
        kept.append(item)
    return kept


def merge_archived(live: list[Collected], archived: list[Collected]) -> list[Collected]:
    """Live sources first, then the archived ones minus every event and reading a held source already counts."""
    events: dict = {}
    points: dict = {}
    for result in live:
        if result.data is not None:
            _fresh(result.data["rows"], events, _account(result.source), ("event_id",), _SAME_EVENT)
            _fresh(result.data["readings"], points, _account(result.source), _SAME_READING, _SAME_READING)
    for result in archived:
        if result.data is None:
            continue
        data, account = result.data, _account(result.source)
        rows, readings = data["rows"], data["readings"]
        data["rows"] = _fresh(rows, events, account, ("event_id",), _SAME_EVENT)
        data["readings"] = _fresh(readings, points, account, _SAME_READING, _SAME_READING)
        data["archive_duplicate_events"] = len(rows) - len(data["rows"])
        data["archive_duplicate_readings"] = len(readings) - len(data["readings"])
    return [*live, *archived]


def with_archives(live: list[Collected], sources_path: str, override: str | None, since: datetime) -> list[Collected]:
    """The budget's entry point: ``live`` plus the archived runners, or ``live`` unchanged when none is configured."""
    directory = Path(override).expanduser() if override else archive_directory(sources_path)
    if directory is None:
        return live
    return merge_archived(live, read_archives(directory, since))
