"""The rolling history of ``actor_resources.py measure``: one JSON line per measure, in one file per host.

The file is ``$HSTACK_ACTOR_HISTORY_LOG``, else ``actor_budgets.history.path`` of ``.hstack.yaml``, else
``~/.hstack/actor-resources/history.jsonl``. A line keeps what a later review of the budgets needs and nothing
else: when and where the measure was taken, the host totals (capacity and research floor), and per actor the five
budgeted readings. A reading the measure could not take is ``null``, never 0; a lower bound (a disk sum over part
of the trees) is listed under ``partial``; an AI rate on a stale weekly reading or an estimated net disk rate is named
with why under ``reading_notes``; ``disk_cached`` names how many trees' sizes came from the disk cache and the age in
seconds of the oldest. A resource the measure could not read for ANY actor (RAM and CPUs when its process listing
passed its deadline) is named with its cause under ``unmeasured``: an actor absent from that line then has no reading
of it either, where it would otherwise read a measured 0.

Writers serialise on an exclusive ``flock`` of ``<file>.lock``: each appends its line with ONE ``O_APPEND`` write,
then drops the lines older than the horizon by writing the kept ones beside the file and renaming over it. A
measure already in the file (the same line, byte for byte) is not appended again, so recording one document
twice counts it once. Readers take no lock: they see the file before or after a rename, and whole lines. A line
that cannot be read is kept, counted and reported, never dropped: only a line whose own time is past the horizon
is pruned.
"""
from __future__ import annotations

import dataclasses
import datetime
import fcntl
import json
import os
import stat
from collections.abc import Collection, Mapping
from fractions import Fraction
from pathlib import Path

from actor_budgets_config import RESOURCES

#: Half the tenth of a GiB the measure rounds ``free`` to (nearest): what a lower-bound room takes off for it.
FREE_ROUNDING = Fraction(1, 20)

LOG_ENV = "HSTACK_ACTOR_HISTORY_LOG"
SCHEMA = 1
#: The ``schema`` of the measure document this module knows how to read (``actor_resources.SCHEMA``).
MEASURE_SCHEMA = 1
_SIZED_DISK = ("measured", "partial", "none")
_KNOWN_NET = ("measured", "estimated")
_IDENTITY = ("actor", "kind", "repo", "runtime", "label")
#: The ``unmeasured`` key of a measure whose ``launchctl list`` passed its deadline (``actor_resources.py``).
JOB_ATTRIBUTION = "job_attribution"
#: A history row key: the cause of THIS row's null RAM and CPUs when it is none of the measure-wide causes (a
#: session a launchd job may have started outside every repo root); written only then (hstack#5754).
PROCESSES_NOTE = "processes_note"
Line = dict[str, object]


class HistoryError(Exception):
    """A measure document or a history file could not be used; the message names it and what is wrong."""


@dataclasses.dataclass(frozen=True)
class Appended:
    kept: int
    pruned: int
    unreadable: int
    duplicate: bool = False


