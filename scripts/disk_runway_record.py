#!/usr/bin/env python3
"""Append one disk-runway sample to the ledger the board's ``host_disk_runway`` row grades (hstack#4684).

    disk_runway_record.py [--ledger ~/.hstack/disk-runway.jsonl] [--volume ~] [--floor-gib 20] [--keep-days 14]
        [--host NAME] [--growers-file <ledger>.growers] [--growers-budget-seconds 20] [--low-priority]

Run it hourly (a timer, or the host's reclaim tick). Each run appends ONE JSON line:

- ``version``: 2 (3 with ``growers``); ``ts``: the UTC instant (``...Z``); ``host``: ``--host``, else the host name;
- ``volume``: the absolute path whose volume was read (the board fits one host and one volume at a time);
  ``free_bytes``: its free bytes; ``floor_bytes``: the floor the runway is measured to (``--floor-gib``, default 20:
  the canonical "free disk first" line);
- ``growers`` (version 3, ``disk_runway_growers.py``): each declared grower's PRIVATE bytes, or ``null`` and why.

``disk_runway_format.py`` beside this file owns the reading: a record is the bytes between two LF bytes (never a
U+2028 inside a JSON string), its ``records`` is the ONE reader the trim and the board share, numbering every record
and decoding each one alone, and its ``parse_sample`` accepts a record only with every field above (``version`` 2 or
3, and an absolute ``volume``). Any other record (blank, whitespace only, a missing field, another version, a relative
volume, bytes that are not UTF-8) is malformed: KEPT byte for byte whatever its age and named by the board with its
number, because trimming must not hide it. The ledger is bounded: after the append, samples stamped before
``--keep-days`` are dropped (atomic rewrite through a temp file this run creates exclusively beside the ledger with
the ledger's owner, group and mode, fsynced, removed if the replacement fails or the owner and group cannot be kept),
every kept record rewritten with its original bytes. A last record with no final newline is ended before the new
one, never joined to it. A symlinked ledger is resolved to its target before anything else, so the lock, the append,
the trim and the replacement act on that one file and the link survives. The append, the read, the trim and the
rewrite run under one exclusive ``flock`` on the target's sibling ``.<ledger name>.lock``, a file that is never
replaced or deleted, so two overlapping runs both keep their line. Every file the writer opens goes through
``open_nofollow``; no other file is ever opened for writing, truncated or deleted.

The INPUT CONTRACT lives at the top of ``disk_runway_format.py`` and is enforced here once per kind. Both path
options (``--ledger``, ``--volume``) go through ONE rule, :func:`resolved` (``resolve_path``), before anything is read
or recorded: ``~`` expanded, the result absolute (an unexpanded ``~user`` or a relative path exits 2 naming the option
and the text, nothing is created), then ONE checked walk (each symlink followed BEFORE the ``..`` after it, so
``link/../x`` is ``x`` beside the link's target). The ledger and its lock must be regular files or absent: a FIFO,
socket, device, directory or symbolic link (a dangling lock link included, never followed) exits 2 before any open
and writes nothing. ``--floor-gib`` is 1..``MAX_FLOOR_GIB``. A ``--volume`` that resolves to the ledger or its lock is
refused. ``--host`` is a non-empty name without surrounding whitespace.

The board (``scripts/check_platform/disk_runway.py``) only READS this format. Exit 0 once the line is written; 1 when
free space cannot be read, the ledger cannot be written, the ledger holds a malformed record or a grower is
unmeasured (the sample IS written; each is named on stderr, a record with its line number); 2 on bad arguments
(``--keep-days`` at most 36500, ``--floor-gib`` at most 1048576, refused before anything is written), or a growers file
that is not regular UTF-8, declares a non-path line or, named by ``--growers-file``, is absent. Ported from a consumer.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import secrets
import shutil
import socket
import stat
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import disk_runway_growers
from disk_runway_format import (
    MAX_FLOOR_GIB,
    TMP_SUFFIX,
    VERSION,
    Record,
    check_reserved_name,
    lock_path,
    newer_than,
    open_nofollow,
    parse_sample,
    read_ledger_bytes,
    records,
    require_regular,
    resolve_path,
)

GIB = 1024**3
DEFAULT_LEDGER = "~/.hstack/disk-runway.jsonl"
#: The canonical rule: below 20 GiB free on the dev host, agents free disk first.
DEFAULT_FLOOR_GIB = 20
#: 14 days covers the board's 6 h window many times over and keeps the file small (about 24 lines a day).
DEFAULT_KEEP_DAYS = 14
#: 100 years: far past any useful retention, and a cutoff ``now - keep_days`` that every datetime can represent.
MAX_KEEP_DAYS = 36500
Reading = dict[str, object]


def _sample(volume: Path, floor_gib: int, host: str, now: datetime) -> Reading:
    """One ledger line; an unreadable volume raises :class:`OSError`; a naive ``now`` raises ``ValueError``."""
    now = check_now(now)
    return {
        "version": VERSION, "ts": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "host": host,
        "volume": str(volume), "free_bytes": shutil.disk_usage(volume).free, "floor_bytes": floor_gib * GIB,
    }


@contextmanager
def ledger_lock(ledger: Path) -> Iterator[None]:
    """Hold the ledger's exclusive lock for a whole append-read-trim-rewrite; a second writer waits its turn."""
    fd = open_nofollow(lock_path(ledger), os.O_WRONLY | os.O_CREAT)
    with os.fdopen(fd, "wb") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


