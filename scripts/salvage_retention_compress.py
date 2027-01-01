"""Lossless gzip of one salvage payload file, for ``scripts/salvage_retention.py``.

The file is gzip'd into a temp beside it (``.<name>.salvage-retention-tmp.<pid>``), the temp is decompressed again and
its sha256 must equal the original's, the original must be unchanged since it was read (inode, size, mtime) and no
process may hold it open (``lsof`` on THAT file only, before the read and again before the swap; never a whole-tree
``lsof +D``, which times out at load). Only then is ``<name>.gz`` linked in (refused when it exists), given the
original's mode and times, and the original removed. Any failure removes the temp and leaves the original untouched.
The tick's deadline (``seconds_left``) is checked before each chunk is read, before the last ``lsof`` (whose timeout is
at most the time left) and right before the swap: past it DeadlineReachedError stops the file, the temp is removed and
the original stays. The checks are cooperative: a read, write or ``fsync`` already in progress is never interrupted, so
a stalled disk can hold the retention lock past ``--max-seconds`` until that call returns.
The entry's ``SALVAGE-RETENTION.json`` records each file compressed, its sha256 and how to get the name back: one
``gunzip -k --`` naming exactly the files this tool compressed, never a ``*.gz`` wildcard (that would also unpack the
preserve writer's own ``worktree.tar.gz``), because the entry's own restore steps name the uncompressed file.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shlex
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from salvage_retention_entries import NOTE, TMP_MARK

CHUNK = 1 << 20
LSOF_SECONDS = 60  # UNVALIDATED: one file's lsof; past it the answer is "could not tell", never "not open"


class LookFailedError(Exception):
    """A check that could not answer (lsof, a read, a verify): the file is left untouched and the step fails."""


class DeadlineReachedError(Exception):
    """The tick's deadline came before a verified swap: the file is left untouched and waits for the next tick.

    Not an OSError (``TimeoutError`` is one), so ``compress`` never re-labels it as a failed look.
    """


def _time_left(src: Path, seconds_left: Callable[[], float]) -> float:
    """The seconds the tick has left; DeadlineReachedError, naming ``src``, once there are none."""
    left = seconds_left()
    if left <= 0:
        raise DeadlineReachedError(f"the retention deadline was reached while processing {src}; left as it is")
    return left


@dataclass(frozen=True)
class Compressed:
    name: str
    gz: str
    bytes_in: int
    bytes_out: int
    sha256: str


def open_by(paths: list[Path], lsof: str = "lsof", *, seconds: float = LSOF_SECONDS) -> list[str]:
    """The paths a process holds open, by one ``lsof`` over exactly these files; LookFailedError when it cannot tell."""
    if not paths:
        return []
    try:
        done = subprocess.run([lsof, "-w", "-F", "n", "--", *map(str, paths)], capture_output=True, text=True,
                              timeout=min(LSOF_SECONDS, max(0.0, seconds)), check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LookFailedError(f"lsof could not run over {len(paths)} file(s) (first {paths[0]}): {exc}") from exc
    names = [line[1:] for line in done.stdout.splitlines() if line.startswith("n")]
    if done.returncode not in (0, 1) or done.stderr.strip() or not set(names) <= set(map(str, paths)):
        raise LookFailedError(f"lsof exit {done.returncode} could not tell whether {paths[0]} is open: "
                         f"{done.stderr.strip()[:300] or names[:3]}")
    return names


def held_open(src: Path, lsof: str, seconds_left: Callable[[], float]) -> bool:
    """Whether a process holds ``src`` open. An lsof the deadline cut short is the deadline, not a failed look."""
    try:
        return bool(open_by([src], lsof, seconds=_time_left(src, seconds_left)))
    except LookFailedError:
        _time_left(src, seconds_left)
        raise


def _gzip_into(src: Path, tmp: Path, seconds_left: Callable[[], float]) -> str:
    """Write ``src`` gzip'd to ``tmp`` (fsynced); return the sha256 of what was read."""
    digest = hashlib.sha256()
    source = os.fdopen(os.open(src, os.O_RDONLY | os.O_NOFOLLOW), "rb")
    with source as fin, open(tmp, "xb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as fout:
            while _time_left(src, seconds_left) and (chunk := fin.read(CHUNK)):
                digest.update(chunk)
                fout.write(chunk)
        raw.flush()  # the gzip trailer is written when fout closes: sync only after it
        os.fsync(raw.fileno())
    return digest.hexdigest()


def _gunzip_sha(tmp: Path, src: Path, seconds_left: Callable[[], float]) -> str:
    """The sha256 of what ``tmp`` decompresses to; the deadline names the payload ``src`` it verifies."""
    digest = hashlib.sha256()
    with gzip.open(tmp, "rb") as fin:
        while _time_left(src, seconds_left) and (chunk := fin.read(CHUNK)):
            digest.update(chunk)
    return digest.hexdigest()


def _unchanged(path: Path, before: os.stat_result) -> bool:
    now = path.lstat()
    return (now.st_ino, now.st_size, now.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)


def _publish(src: Path, tmp: Path, gz: Path, before: os.stat_result, sha: str) -> Compressed:
    """Link the verified temp in as ``gz`` and record its restore line, which must exist before the original can go.

    When that fails (a full disk), the gzip is taken back out: the original is whole, and two copies of it would hold
    more of the disk than before. Only while the original is still there unchanged; else the gzip stays.
    """
    os.link(tmp, gz)  # FileExistsError when a .gz is already there: never overwritten
    try:
        os.chmod(gz, before.st_mode & 0o7777)
        os.utime(gz, ns=(before.st_atime_ns, before.st_mtime_ns))
        result = Compressed(src.name, gz.name, before.st_size, gz.stat().st_blocks * 512, sha)
        record(src.parent, [result])
    except (OSError, LookFailedError):
        if os.path.lexists(src) and _unchanged(src, before):
            gz.unlink()
        raise
    return result


def _last_checks(src: Path, before: os.stat_result, lsof: str, seconds_left: Callable[[], float]) -> None:
    """Right before the gzip is published: ``src`` is unchanged, no process holds it, and the tick has time left."""
    if not _unchanged(src, before):
        raise LookFailedError(f"{src} changed while it was compressed; left as it is")
    if held_open(src, lsof, seconds_left):
        raise LookFailedError(f"{src} was opened while it was compressed; left as it is")
    _time_left(src, seconds_left)  # the lsof may have used the last seconds: nothing is published past the deadline


def compress(src: Path, lsof: str = "lsof", *, seconds_left: Callable[[], float]) -> Compressed:
    """Gzip ``src`` in place, losslessly (module text); LookFailedError or DeadlineReachedError, original untouched."""
    gz = src.with_name(f"{src.name}.gz")
    if gz.exists() or gz.is_symlink():
        raise LookFailedError(f"{gz} already exists; {src} left as it is")
    before = src.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise LookFailedError(f"{src} is not a regular file (a symlink?); left as it is")
    tmp = src.with_name(f".{src.name}{TMP_MARK}{os.getpid()}")
    try:
        sha = _gzip_into(src, tmp, seconds_left)
        if _gunzip_sha(tmp, src, seconds_left) != sha:
            raise LookFailedError(f"the gzip of {src} does not decompress to the same sha256; left as it is")
        _last_checks(src, before, lsof, seconds_left)
        result = _publish(src, tmp, gz, before, sha)
        os.unlink(src)
        return result
    except OSError as exc:
        raise LookFailedError(f"compressing {src} failed: {exc}; the original is left as it is") from exc
    finally:
        tmp.unlink(missing_ok=True)


def remove_dead_temps(entry: Path) -> list[str]:
    """Remove this tool's temps in ``entry`` whose writer pid is dead; return their names."""
    removed = []
    for item in entry.iterdir():
        name, _, pid = item.name.rpartition(TMP_MARK)
        if not name or not pid.isdigit() or item.is_symlink() or not item.is_file():
            continue
        try:
            os.kill(int(pid), 0)
            continue  # its writer is alive
        except ProcessLookupError:
            item.unlink()
            removed.append(item.name)
        except PermissionError:
            continue  # alive, another user's process
    return removed


def _recorded(note: Path) -> list[dict[str, object]]:
    """The files an earlier run recorded; LookFailedError on a note that is not this tool's (a link, a path name, a size
    that is no whole number)."""
    if not note.exists() and not note.is_symlink():
        return []
    if note.is_symlink():
        raise LookFailedError(f"{note} is a symlink, not this tool's record; nothing recorded")
    try:
        body = json.loads(note.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise LookFailedError(f"{note} cannot be read: {exc}; nothing recorded") from exc
    rows = body.get("files", []) if isinstance(body, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) and _plain(r.get("gz")) for r in rows):
        raise LookFailedError(f"{note} names a file that is not a plain name in the entry; nothing recorded")
    for row in rows:
        size = row.get("bytes")
        if type(size) is not int or size < 0:
            raise LookFailedError(f"{note}: invalid recorded size for {row.get('name')}: {size!r}; nothing recorded")
    return rows


def _plain(name: object) -> bool:
    return isinstance(name, str) and name not in ("", ".", "..") and "/" not in name


def verified_restore_pair(src: Path, *, repair_note: bool, seconds_left: Callable[[], float]) -> bool:
    """True when ``src`` and its gzip are the same bytes. The note is written only when ``repair_note`` is set."""
    gz = src.with_name(f"{src.name}.gz")
    if gz.is_symlink() or src.is_symlink() or not gz.is_file() or not src.is_file():
        return False
    sha = _sha_file(src, seconds_left)
    if _gunzip_sha(gz, src, seconds_left) != sha:
        return False
    rows = _recorded(src.parent / NOTE)
    recorded = any(row.get("name") == src.name and row.get("gz") == gz.name and row.get("sha256") == sha
                   for row in rows)
    if recorded or not repair_note:
        return True
    record(src.parent, [Compressed(src.name, gz.name, src.stat().st_size, gz.stat().st_blocks * 512, sha)])
    return True


def _sha_file(path: Path, seconds_left: Callable[[], float]) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while _time_left(path, seconds_left) and (chunk := stream.read(CHUNK)):
            digest.update(chunk)
    return digest.hexdigest()


def record(entry: Path, done: list[Compressed]) -> None:
    """Append ``done`` to the entry's SALVAGE-RETENTION.json (atomic rewrite; a failed one removes its temp at once).
    A gzip already recorded is skipped."""
    note = entry / NOTE
    old = _recorded(note)
    known = {row.get("gz") for row in old}
    fresh = [c for c in done if c.gz not in known]
    if not fresh:
        return
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    rows = old + [{"name": c.name, "gz": c.gz, "bytes": c.bytes_in, "sha256": c.sha256, "compressed_at_utc": stamp}
                  for c in fresh]
    body = {"what": "scripts/salvage_retention.py gzip'd these payload files losslessly (sha256 verified); "
                    "the entry's own restore steps name the uncompressed files: run `restore` before them",
            "restore": shlex.join(["gunzip", "-k", "--", *(str(entry / str(row["gz"])) for row in rows)]),
            "files": rows}
    tmp = entry / f".{NOTE}{TMP_MARK}{os.getpid()}"
    try:
        tmp.write_text(json.dumps(body, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, note)
    except BaseException as exc:
        _drop(tmp, exc)
        raise


def _drop(tmp: Path, why: BaseException) -> None:
    """Remove ``tmp`` after ``why`` stopped its write; when that fails too, the error raised names both. An interrupt
    goes on as it is, and the next run removes the file."""
    try:
        tmp.unlink(missing_ok=True)
    except OSError as left:
        if isinstance(why, OSError):
            raise OSError(f"{why}; and its temporary file stays: {left}") from why
