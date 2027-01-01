"""``host`` row ``host_session_folders``: no session's temporary folder takes this host's disk unseen.

``host_disk_runway`` names what fills the disk once the whole disk runs short. An agent session that leaves full copies
of a repository in its temporary folder can take tens of GiB before that. This row names the folder, and its session.

READS the ledger of ``check_platform.disk_runway_ledger``, this host's newest volume in it. Session folders are in it
where the growers file (``scripts/disk_runway_growers.py``) has a line for the folder that holds them::

    [depth 1] /private/tmp/claude-<user id>/s

UNMEASURED when the newest sample is older than the runway row allows, whatever it holds. NA without a ledger, or when
the newest sample has neither such a folder nor the line's own. FAIL for a folder over :data:`MOST_GIB`, or
:data:`MORE_GIB` larger than its smallest size of the window. A size is the folder's PRIVATE bytes, what its removal
gives back: a clone (``cp -Rc``) owns none.

The recorder writes the folders only when the walk of their parent ended. Where the newest walk did not, the row takes
the folders of the last one of the window that did, with their sizes, and says why the newest is missing: UNMEASURED
when the window has none. A folder without any size in the window keeps the row from a PASS: what nobody measured is not
small.

The session is the running one whose transcript names the folder most often at its end. A session file that cannot be
read is told, since the name may then be another's.

Ported from a consumer repository's ``mac_temp_folders`` row (its bounds, window and search for the session).
"""

from __future__ import annotations

import json
import logging
import re
import socket
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from datetime import datetime
from pathlib import Path
from typing import Final, NamedTuple

from disk_runway_fields import Grower
from disk_runway_format import Sample, resolve_path

from check_platform.context import Context, guarded
from check_platform.disk_runway import GIB, STALE_AFTER, read_ledger, recent, select_series
from check_platform.disk_runway_growers import grower_points
from check_platform.rows import Row, Status

LOG: Final = logging.getLogger(__name__)
ROW_ID: Final = "host_session_folders"
SECTION: Final = "host"
PLACE: Final = 25
MOST_GIB: Final = 5
MORE_GIB: Final = 3  #: about two full copies of a large repository: told before the folder reaches MOST_GIB
TARGET: Final = f"no session's temporary folder over {MOST_GIB} GiB of its own, or {MORE_GIB} GiB more than 6 h before"
FOLDER: Final = re.compile(r"/claude-\d+/s/[^/]+$")
PARENT: Final = re.compile(r"/claude-\d+(/s)?$")  #: the folder a `[depth 1]` (or `[depth 2]`) line names
NAMED: Final = re.compile(rb"/claude-\d+/s/([^/\s\"'\\]+)/")
TRANSCRIPT_TAIL: Final = 3_000_000
ACTION: Final = ("ask the session named to remove its finished copies and to make new ones as clones (`cp -Rc`: no space "
                 "of their own); remove nothing in another session's folder")
LEDGER_ACTION: Final = "give the ledger its hourly sample back: the action of host_disk_runway says how"
WALK_ACTION: Final = ("clear the reason named; where the walk ran out of time, give scripts/disk_runway_record.py a "
                      "larger --growers-budget-seconds")


class Folder(NamedTuple):
    path: str
    size: int
    more: int  # than the smallest size of the window
    at: datetime

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


def _paths(window: list[Sample]) -> list[str]:
    """The newest sample's session folders, and those of the last walk that ended under a parent whose newest did not."""
    paths = {grower.path for grower in window[-1].growers if FOLDER.search(grower.path)}
    for parent in _unwalked(window[-1]):
        whole = (sample for sample in reversed(window)
                 if any(one.path == parent.path and one.private_bytes is not None for one in sample.growers))
        if sample := next(whole, None):
            paths |= {one.path for one in sample.growers
                      if one.path.startswith(f"{parent.path}/") and FOLDER.search(one.path)}
    return sorted(paths)


def _unwalked(sample: Sample) -> list[Grower]:
    return [grower for grower in sample.growers if grower.private_bytes is None and PARENT.search(grower.path)]


def folders(window: list[Sample]) -> tuple[list[Folder], int]:
    """(the session folders that may still exist, largest first; how many of them have no size in the window)."""
    sized: list[Folder] = []
    paths = _paths(window)
    for path in paths:
        if points := grower_points(window, path):
            at, size = points[-1]
            sized.append(Folder(path, size, size - min(own for _, own in points), at))
    return sorted(sized, key=lambda folder: folder.size, reverse=True), len(paths) - len(sized)


