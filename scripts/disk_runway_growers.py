"""The growers a disk-runway sample measures in PRIVATE bytes (plan row f19d), for ``disk_runway_record.py``.

A grower is a directory declared in this host's GROWERS FILE: by default the ledger's sibling ``<ledger name>.growers``
(``--growers-file`` names another), one absolute path per line (``~`` expanded), blank lines and lines starting with
``#`` ignored. The file is host-local because the directories that fill a disk are (a worktree pool, a runner, a
cache). With no default sibling, or a growers file that declares nothing, the recorder writes the version-2 sample it
always wrote; a file ``--growers-file`` names must exist, else the run is refused.

Each grower is walked by ``disk_private_size.walk`` (the bytes no other file shares, so a shared store or a clone is
not blamed), bounded by an equal share of ``--growers-budget-seconds``: one slow tree cannot starve the others, and
the whole run stays under the merge-janitor tick's own bound. A grower that cannot be measured (absent, not a
directory, a walk past its bound, an unreadable entry) is recorded as ``null`` with its reason, never as 0.

A growers file that cannot be read (a symbolic link, even one named by ``--growers-file``, or bytes that are not
UTF-8), or a line that is not an absolute path, refuses the run (``ValueError`` naming the file and the line): a
declared grower is never silently dropped. Only the bytes on the sampled volume count: a grower on another file
system is unmeasured, and a file system mounted below a grower is not walked (``disk_private_size.walk``). A reason
that carries a control character or a name that is not UTF-8 is escaped, so it never voids the sample.
"""

from __future__ import annotations

import argparse
import functools
import os
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO

import disk_private_size
from disk_runway_fields import MAX_GROWERS, absolute_name, text_field
from disk_runway_format import GROWERS_VERSION, open_nofollow, physical_directory, resolve_path

GROWERS_SUFFIX = ".growers"
#: Seconds shared by every grower's walk: under the 30 s bound ``disk_runway_tick.py`` gives the whole run.
DEFAULT_BUDGET_SECONDS = 20
MAX_BUDGET_SECONDS = 3600
Reading = dict[str, object]
Readings = dict[str, Reading]
Walk = Callable[[Path, float], disk_private_size.Usage]


def growers_file(ledger: Path, option: str | None) -> Path:
    """The growers file: ``option`` checked like every path option, else the ledger's ``.growers`` sibling.

    Only the directory part of ``option`` is resolved, by the ordinary path rule (a ``..`` after a directory is
    kept, hstack#5718 round 3); its last name is kept as written and never followed, so ``open_nofollow`` refuses
    a symbolic link there exactly as it does for the default sibling (hstack#5713), never the link's target."""
    if option is None:
        return ledger.with_name(ledger.name + GROWERS_SUFFIX)
    parent, name = os.path.split(absolute_name(os.path.expanduser(option), "the growers file"))
    if name in ("", ".", ".."):
        raise ValueError(f"the growers file must end in a file name: {option!r}")
    return Path(absolute_name(os.path.join(physical_directory(parent, option), name), "the growers file"))


def _read_all(stream: IO[bytes], path: Path) -> bytes:
    """Every byte of the opened growers file; a read error is re-raised naming the file, errno and cause kept."""
    try:
        return stream.read()
    except OSError as exc:
        raise OSError(exc.errno, exc.strerror or str(exc), str(path)) from exc


def _read_text(path: Path) -> str | None:
    """The file's UTF-8 text, ``None`` when it does not exist; another kind than a regular file (a symlink, a FIFO)
    is the ``ValueError`` of ``open_nofollow``, the ledger's own open."""
    try:
        fd = open_nofollow(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as fh:
        data = _read_all(fh, path)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"invalid UTF-8 in the growers file {path}: {exc}") from exc


def _declared_line(path: Path, number: int, line: str) -> str:
    """One declared grower: ``~`` expanded and resolved like every path option, then an absolute record name."""
    try:
        return absolute_name(str(resolve_path(line)), "a grower")
    except ValueError as exc:
        raise ValueError(f"the growers file {path} line {number} is not a grower path: {exc}") from None


def read_declared(path: Path, required: bool = False) -> list[str]:
    """The declared growers, resolved, in file order without repeats. A file that does not exist declares none, or is
    a ``ValueError`` naming it when ``required`` (the operator named it: every grower would silently go unmeasured)."""
    text = _read_text(path)
    if text is None:
        if required:
            raise ValueError(f"the growers file named by --growers-file does not exist: {path}")
        return []
    declared: list[str] = []
    for number, raw in enumerate(text.split("\n"), 1):
        line = raw.strip()
        if line and not line.startswith("#"):
            grower = _declared_line(path, number, line)
            if grower not in declared:
                declared.append(grower)
    if len(declared) > MAX_GROWERS:
        raise ValueError(f"the growers file {path} declares {len(declared)} growers; at most {MAX_GROWERS}")
    return declared


