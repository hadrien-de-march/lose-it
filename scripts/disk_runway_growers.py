"""The growers a disk-runway sample measures in PRIVATE bytes (plan row f19d), for ``disk_runway_record.py``.

A grower is a directory declared in this host's GROWERS FILE: by default the ledger's sibling ``<ledger name>.growers``
(``--growers-file`` names another), one absolute path per line (``~`` expanded), blank lines and lines starting with
``#`` ignored. The file is host-local because the directories that fill a disk are (a worktree pool, a runner, a
cache). With no default sibling, or a growers file that declares nothing, the recorder writes the version-2 sample it
always wrote; a file ``--growers-file`` names must exist, else the run is refused.

A line may ask for the PARTS of its folder, found in the same walk: ``[worktrees] <path>`` names each git worktree below
it (the outermost directories holding a ``.git`` entry), ``[depth N] <path>`` each directory ``N`` levels below it (1 to
9). The sample then carries the folder's own total, as without the prefix, and its parts as growers under their own
paths. A record holds at most ``MAX_GROWERS`` growers, so the declared folders come first, then the largest parts of all
of them; how many parts are left out is said on stderr. A folder that could not be measured has no parts.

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
import ctypes
import functools
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import IO, Protocol

import disk_private_size
from disk_runway_fields import MAX_GROWERS, absolute_name, text_field
from disk_runway_format import GROWERS_VERSION, open_nofollow, physical_directory, resolve_path

GROWERS_SUFFIX = ".growers"
#: Seconds shared by every grower's walk: under the 30 s bound ``disk_runway_tick.py`` gives the whole run.
DEFAULT_BUDGET_SECONDS = 20
MAX_BUDGET_SECONDS = 3600
#: How far ``--low-priority`` lowers the CPU priority, and the disk policy it sets on macOS (sys/resource.h).
NICE_STEP = 10
IOPOL_TYPE_DISK, IOPOL_SCOPE_PROCESS, IOPOL_THROTTLE = 0, 0, 3
_SPLIT_LINE = re.compile(r"\[([^\]]*)\]\s*(.*)")
_DEPTH = re.compile(r"depth ([1-9])")
Reading = dict[str, object]
Readings = dict[str, Reading]
#: Each declared folder, in file order, with the split its line asks for (``None``: the total alone).
Declared = dict[str, str | None]
SetIoPolicy = Callable[[int, int, int], int]


class Walk(Protocol):
    """``disk_private_size.walk`` as :func:`measure` calls it; ``parts`` is given only for a split folder."""

    def __call__(self, root: Path, deadline: float, *, parts: disk_private_size.Parts | None = None
                 ) -> disk_private_size.Usage: ...


def growers_file(ledger: Path, option: str | None) -> Path:
    """The growers file: ``option`` checked like every path option, else the ledger's ``.growers`` sibling.

    Only the directory part of ``option`` is resolved, by the ordinary path rule (a ``..`` after a directory is
    kept, hstack#5718); its last name is kept as written and never followed, so ``open_nofollow`` refuses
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


def _is_worktree(path: str, _depth: int) -> bool:
    """Whether ``path`` holds a ``.git`` entry. Only a missing one means no: any other error is raised, and the walk
    counts the folder as unreadable, so a worktree is never left out of a sample that looks complete."""
    try:
        os.lstat(os.path.join(path, ".git"))
    except FileNotFoundError:
        return False
    return True


def _starts(split: str) -> Callable[[str, int], bool]:
    """The rule of one split, for ``disk_private_size.Parts``; ``ValueError`` naming a split that does not exist."""
    if split == "worktrees":
        return _is_worktree
    found = _DEPTH.fullmatch(split)
    if found is None:
        raise ValueError(f"unknown split [{split}]; known: [worktrees], [depth 1] to [depth 9]")
    wanted = int(found[1])
    return lambda _path, depth: depth == wanted


def _declared_line(path: Path, number: int, line: str) -> tuple[str, str | None]:
    """One declared grower and its split: the path's ``~`` expanded and resolved like every path option, then an
    absolute record name."""
    found = _SPLIT_LINE.fullmatch(line)
    split, text = (found[1], found[2]) if found else (None, line)
    try:
        if split is not None:
            _starts(split)
        return absolute_name(str(resolve_path(text)), "a grower"), split
    except ValueError as exc:
        raise ValueError(f"the growers file {path} line {number} is not a grower path: {exc}") from None


def read_declared(path: Path, required: bool = False) -> Declared:
    """The declared growers, resolved, in file order without repeats. A file that does not exist declares none, or is
    a ``ValueError`` naming it when ``required`` (the operator named it: every grower would silently go unmeasured).
    One folder declared with two different splits is refused: neither is silently dropped."""
    text = _read_text(path)
    if text is None:
        if required:
            raise ValueError(f"the growers file named by --growers-file does not exist: {path}")
        return {}
    declared: Declared = {}
    for number, raw in enumerate(text.split("\n"), 1):
        line = raw.strip()
        if line and not line.startswith("#"):
            grower, split = _declared_line(path, number, line)
            if declared.setdefault(grower, split) != split:
                raise ValueError(f"the growers file {path} line {number} declares {grower} again with another split")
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


def _reading(path: str, deadline: float, walk: Walk, parts: disk_private_size.Parts | None = None) -> Reading:
    """One grower's private bytes, or ``null`` and the reason it could not be measured. Only a missing path or a
    non-directory reads as absent; any other lookup error (EACCES, ELOOP) keeps its cause (hstack#5718)."""
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return {"private_bytes": None, "reason": "absent or not a directory"}
    except OSError as exc:
        return {"private_bytes": None, "reason": diagnostic(str(exc) or type(exc).__name__)}
    if not stat.S_ISDIR(mode):
        return {"private_bytes": None, "reason": "absent or not a directory"}
    try:
        usage = walk(Path(path), deadline) if parts is None else walk(Path(path), deadline, parts=parts)
    except (disk_private_size.WalkBoundError, OSError) as exc:
        return {"private_bytes": None, "reason": diagnostic(str(exc) or type(exc).__name__)}
    if usage.unreadable:
        named = diagnostic("; ".join(usage.unreadable_paths))
        return {"private_bytes": None, "reason": f"{usage.unreadable} unreadable entries, e.g. {named}"}
    return {"private_bytes": usage.private_bytes}


def _nameable(path: str) -> bool:
    """Whether the ledger's own field rule takes ``path``: a part whose name it refuses would void the sample."""
    try:
        return absolute_name(path, "a part") == path
    except ValueError:
        return False


def _recorded_parts(parts: Mapping[str, int], declared: Collection[str]) -> Readings:
    """The largest parts the record still has room for beside every declared grower; the others are counted on
    stderr. A part that is declared itself keeps its own reading."""
    others = [path for path in parts if path not in declared]
    ranked = sorted((path for path in others if _nameable(path)), key=lambda path: (-parts[path], path))
    kept = ranked[:MAX_GROWERS - len(declared)]
    if len(kept) < len(others):
        print(f"disk_runway_record: {len(others) - len(kept)} of {len(others)} parts of the split growers are not in "
              f"the sample: it holds {MAX_GROWERS} growers, the largest parts first, each with a printable name",
              file=sys.stderr)
    return {path: {"private_bytes": parts[path]} for path in kept}


def measure(declared: Declared, budget_seconds: float, walk: Walk = disk_private_size.walk,
            clock: Callable[[], float] = time.monotonic) -> Readings:
    """Each declared grower's reading, each walk bounded by an equal share of ``budget_seconds``, and the parts of the
    split ones (:func:`_recorded_parts`)."""
    share = budget_seconds / max(1, len(declared))
    out: Readings = {}
    found: dict[str, int] = {}
    for path, split in declared.items():
        parts = None if split is None else disk_private_size.Parts(_starts(split))
        out[path] = _reading(path, clock() + share, walk, parts)
        if parts is not None and out[path]["private_bytes"] is not None:
            found.update(parts.private_bytes)
    return {**out, **_recorded_parts(found, declared)}


def _set_io_policy() -> SetIoPolicy | None:
    """setiopolicy_np(3), or ``None`` where the C library has no such call (it is macOS only)."""
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, "setiopolicy_np"):
        return None
    call = libc.setiopolicy_np
    call.argtypes, call.restype = [ctypes.c_int, ctypes.c_int, ctypes.c_int], ctypes.c_int
    return call