def _session(path: Path) -> tuple[str, str]:
    """(id, name) of the running session of one file; a ValueError where it does not say."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    ident = raw.get("sessionId") if isinstance(raw, dict) else None
    if not isinstance(ident, str) or not ident:
        raise ValueError("no sessionId")
    return ident, str(raw.get("name") or ident[:8])


def _named_at_the_end(transcript: Path) -> Counter[str]:
    """How often the end of a transcript names each session folder."""
    with transcript.open("rb") as stream:
        stream.seek(max(0, transcript.stat().st_size - TRANSCRIPT_TAIL))
        return Counter(name.decode("utf-8", "replace") for name in NAMED.findall(stream.read()))


def _unread(path: Path, exc: Exception) -> str:
    """The file as the row names it; the log has its whole path and the error, never what it holds."""
    LOG.warning("%s: %s is not read: %s: %s", ROW_ID, path, type(exc).__name__, exc)
    return f"{path.name} ({type(exc).__name__})"


def owners(home: Path, folders: Collection[str]) -> tuple[dict[str, str], list[str]]:
    """(folder name -> the running session that names it most, where one does; the session files not read)."""
    best: dict[str, tuple[int, str]] = {}
    unread: list[str] = []
    for path in sorted((home / ".claude/sessions").glob("*.json")):
        try:
            ident, name = _session(path)
        except FileNotFoundError:  # the session ended meanwhile
            continue
        except (OSError, ValueError) as exc:
            unread.append(_unread(path, exc))
            continue
        ends: Counter[str] = Counter()
        for transcript in sorted((home / ".claude/projects").glob(f"*/{ident}.jsonl")):
            try:
                ends += _named_at_the_end(transcript)
            except FileNotFoundError:
                continue
            except OSError as exc:
                unread.append(_unread(transcript, exc))
        for folder in folders:
            best[folder] = max(best.get(folder, (0, "")), (ends[folder], name))
    return {folder: name for folder, (count, name) in best.items() if count}, unread


def _said(ctx: Context, folder: Folder, who: Mapping[str, str]) -> str:
    return (f"{who.get(folder.name, 'no running session')}: {folder.size / GIB:.1f} GiB ({folder.more / GIB:+.1f}) "
            f"at {ctx.when(folder.at)}, folder {folder.name}")


def _row(status: Status, value: str, evidence: tuple[str, ...], action: str = "") -> Row:
    return Row(ROW_ID, SECTION, status, value, TARGET, evidence, action)


def folders_row(ctx: Context, path: Path, host: str) -> Row:
    ledger = (str(path),)
    series = select_series(ctx, read_ledger(path) or [], host).samples
    if not series:
        return _row(Status.UNMEASURED, f"no sample of host {host} in {path}", ledger, LEDGER_ACTION)
    newest = series[-1]
    if ctx.now - newest.at > STALE_AFTER:
        return _row(Status.UNMEASURED, f"the newest sample is of {ctx.when(newest.at)}", ledger, LEDGER_ACTION)
    sized, unmeasured = folders(recent(ctx, series))
    missed = "; ".join(f"{one.path} not walked at {ctx.when(newest.at)}: {one.reason}" for one in _unwalked(newest))
    if sized or unmeasured:
        return _graded(ctx, sized, unmeasured, f"; {missed}" if missed else "", ledger)
    if missed:
        return _row(Status.UNMEASURED, missed, ledger, WALK_ACTION)
    walked = [one.path for one in newest.growers if one.private_bytes is not None and PARENT.search(one.path)]
    return _row(Status.NA, f"no session folder below {walked[0]}, which was measured: there is none, or its line in the "
                           "growers file has no `[depth 1]`" if walked else
                           "the ledger measures no session's temporary folder: the growers file has no `[depth 1]` line "
                           "for the folder that holds them", ledger)


def _graded(ctx: Context, sized: list[Folder], unmeasured: int, missed: str, ledger: tuple[str, ...]) -> Row:
    large = [folder for folder in sized if folder.size > MOST_GIB * GIB or folder.more >= MORE_GIB * GIB]
    total = (f"{len(sized)} folder(s) hold {sum(folder.size for folder in sized) / GIB:.1f} GiB"
             + (f", {unmeasured} not measured in 6 h" if unmeasured else "") + missed)
    if not large:
        return _row(Status.UNMEASURED, total, ledger, WALK_ACTION) if unmeasured else _row(Status.PASS, total, ledger)
    who, unread = owners(ctx.home, [folder.name for folder in large])
    if unread:
        total += f"; the session may be another: {len(unread)} session file(s) not read, first {unread[0]}"
    return _row(Status.FAIL, f"{'; '.join(_said(ctx, folder, who) for folder in large)}. All: {total}",
                tuple(folder.path for folder in large), ACTION)


def collect(ctx: Context, hostname: Callable[[], str] = socket.gethostname) -> list[Row]:
    ledger = ctx.board.disk_runway_ledger
    if ledger is None:
        return [Row(ROW_ID, SECTION, Status.NA, "no ledger declared: check_platform.disk_runway_ledger is unset",
                    "no target")]
    return guarded(ROW_ID, SECTION, TARGET,
                   lambda: folders_row(ctx, resolve_path(ledger, ctx.home, file=True), hostname()))