def diagnostic(text: str) -> str:
    """``text`` as a sample reason: itself when the ledger's own field rule takes it, else escaped (``ascii``), so a
    file name with a newline or bytes that are not UTF-8 keeps its name and never voids the sample (hstack#5713)."""
    try:
        return text_field(text, "a grower reason")
    except ValueError:
        return ascii(text)


def _reading(path: str, deadline: float, walk: Walk) -> Reading:
    """One grower's private bytes, or ``null`` and the reason it could not be measured. Only a missing path or a
    non-directory reads as absent; any other lookup error (EACCES, ELOOP) keeps its cause (hstack#5718 round 2)."""
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return {"private_bytes": None, "reason": "absent or not a directory"}
    except OSError as exc:
        return {"private_bytes": None, "reason": diagnostic(str(exc) or type(exc).__name__)}
    if not stat.S_ISDIR(mode):
        return {"private_bytes": None, "reason": "absent or not a directory"}
    try:
        usage = walk(Path(path), deadline)
    except (disk_private_size.WalkBoundError, OSError) as exc:
        return {"private_bytes": None, "reason": diagnostic(str(exc) or type(exc).__name__)}
    if usage.unreadable:
        named = diagnostic("; ".join(usage.unreadable_paths))
        return {"private_bytes": None, "reason": f"{usage.unreadable} unreadable entries, e.g. {named}"}
    return {"private_bytes": usage.private_bytes}


def measure(declared: list[str], budget_seconds: float, walk: Walk = disk_private_size.walk,
            clock: Callable[[], float] = time.monotonic) -> Readings:
    """Each declared grower's reading, each walk bounded by an equal share of ``budget_seconds``."""
    share = budget_seconds / max(1, len(declared))
    return {path: _reading(path, clock() + share, walk) for path in declared}


def budget(text: str) -> int:
    """``--growers-budget-seconds``: an integer from 1 to :data:`MAX_BUDGET_SECONDS`."""
    if not (text.isascii() and text.isdigit()) or not 1 <= int(text) <= MAX_BUDGET_SECONDS:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {MAX_BUDGET_SECONDS}, got {text!r}")
    return int(text)


def add_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--growers-file", default=None,
                        help=f"the declared growers, a file that must exist (default: the ledger's {GROWERS_SUFFIX} "
                             "sibling, if any)")
    parser.add_argument("--growers-budget-seconds", type=budget, default=DEFAULT_BUDGET_SECONDS)


def growers_of(ledger: Path, option: str | None, budget_seconds: int, volume: object = None) -> Readings | None:
    """The readings of every declared grower, or ``None`` when none is declared (a version-2 sample). ``volume``:
    the sampled volume's path; only bytes on its file system are counted (hstack#5713). ``OSError`` when it cannot
    be read, as the free-space reading of the same volume would be."""
    declared = read_declared(growers_file(ledger, option), required=option is not None)
    if not declared:
        return None
    device = None if volume is None else os.stat(str(volume)).st_dev
    return measure(declared, float(budget_seconds), functools.partial(disk_private_size.walk, device=device))


def with_growers(line: Reading, growers: Readings | None) -> Reading:
    """The sample as written: ``line`` unchanged (version 2) without growers, else version 3 carrying them."""
    return line if growers is None else {**line, "version": GROWERS_VERSION, "growers": growers}


def unmeasured(growers: Readings | None) -> dict[str, str]:
    """Each grower that could not be measured, with its reason."""
    return {path: str(reading["reason"]) for path, reading in (growers or {}).items()
            if reading["private_bytes"] is None}


def report_unmeasured(ledger: Path, growers: Readings | None) -> int:
    """Name every grower the sample could not measure on stderr; 1 when there is one: the sample stands, but a
    scheduled recorder exiting 0 with every grower timed out would look healthy (hstack#5713)."""
    missed = unmeasured(growers)
    for path, reason in missed.items():
        print(f"disk_runway_record: sample written to {ledger}, grower {path} unmeasured: {reason}", file=sys.stderr)
    return 1 if missed else 0


def summary(growers: Readings | None) -> dict[str, object]:
    """The recorder's summary fields: how many growers were walked and why each unmeasured one was not."""
    if growers is None:
        return {}
    return {"growers": len(growers), "unmeasured_growers": unmeasured(growers)}