def history_path(configured: str, env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """The history file: the env override, else the configured path with ``~`` expanded."""
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    text = env.get(LOG_ENV) or configured
    return home / text[2:] if text.startswith("~/") else Path(text)


def absent(log: Path) -> bool:
    """Whether NOTHING is at ``log`` (``check --if-history``: a host that measures nothing). Any other lookup error
    (ENOTDIR, EACCES) raises, and so does a link whose target is gone: it would read as an empty history while a
    measure appended through it, creating the target (hstack#5718). A directory or a live link is False: read, and
    judged by the reader."""
    try:
        info = log.lstat()
    except FileNotFoundError:
        return True
    if stat.S_ISLNK(info.st_mode):
        log.stat()  # FileNotFoundError naming the link when its target is gone
    return False


def _reading(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _disk_gib(disk: Mapping[str, object]) -> float | None:
    """The held GiB from the measured BYTES when the cell carries them: an older measure rounded ``private_gib`` to
    0.01, which can read a partial 1.056 GiB as 1.06 and declare a 1.058 GiB budget exceeded (QTP#23379)."""
    size = disk.get("private_bytes")
    if isinstance(size, int) and not isinstance(size, bool):
        return size / 1024 ** 3
    return _reading(disk.get("private_gib"))


def _exact_bytes(reading: Mapping[str, object]) -> bool:
    return type(reading.get("free_bytes")) is int and type(reading.get("used_bytes")) is int


def disk_room(reading: Mapping[str, object]) -> tuple[Fraction | None, float | None, bool]:
    """``free + held - research_floor``: what the disk budgets may hold (they cap held bytes, outside the free
    space; ``left`` is only the growth room), the held GiB, and whether it is a lower bound (a ``partial`` held
    sum, even with no room read; ``unmeasured``: no room). Graded on ``free_bytes`` + ``used_bytes`` when recorded,
    else on the GiB, a partial room less half a tenth for the NEAREST-tenth ``free`` (hstack#5768); a complete
    one without bytes is graded with :func:`disk_slack` either way (``actor_budgets_report``)."""
    free, held, floor = (_reading(reading.get(key)) for key in ("free", "used", "research_floor"))
    status = reading.get("status")
    bound = status == "partial" and held is not None
    if free is None or held is None or floor is None or status not in ("measured", "partial"):
        return None, held, bound
    free_bytes, held_bytes = reading.get("free_bytes"), reading.get("used_bytes")
    if type(free_bytes) is int and type(held_bytes) is int:  # exact bytes: no rounding to allow for
        return Fraction(free_bytes + held_bytes, 1 << 30) - Fraction(str(floor)), held, bound
    return Fraction(str(free)) + Fraction(str(held)) - Fraction(str(floor)) - FREE_ROUNDING * bound, held, bound


def disk_slack(reading: Mapping[str, object]) -> Fraction:
    """How far a COMPLETE disk measure with no exact bytes may sit from its true room: its ``free`` and ``used``
    were each rounded to the NEAREST tenth of a GiB, so up to a tenth either way (hstack#5768); else 0. A
    ``partial`` room is already a lower bound less its rounding (:func:`disk_room`)."""
    return 2 * FREE_ROUNDING if reading.get("status") == "measured" and not _exact_bytes(reading) else Fraction(0)


def _cell(row: Mapping[str, object], key: str, actor: object) -> Mapping[str, object]:
    cell = row.get(key)
    if not isinstance(cell, dict):
        raise HistoryError(f"measure document: actor {actor!r} has no `{key}` cell, found {cell!r}")
    return cell


def _reading_notes(ai: Mapping[str, object], disk: Mapping[str, object]) -> Line:
    """``reading_notes`` (why a known reading is weaker than a fresh one) and ``disk_source``; no key without any."""
    notes = {"ai_percent_per_hour": ai.get("note") if ai.get("status") == "measured" and ai.get("stale") else "",
             "disk_net_gib_per_hour": disk.get("net_note") if disk.get("net_status") == "estimated" else ""}
    kept = {name: note for name, note in notes.items() if isinstance(note, str) and note}
    return {key: said for key, said in (("reading_notes", kept), ("disk_source", disk.get("source"))) if said}


def compact_row(row: object, shared: Collection[str] = ()) -> Line:
    """One actor of a measure as its history entry: identity, the five readings, which are lower bounds, and the
    row's own process cause when it is none of the ``shared`` measure-wide causes."""
    if not isinstance(row, dict) or not isinstance(row.get("actor"), str):
        raise HistoryError(f"measure document: an `actors` row has no `actor` name, found {row!r}")
    ai, disk = _cell(row, "ai", row["actor"]), _cell(row, "disk", row["actor"])
    readings = {
        "ai_percent_per_hour": _reading(ai.get("percent_per_hour")) if ai.get("status") == "measured" else None,
        "ram_gib": _reading(row.get("ram_gib")),
        "cpus": _reading(row.get("cpus")),
        "disk_gib": _disk_gib(disk) if disk.get("status") in _SIZED_DISK else None,
        "disk_net_gib_per_hour": _reading(disk.get("net_gib_per_h")) if disk.get("net_status") in _KNOWN_NET else None}
    entry: Line = {name: str(row.get(name) or "") for name in _IDENTITY}
    entry.update({name: readings[name] for name in RESOURCES})
    entry["partial"] = ["disk_gib"] if disk.get("status") == "partial" and readings["disk_gib"] is not None else []
    entry.update(_reading_notes(ai, disk))
    if entry["partial"] and all(type(disk.get(key)) is int for key in ("trees_measured", "trees")):
        entry["disk_coverage"] = [disk["trees_measured"], disk["trees"]]  # how much of a lower bound was read
    if all(type(disk.get(key)) is int for key in ("trees_cached", "cache_oldest_age_seconds")):
        entry["disk_cached"] = [disk["trees_cached"], disk["cache_oldest_age_seconds"]]  # trees reused, oldest s
    tokens = ai.get("tokens_per_hour")  # a Codex or Grok session's logged use, even while its percent is unmeasured
    if isinstance(tokens, int | float) and not isinstance(tokens, bool) and tokens > 0:
        entry["used_tokens"] = True  # written only when true: every other line keeps its earlier shape
    processes = row.get("processes")
    note = processes.get("note") if isinstance(processes, dict) and processes.get("status") == "unmeasured" else ""
    if isinstance(note, str) and note and note not in shared:
        entry[PROCESSES_NOTE] = note
    return entry


def _unmeasured_field(line: Mapping[str, object]) -> dict[str, str]:
    """The ``unmeasured`` object of ``line``, every key a resource or ``JOB_ATTRIBUTION`` and every cause a
    non-empty text; empty when the key is absent (a whole measure, an older line). A present value of any other
    shape is refused naming it, never dropped: a dropped marker would let an absent actor read 0 (hstack#5737)."""
    if "unmeasured" not in line:
        return {}
    found = line["unmeasured"]
    if not isinstance(found, dict):
        raise HistoryError(f"measure of {line.get('taken_at')!r}: expected an object for `unmeasured`, found "
                           f"{found!r}")
    for name, cause in found.items():
        if (name not in RESOURCES and name != JOB_ATTRIBUTION) or not isinstance(cause, str) or not cause.strip():
            raise HistoryError(f"measure of {line.get('taken_at')!r}: expected a known resource (or "
                               f"{JOB_ATTRIBUTION!r}) and a non-empty cause in `unmeasured`, found {name!r}: "
                               f"{cause!r}")
    return dict(found)


def unmeasured(line: Mapping[str, object]) -> dict[str, str]:
    """resource -> why the measure of ``line`` read it for no actor; empty for a whole measure or an older line;
    ``HistoryError`` for a malformed ``unmeasured`` value."""
    return {name: cause for name, cause in _unmeasured_field(line).items() if name in RESOURCES}


def attribution_unmeasured(line: Mapping[str, object]) -> str:
    """Why the measure of ``line`` could not match launchd job processes to their jobs (their rows then read RAM
    and CPUs null, the sessions keep theirs); empty when it could."""
    return _unmeasured_field(line).get(JOB_ATTRIBUTION, "")


def unread_causes(line: Mapping[str, object], runtime: str,
                  row: Mapping[str, object] | None = None) -> dict[str, str]:
    """resource -> why the measure of ``line`` read it for no actor of ``runtime``: those it read for none at all,
    and RAM and CPUs of a no-agent actor when the launchd job pids were unknown (its job processes could not be
    told apart, so its row, or its absence, is no reading), or of an actor whose ``row`` the measure left null
    then (a session a job may have started outside every repo root, hstack#5739)."""
    causes = unmeasured(line)
    nulled = row is not None and row.get("ram_gib") is None
    own = row.get(PROCESSES_NOTE) if row is not None else None
    attribution = attribution_unmeasured(line) if runtime == "none" or nulled else ""
    attribution = own if nulled and isinstance(own, str) and own else attribution  # the row's own cause (#5754)
    if attribution:
        causes = {"ram_gib": attribution, "cpus": attribution, **causes}
    return causes


def unread_for(line: Mapping[str, object], runtime: str) -> set[str]:
    """The resources of :func:`unread_causes`, without their causes."""
    return set(unread_causes(line, runtime))


def unmeasured_causes(line: Mapping[str, object]) -> dict[str, str]:
    """``unmeasured`` and the job attribution cause together, as the history line keeps them."""
    cause = attribution_unmeasured(line)
    return {**unmeasured(line), JOB_ATTRIBUTION: cause} if cause else unmeasured(line)


def parse_time(value: object) -> datetime.datetime | None:
    """An aware instant from an ISO 8601 text, else None (a time with no zone cannot be placed)."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def compact(document: object) -> Line:
    """The history line of one ``measure --json`` document, refused naming the key that is missing or wrong."""
    if not isinstance(document, dict):
        raise HistoryError(f"measure document: the top level must be an object, found {type(document).__name__}")
    if document.get("schema") != MEASURE_SCHEMA:
        raise HistoryError(f"measure document: `schema` is {document.get('schema')!r}, this reader knows "
                           f"{MEASURE_SCHEMA}")
    if parse_time(document.get("taken_at")) is None:
        raise HistoryError(f"measure document: `taken_at` is not an ISO 8601 time with a zone, found "
                           f"{document.get('taken_at')!r}")
    rows, totals = document.get("actors"), document.get("totals")
    if not isinstance(rows, list) or not rows:
        raise HistoryError(f"measure document: `actors` must be a non-empty list, found {type(rows).__name__}")
    if not isinstance(totals, dict):
        raise HistoryError(f"measure document: `totals` must be an object, found {type(totals).__name__}")
    host = document.get("host")
    if not isinstance(host, str) or not host.strip():  # a report compares one host's readings with its capacity
        raise HistoryError(f"measure document: `host` must be a non-empty string for the measure taken at "
                           f"{document['taken_at']!r}, found {host!r}")
    line: Line = {"schema": SCHEMA, "taken_at": document["taken_at"], "host": host,
                  "ai_hours": document.get("ai_hours"), "disk_window": document.get("disk_window"), "totals": totals,
                  "actors": [compact_row(row, set(unmeasured_causes(document).values())) for row in rows]}
    if unmeasured_causes(document):  # written only when a reading went unread: every whole measure keeps its shape
        line["unmeasured"] = unmeasured_causes(document)
    if "plists_unread" in document:  # an empty list records that all launchd plists were read
        line["plists_unread"] = document["plists_unread"]
    return line


def timed_line(raw: bytes) -> tuple[datetime.datetime, Line] | None:
    """A READABLE line (an object with a zoned ``taken_at`` and an ``actors`` list) with its time, else None. Reading
    and pruning share this one test, so a line ``read`` counts as unreadable is never pruned as old."""
    try:
        line = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(line, dict) or not isinstance(line.get("actors"), list):
        return None
    when = parse_time(line.get("taken_at"))
    return None if when is None else (when, line)


def read_log(log: Path) -> bytes | None:
    """The bytes of the history file, None when there is none. The open is non-blocking and the OPENED descriptor
    must be a regular file: a FIFO with no writer would otherwise block every reader, the platform board included,
    and a check before a separate open could be raced (hstack#5634)."""
    try:
        descriptor = os.open(log, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise HistoryError(f"{log}: the measure history must be a regular file (found a directory, FIFO or "
                               "device); move it aside so the recorder writes a new one")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(descriptor)


def _append(log: Path, data: bytes) -> None:
    """One ``O_APPEND`` write. The open is non-blocking and the OPENED descriptor must be a regular file: a FIFO put
    in place after ``read_log`` would otherwise block the recorder on a reader while it holds the writers' lock, or
    take the measure (hstack#5655); a check before the open could be raced."""
    try:
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o644)
    except OSError as exc:  # ENXIO: a FIFO with no reader
        raise HistoryError(f"{log}: cannot open the measure history to append ({exc.strerror}); it must be a "
                           "regular file: move it aside so the recorder writes a new one") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HistoryError(f"{log}: cannot append a measure to a non-regular history file (a FIFO or device); "
                               "move it aside so the recorder writes a new one")
        written = os.write(fd, data)
        if written != len(data):
            raise OSError(f"{log}: short write, {written} of {len(data)} bytes")
    finally:
        os.close(fd)


def _prune(log: Path, cutoff: datetime.datetime) -> Appended:
    """Drop the lines whose own time is before ``cutoff``; rewrite the file only when one is dropped."""
    data = read_log(log)
    if data is None:  # the append just wrote or found the measure here: a vanished file is a lost record
        raise HistoryError(f"{log}: the measure history disappeared before pruning; the measure may not be recorded")
    lines = [raw for raw in data.splitlines() if raw.strip()]
    times = [None if (timed := timed_line(raw)) is None else timed[0] for raw in lines]
    kept = [raw for raw, when in zip(lines, times, strict=True) if when is None or when >= cutoff]
    unreadable = sum(1 for when in times if when is None)
    if len(kept) < len(lines):
        temporary = log.with_name(f"{log.name}.{os.getpid()}.tmp")
        temporary.write_bytes(b"".join(raw + b"\n" for raw in kept))
        os.replace(temporary, log)
    return Appended(len(kept), len(lines) - len(kept), unreadable)


def _cutoff(log: Path, horizon_days: float, now: datetime.datetime) -> datetime.datetime:
    """``now`` less the horizon, refused before anything is written when the horizon is not a usable duration."""
    if not horizon_days > 0:  # also refuses nan, which compares false with everything
        raise HistoryError(f"{log}: horizon_days must be a number above 0, found {horizon_days!r}")
    try:
        duration = datetime.timedelta(days=horizon_days)
        cutoff = now - duration
    except (ValueError, OverflowError) as exc:
        raise HistoryError(f"{log}: horizon_days {horizon_days!r} is not a usable duration: {exc}") from exc
    if duration <= datetime.timedelta(0):  # 1e-20 days rounds to 0 us: the cutoff would be now, pruning everything
        raise HistoryError(f"{log}: horizon_days {horizon_days!r} rounds to zero at microsecond resolution")
    return cutoff


def append(log: Path, line: Line, horizon_days: float, now: datetime.datetime) -> Appended:
    """Append ``line`` unless the file already holds it, then prune past the horizon, under the writers' lock. A file
    whose last line has no newline (a writer cut short) gets one before the new line, so the new measure starts on
    its own line and the cut line stays as it was, counted unreadable when it is."""
    cutoff = _cutoff(log, horizon_days, now)
    data = (json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    log.parent.mkdir(parents=True, exist_ok=True)
    lock = os.open(log.with_name(log.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = read_log(log) or b""
        duplicate = data.rstrip(b"\n") in existing.splitlines()
        if not duplicate:
            _append(log, (b"\n" if existing and not existing.endswith(b"\n") else b"") + data)
        pruned = _prune(log, cutoff)
        return dataclasses.replace(pruned, duplicate=duplicate)
    finally:
        os.close(lock)


def _scan(log: Path) -> tuple[list[tuple[datetime.datetime, Line]], list[int]]:
    """(every readable line with its time, oldest first; the 1-based numbers of the unreadable ones)."""
    data = read_log(log)
    if data is None:
        return [], []
    found: list[tuple[datetime.datetime, Line]] = []
    unreadable: list[int] = []
    for number, raw in enumerate(data.splitlines(), 1):
        if not raw.strip():
            continue
        timed = timed_line(raw)
        if timed is None:
            unreadable.append(number)
        else:
            found.append(timed)
    found.sort(key=lambda item: item[0])
    return found, unreadable


def scan(log: Path) -> tuple[list[Line], list[int]]:
    """(every readable line oldest first, the 1-based line numbers of the unreadable ones); a missing file is an
    empty history. The platform board names the unreadable lines by these numbers."""
    found, unreadable = _scan(log)
    return [line for _when, line in found], unreadable


def read(log: Path, since: datetime.datetime | None = None) -> tuple[list[Line], int]:
    """(lines at or after ``since`` oldest first, unreadable line count); a missing file is an empty history."""
    found, unreadable = _scan(log)
    return [line for when, line in found if since is None or when >= since], len(unreadable)
