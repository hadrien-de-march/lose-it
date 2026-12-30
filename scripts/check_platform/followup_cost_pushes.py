"""The pushes of the last days with the work folder each was made from, from the two places that record them.

* ``scripts/pr-push.sh`` adds a line per push to ``pr_push.record_dir``. A line without ``worktree`` is from before the
  folder was recorded (December 2026): it says nothing here.
* The push service (``scripts/push_spool``) keeps the request, with its folder, and the result. It pushes through
  ``pr-push.sh``, so one push may stand in both: the earlier time counts, for the folder may serve its next change while
  a request waits.

EVERY change's pushes are read, not only the repairs': the calls made in a folder before its parent was pushed are the
parent's. A change is named by its branch.
"""

from __future__ import annotations

import importlib.util
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from check_platform.context import Context
from check_platform.followup_cost_calls import folder_key, log_unread

if TYPE_CHECKING:
    from push_spool.store import Spool

CONFIG_NAME: Final = ".hstack.yaml"
STAMP: Final = "%Y-%m-%dT%H:%M:%S"


@dataclass(frozen=True)
class Push:
    """One push: the folder it came from, when it was asked for (UTC) and what it moved."""

    folder: str
    at: str
    branch: str
    sha: str


#: What a source holds, and what of it could not be read, in words that name no folder.
Found = tuple[list[Push], list[str]]


@dataclass(frozen=True)
class Pushes:
    """Each folder's pushes in time order, and what could not be read."""

    folders: Mapping[str, Sequence[Push]]
    faults: tuple[str, ...] = ()

    @property
    def branches(self) -> frozenset[str]:
        return frozenset(push.branch for rows in self.folders.values() for push in rows)


def _recorded(ctx: Context, since: datetime) -> Found:
    """The pushes that ``pr-push.sh`` recorded with their folder."""
    if importlib.util.find_spec("pr_push_config") is None:  # a repository may keep its own push program
        log_unread(ctx.repo_root / "scripts/pr_push_config.py", ["the reader of the push record is not in this repository"])
        return [], ["scripts/pr_push_config.py is not here, so no push record can be read"]
    from pr_push_config import RECORD_FILE_NAME, ConfigUnavailableError, configured_record_dir  # scripts/
    from pr_push_store import parse_entries, recorded_at

    try:
        record_dir = configured_record_dir(start=ctx.repo_root)
        if record_dir is None or not (path := record_dir / RECORD_FILE_NAME).exists():
            return [], []
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except (ConfigUnavailableError, OSError) as exc:
        log_unread(ctx.repo_root / CONFIG_NAME, [f"pr_push.record_dir: {type(exc).__name__}: {exc}"])
        return [], [f"the push record ({CONFIG_NAME} pr_push.record_dir) cannot be read: {type(exc).__name__}"]
    found: list[Push] = []
    bad: list[str] = []
    for number, line in enumerate(lines, start=1):
        entries, failure = parse_entries(line, path)  # one line at a time: a broken one hides no other
        bad += [f"line {number}, read alone: {failure}"] if failure is not None else []
        for entry in entries:
            folder, at = entry.get("worktree"), recorded_at(entry)
            if (isinstance(folder, str) and folder and at >= since.timestamp()
                    and str(entry["repo"]).casefold().endswith(f"/{ctx.repo}".casefold())):
                found.append(Push(folder_key(folder), datetime.fromtimestamp(at, UTC).strftime(STAMP),
                                  str(entry["branch"]), str(entry["sha"])))
    log_unread(path, bad)
    return found, [f"{len(bad)} line(s) of the push record cannot be read"] if bad else []


def _submitted(ctx: Context, since: datetime) -> Found:
    """The pushes that the push service made; none where the repository has no such service."""
    config, service = ctx.repo_root / CONFIG_NAME, importlib.util.find_spec("push_spool")
    # A scripts/push_spool.py of the repository's own is no package, and its records are not known here.
    if service is None or service.submodule_search_locations is None or not config.is_file():
        return [], []
    from push_spool.config import SpoolConfigError, load  # scripts/, only where the service is rendered
    from push_spool.store import Spool

    try:
        _settings, repo = load(config)
    except SpoolConfigError as exc:  # why: told on the row, and its cause on the service's own
        log_unread(config, [str(exc)])
        return [], ["the push service's settings cannot be read: the row `push_spool_stale` names the cause"]
    return from_spool(Spool(repo.folder(ctx.home)), since)


def from_spool(spool: Spool, since: datetime) -> Found:
    """The requests that ended pushed, at the time they were submitted: a request's name begins with it."""
    from push_spool.store import SpoolError, read_request, read_result

    found: list[Push] = []
    bad = 0
    for path in sorted(spool.folder("requests").glob("[0-9]*.json")):
        if path.stem < f"{since:%Y%m%dT%H%M%S}":
            continue
        try:
            result = read_result(spool, path.stem)
            if result is None or result.state != "pushed":
                continue
            request = read_request(path)
        except SpoolError as exc:  # why: named on the log, counted on the row
            log_unread(path, [str(exc)])
            bad += 1
            continue
        found.append(Push(folder_key(request.worktree), request.created_at.rstrip("Z"), request.branch,
                          request.expected_head))
    return found, [f"{bad} push service record(s) cannot be read: `python3 scripts/push_spool status` names them"
                   ] if bad else []


def by_folder(pushes: Iterable[Push]) -> dict[str, list[Push]]:
    """Each folder's pushes in time order; one that both places recorded counts once, at its earlier time."""
    first: dict[tuple[str, str, str], Push] = {}
    for push in sorted(pushes, key=lambda push: push.at):
        first.setdefault((push.folder, push.branch, push.sha), push)
    found: dict[str, list[Push]] = defaultdict(list)
    for push in first.values():
        found[push.folder].append(push)
    return dict(found)


def change_of(rows: Sequence[Push], at: str) -> str:
    """The branch a folder's call at *at* was made for: the one it pushes next, else (its landing) the last."""
    return next((push.branch for push in rows if push.at >= at[:len(push.at)]), rows[-1].branch)


def read(ctx: Context, since: datetime) -> Pushes:
    """Both records since *since*."""
    recorded, submitted = _recorded(ctx, since), _submitted(ctx, since)
    return Pushes(by_folder([*recorded[0], *submitted[0]]), (*recorded[1], *submitted[1]))