#: The mode a ledger created by its first sample gets (an existing ledger keeps its own).
NEW_LEDGER_MODE = 0o644


def _create_staging(ledger: Path, mode: int) -> tuple[int, str]:
    """Create the staging file exclusively (``O_EXCL``, never through a symlink) with ``mode`` passed to the OS, so the
    process umask applies; the name is ``.<ledger name>.<random>.tmp``, the pattern :func:`check_reserved_name` refuses."""
    for _ in range(100):
        name = str(ledger.parent / f".{ledger.name}.{secrets.token_hex(4)}{TMP_SUFFIX}")
        try:
            return os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode), name
        except FileExistsError:
            continue
    raise OSError(f"could not create a unique staging file beside {ledger}")


def _keep_metadata(fd: int, old: os.stat_result, ledger: Path) -> None:
    """Give the staging file the existing ledger's owner and group, THEN its mode (a ``chown`` may clear the set-id
    bits, so the mode goes last). A refusal (``EPERM``: another owner, or a group this user is not in) raises
    ``OSError`` naming the ledger, the owner and the group, before anything is published."""
    try:
        os.fchown(fd, old.st_uid, old.st_gid)
    except OSError as exc:
        raise OSError(exc.errno, f"cannot keep the owner {old.st_uid} and group {old.st_gid} of {ledger} on its "
                                 f"replacement ({exc.strerror}); the ledger is unchanged") from exc
    os.fchmod(fd, stat.S_IMODE(old.st_mode))