def lower_priority(nice: Callable[[int], int] = os.nice,
                   io_policy: Callable[[], SetIoPolicy | None] = _set_io_policy) -> None:
    """Lower this process's CPU priority and, on macOS, its disk priority; a disk priority that stays as it was is
    named on stderr and never fails the sample."""
    nice(NICE_STEP)
    call = io_policy()
    if call is None:
        print(f"disk_runway_record: --low-priority: disk priority unchanged, no setiopolicy_np on {sys.platform}",
              file=sys.stderr)
    elif call(IOPOL_TYPE_DISK, IOPOL_SCOPE_PROCESS, IOPOL_THROTTLE) != 0:
        print(f"disk_runway_record: --low-priority: disk priority unchanged, setiopolicy_np failed: "
              f"{os.strerror(ctypes.get_errno())}", file=sys.stderr)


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
    parser.add_argument("--low-priority", action="store_true",
                        help="lower this run's own CPU and disk priority first; a walk then takes longer, so give it "
                             "a larger --growers-budget-seconds")


def growers_of(ledger: Path, option: str | None, budget_seconds: int, volume: object = None,
               low_priority: bool = False) -> Readings | None:
    """The readings of every declared grower, or ``None`` when none is declared (a version-2 sample). ``volume``:
    the sampled volume's path; only bytes on its file system are counted (hstack#5713). ``OSError`` when it cannot
    be read, as the free-space reading of the same volume would be. ``low_priority``: :func:`lower_priority` first,
    also when no grower is declared."""
    if low_priority:
        lower_priority()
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
    """The recorder's summary fields: how many growers the sample carries and why each unmeasured one was not."""
    if growers is None:
        return {}
    return {"growers": len(growers), "unmeasured_growers": unmeasured(growers)}