def rewrite(ledger: Path, kept: Sequence[bytes]) -> None:
    """Replace the ledger by ``kept`` through a temp file this call creates (exclusive, uniquely named), carrying the
    existing ledger's owner, group and mode (:func:`_keep_metadata`; a NEW ledger gets :data:`NEW_LEDGER_MODE` under
    the umask), flushed to disk (``fsync``) before the one ``os.replace``.

    The temp file is the only one this removes, and only when the replacement did not happen: a sibling of any name,
    the lock included, is never opened, truncated or deleted.
    """
    try:  # only FileNotFoundError means first creation
        old: os.stat_result | None = ledger.stat()
    except FileNotFoundError:
        old = None
    except OSError as exc:
        raise OSError(exc.errno, f"cannot read the metadata of {ledger} ({exc.strerror}); "
                                 "the ledger is unchanged") from exc
    fd, name = _create_staging(ledger, NEW_LEDGER_MODE if old is None else 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(b"".join(raw + b"\n" for raw in kept))
            fh.flush()
            if old is not None:  # after the write: a later write by an unprivileged owner clears set-group-ID
                _keep_metadata(fh.fileno(), old, ledger)
            os.fsync(fh.fileno())  # a crash after the replace must not publish a name without its bytes
        os.replace(name, ledger)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def resolved(text: str, file: bool = False) -> Path:
    """The ONE path rule for every path option and the ledger: the contract's ``resolve_path`` (``~`` expanded, the
    result absolute, then ONE checked walk, whose path is the result, following each symlink BEFORE the ``..``);
    ``ValueError`` naming the text when it is not; ``file`` adds the ledger's rule (no ``/``, ``.``, ``..`` ending)."""
    return resolve_path(text, file=file)


def target_of(ledger: Path) -> Path:
    """The file a ledger path names: :func:`resolved`, so an alias and its target are ONE ledger."""
    return resolved(str(ledger), file=True)


def check_keep_days(value: int) -> int:
    """The ONE retention range, 1..:data:`MAX_KEEP_DAYS` inclusive, for the CLI and for :func:`_append_report`: a
    ``ValueError`` naming it, never a clamp (a negative retention would put the cutoff in the future and empty the
    ledger)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_KEEP_DAYS:
        raise ValueError(f"keep_days must be an integer from 1 to {MAX_KEEP_DAYS}, got {value!r}")
    return value


def check_now(now: datetime) -> datetime:
    """The clock a public function takes: a timezone-AWARE ``datetime``, else ``ValueError`` naming the clock (a naive
    one would fail the comparison with an aware sample AFTER the append was committed; a zone is never inferred)."""
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError(f"now must be a timezone-aware datetime, got {now!r}")
    return now.astimezone(UTC)  # UTC once: timedelta on a zoned value subtracts wall time across a DST change


def check_ledger_arg(ledger: Path) -> Path:
    """The ledger argument of a public function: a :class:`pathlib.Path`, else ``ValueError`` naming it."""
    if not isinstance(ledger, Path):
        raise ValueError(f"ledger must be a pathlib.Path, got {ledger!r}")
    return ledger


def _append(ledger: Path, line: Reading, keep_days: int, now: datetime) -> int:
    """:func:`_append_report` without the malformed records: the number of expired lines dropped."""
    return _append_report(ledger, line, keep_days, now)[0]


def _append_report(ledger: Path, line: Reading, keep_days: int, now: datetime) -> tuple[int, list[Record]]:
    """Commit ``line`` and drop expired samples in ONE atomic step (:func:`_commit`); the lines dropped and the malformed
    records that were kept.

    The incoming ``line`` is validated FIRST by :func:`disk_runway_format.parse_sample`, the validator the board uses
    (``ValueError`` naming the field), so a value the reader refuses never reaches the ledger.
    The cutoff is computed next, so an unrepresentable ``keep_days`` raises before the directory, the lock or the
    ledger is touched.

    Lock, append, read, trim and replace all act on :func:`target_of` the ledger: a symlinked ledger stays a link to
    one file that every writer (through the link or not) locks and rewrites. The whole sequence holds
    :func:`ledger_lock`: a run that appended between another run's read and its rewrite would otherwise be replaced by
    that run's older snapshot. Every kept record is rewritten with its original bytes (:func:`records`).
    """
    now = check_now(now)  # first: a naive clock must fail before the lock and the append, never mid-trim
    check_ledger_arg(ledger)
    if not isinstance(line, dict):
        raise ValueError(f"line must be a dict, got {type(line).__name__}")
    parse_sample(json.dumps(line))  # the shared board validator, before any lock or byte touches the disk
    cutoff = now - timedelta(days=check_keep_days(keep_days))
    ledger = target_of(ledger)
    check_reserved_name(ledger)
    require_regular(ledger, single_name=True)
    require_regular(lock_path(ledger))
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger_lock(ledger):
        return _commit(ledger, line, cutoff)


def _commit(ledger: Path, line: Reading, cutoff: datetime) -> tuple[int, list[Record]]:
    """Under the lock: classify the existing records BEFORE any byte is written, then publish the COMPLETE new ledger
    (retained records with their original bytes, then the sample) through the ONE staged ``os.replace`` of
    :func:`rewrite`, whether or not anything expired. A failed write leaves the live ledger byte-for-byte unchanged,
    so a quota that allows only a prefix never leaves a partial record; the first run creates the ledger."""
    every = records(read_ledger_bytes(ledger) or b"")
    retained = [record for record in every if newer_than(record, cutoff)]
    # Numbered as the ledger stands AFTER the trim, the lines the board reads, not the pre-trim positions.
    malformed = [replace(record, number=number) for number, record in enumerate(retained, 1) if record.sample is None]
    sample = (json.dumps(line, separators=(",", ":"), sort_keys=True)).encode("utf-8")
    rewrite(ledger, [*(record.raw for record in retained), sample])
    return len(every) - len(retained), malformed


def _positive_int(text: str) -> int:
    if not (text.isascii() and text.isdigit()):
        raise argparse.ArgumentTypeError(f"must be a positive integer of ASCII digits, got {text!r}")
    value = int(text)
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {text}")
    return value


def _floor_gib(text: str) -> int:
    """The floor in GiB: positive and at most :data:`MAX_FLOOR_GIB` (1 PiB), so the board can format and divide it."""
    value = _positive_int(text)
    if value > MAX_FLOOR_GIB:
        raise argparse.ArgumentTypeError(f"must be at most {MAX_FLOOR_GIB} GiB, got a floor of {len(text)} digits"
                                         if len(text) > 12 else f"must be at most {MAX_FLOOR_GIB} GiB, got {text}")
    return value


def _keep_days(text: str) -> int:
    """Retention in days: positive and at most :data:`MAX_KEEP_DAYS`, so the trim cutoff is always representable."""
    value = _positive_int(text)
    try:
        return check_keep_days(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"must be at most {MAX_KEEP_DAYS} days, got {text}") from None


def _name(text: str) -> str:
    """A name the board matches verbatim (the host): non-empty, with no surrounding whitespace. The sample then goes
    through the record's own ``check_name`` (``parse_sample``, before any byte is written), so the option and the
    ledger accept the same hosts."""
    if not text.strip() or text != text.strip():
        raise argparse.ArgumentTypeError(f"must be a non-empty name without surrounding whitespace, got {text!r}")
    return text


def _path(text: str) -> str:
    """A path option: non-empty after strip, because an empty one would silently name the working directory."""
    if not text.strip():
        raise argparse.ArgumentTypeError(f"must be a non-empty path, got {text!r}")
    return text


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Append one disk-runway sample to the ledger the board grades.")
    parser.add_argument("--ledger", type=_path, default=DEFAULT_LEDGER)
    parser.add_argument("--volume", type=_path, default="~", help="a path on the volume whose free space is sampled")
    parser.add_argument("--floor-gib", type=_floor_gib, default=DEFAULT_FLOOR_GIB)
    parser.add_argument("--keep-days", type=_keep_days, default=DEFAULT_KEEP_DAYS)
    parser.add_argument("--host", type=_name, default=None, help="the host recorded (default: socket.gethostname())")
    disk_runway_growers.add_options(parser)
    return parser


def absolute(text: str, file: bool = False) -> str:
    """``text`` made absolute by :func:`resolved` (symlinks first, then ``..``), as a string."""
    return str(resolved(text, file))


def _absolute_paths(parser: argparse.ArgumentParser, ns: argparse.Namespace) -> None:
    """Resolve every path option by the contract; exit 2 naming the option when one is not absolute or expandable."""
    for option in ("ledger", "volume"):
        try:
            setattr(ns, option, absolute(str(getattr(ns, option)), file=option == "ledger"))
        except ValueError as exc:
            parser.error(f"--{option} {exc}")


def _same(first: str, second: str) -> bool:
    """One file: the same WALKED path (never realpath'd again), or the same inode when both exist."""
    try:
        return first == second or os.path.samefile(first, second)
    except FileNotFoundError:
        return False


def _check_ledger(ledger: Path) -> None:
    """Raise ``ValueError`` unless the ledger is a file with a name (``/`` has none), regular or absent: checked
    BEFORE any sibling (the lock) is derived from it. A stat failure is the ``OSError`` it is, for the one handler
    of :func:`main`."""
    if not ledger.name:
        raise ValueError(f"the ledger is a directory, not a regular file: {ledger}")
    check_reserved_name(ledger)
    require_regular(ledger, single_name=True)


def _refuse_ledger_paths(parser: argparse.ArgumentParser, ns: argparse.Namespace, ledger: Path) -> None:
    """Exit 2 when ``--volume`` is the ledger or its lock (both already walked by :func:`_absolute_paths`)."""
    volume = str(ns.volume)
    if _same(volume, str(ledger)) or _same(volume, str(lock_path(ledger))):
        parser.error(f"--volume {volume} is the ledger {ledger} or its lock; name a directory to measure")


def main(argv: Sequence[str] | None = None, now: datetime | None = None) -> int:
    parser = _parser()
    ns = parser.parse_args(argv)
    _absolute_paths(parser, ns)
    ledger = Path(str(ns.ledger))
    try:
        _check_ledger(ledger)
        _refuse_ledger_paths(parser, ns, ledger)
    except (ValueError, OSError) as exc:
        print(f"disk_runway_record: nothing written, the ledger is refused: {exc} (--ledger {ledger})", file=sys.stderr)
        return 2
    return _record(ns, ledger, now or datetime.now(UTC))


def _record(ns: argparse.Namespace, ledger: Path, now: datetime) -> int:
    """Read the free space, append the line, print the summary; 1 when the reading or the write fails."""
    try:
        host = str(ns.host or socket.gethostname())
    except OSError as exc:
        print(f"disk_runway_record: refusing --ledger {ledger}, nothing written: socket.gethostname() failed: {exc}; "
              "pass --host NAME to supply the host", file=sys.stderr)
        return 2
    if not host.strip():
        print(f"disk_runway_record: socket.gethostname() returned {host!r}; pass --host NAME", file=sys.stderr)
        return 1
    try:
        growers = disk_runway_growers.growers_of(ledger, ns.growers_file, int(ns.growers_budget_seconds), ns.volume,
                                                 low_priority=bool(ns.low_priority))
        line = disk_runway_growers.with_growers(_sample(Path(str(ns.volume)), int(ns.floor_gib), host, now), growers)
        dropped, malformed = _append_report(ledger, line, int(ns.keep_days), now)
    except ValueError as exc:
        print(f"disk_runway_record: refusing the ledger, nothing written: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"disk_runway_record: cannot sample, nothing written: {exc} (--volume {ns.volume}, --ledger {ledger})",
              file=sys.stderr)
        return 1
    print(json.dumps({"ledger": str(ledger), "free_gib": round(int(str(line["free_bytes"])) / GIB, 1),
                      "dropped": dropped, "malformed": len(malformed), **disk_runway_growers.summary(growers)},
                     separators=(",", ":")))
    return max(_report_malformed(ledger, malformed), disk_runway_growers.report_unmeasured(ledger, growers))


def _report_malformed(ledger: Path, malformed: Sequence[Record]) -> int:
    """Name every malformed record the trim kept on stderr; 1 when there is one, because the board grades the
    ledger UNKNOWN on it and a timer that exits 0 would look healthy meanwhile."""
    for record in malformed:
        print(f"disk_runway_record: {ledger} line {record.number} is not a disk-runway sample and was kept: "
              f"{record.error}", file=sys.stderr)
    return 1 if malformed else 0


if __name__ == "__main__":
    raise SystemExit(main())
