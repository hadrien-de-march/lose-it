"""The spool on disk: requests, results, locks and outcome lines, under one folder per repository.

* ``requests/<id>.json``: one push to make, written once and atomically by ``submit``; an id opens with its UTC time;
* ``bodies/<id>.md``: the pull request's body, copied at submit so a scratch folder removed later cannot lose it;
* ``results/<id>.json``: the request's state, rewritten atomically by its worker: ``running``; ``retry`` (no result, due
  again at ``next_after``); ``requeued`` (refused only by GitHub's rate limit, due after it ends); ``pushed``,
  ``refused``, ``failed`` and ``replaced`` (its session submitted the branch again) are final;
* ``logs/<id>.log``: the push's own output; ``logs/<id>.worker.log``: the worker's; ``logs/<id>.push``: the process
  group of the push that runs now, and when that was written;
* ``locks/<branch>.lock``: one worker per branch, a kernel lock, so a dead worker holds nothing;
* ``outcomes/<session>.log`` and ``outcomes/all.log``: one line per retry, requeue or final result;
* ``notices/<id>.<state>.<member>.json``: a room member was told (``notices.py``);
* ``tick.json``: when the last tick ran, which ``submit`` and the board read.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

REQUEST_VERSION: Final = 1
#: The branch a NEW pull request opens against when ``submit --base`` names none; an open one keeps its own.
DEFAULT_BASE: Final = "main"
#: A push that gave no result (exit 75, a time limit, an unreadable GitHub answer) is tried this many times.
MAX_ATTEMPTS: Final = 3
REPLACED: Final = "replaced"
FINAL_STATES: Final = frozenset({"pushed", "refused", "failed", REPLACED})
REQUEUED: Final = "requeued"
#: The states a request waits in until ``next_after``.
WAITING_STATES: Final = frozenset({"retry", REQUEUED})
STATES: Final = FINAL_STATES | WAITING_STATES | {"running"}
#: The variables a session's push is attributed by (``pr_push_config.session_id``), kept from submit to push.
IDENTITY_VARIABLES: Final = ("HSTACK_SESSION_ID", "CLAUDE_CODE_MESSAGING_SOCKET")
FOLDERS: Final = ("requests", "results", "bodies", "logs", "locks", "outcomes", "notices")
_SHA: Final = re.compile(r"[0-9a-f]{40}")


class SpoolError(RuntimeError):
    """A request or result the spool cannot accept or read; the message names the file and the cause."""


@dataclass(frozen=True)
class Request:
    id: str
    created_at: str
    owner_session: str
    worktree: str
    branch: str
    expected_head: str
    #: What origin's branch held at submit, empty when it did not exist: a branch deleted since is not made again.
    origin_head: str = ""
    pr: int | None = None
    title: str | None = None
    body_file: str | None = None
    review_json: str | None = None
    base: str = DEFAULT_BASE
    #: The comment that records the decision this push carries out: such a request starts before the others.
    ruling: str | None = None
    #: The room member told when the push does not land; None routes by session, then branch prefix.
    notify: str | None = None
    identity: dict[str, str] = field(default_factory=dict)
    version: int = REQUEST_VERSION


@dataclass(frozen=True)
class Result:
    id: str
    state: str
    attempts: int
    updated_at: str
    pr: int | None = None
    head: str | None = None
    reason: str = ""
    log: str = ""
    next_after: str | None = None
    limited_since: str | None = None  # the first try GitHub's rate limit refused
    started_at: str | None = None  # the FIRST worker start: ``created_at`` to here is the wait in the queue
    pid: int | None = None

    @property
    def final(self) -> bool:
        return self.state in FINAL_STATES


@dataclass(frozen=True)
class Entry:
    """One request file: the request and its result, or why one of them cannot be read."""

    path: Path
    request: Request | None = None
    result: Result | None = None
    error: str = ""

    @property
    def id(self) -> str:
        return self.path.stem

    @property
    def state(self) -> str:
        return "unreadable" if self.error else self.result.state if self.result else "queued"


@dataclass(frozen=True)
class Spool:
    root: Path

    def folder(self, name: str) -> Path:
        return self.root / name

    def ensure(self) -> Spool:
        for name in FOLDERS:
            self.folder(name).mkdir(parents=True, exist_ok=True)
        return self

    def request_path(self, request_id: str) -> Path:
        return self.folder("requests") / f"{request_id}.json"

    def result_path(self, request_id: str) -> Path:
        return self.folder("results") / f"{request_id}.json"

    def log_path(self, request_id: str) -> Path:
        return self.folder("logs") / f"{request_id}.log"

    @property
    def tick_path(self) -> Path:
        return self.root / "tick.json"


def utc_stamp(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_stamp(value: str, where: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError as exc:
        raise SpoolError(f"{where}: timestamp {value!r} is not YYYY-MM-DDTHH:MM:SSZ") from exc


def local(when: datetime, zone: str) -> str:
    """``14:05 Paris``: a time as a person reads it, in the configured zone."""
    return f"{when.astimezone(ZoneInfo(zone)):%H:%M} {zone.rpartition('/')[2].replace('_', ' ')}"


def file_name(text: str) -> str:
    """``text`` as one file name; two texts that read the same once cut or replaced stay two names."""
    plain = re.sub(r"[^A-Za-z0-9._-]+", "_", text)[:60]
    return plain if plain == text else f"{plain}-{hashlib.sha256(text.encode()).hexdigest()[:8]}"


def write_json(path: Path, data: object) -> None:
    """Write beside ``path`` and rename, so a reader never sees half a file; a write that failed leaves nothing."""
    partial = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with partial.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def read_object(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SpoolError(f"{path}: unreadable ({type(exc).__name__}: {exc})") from exc
    if not isinstance(data, dict):
        raise SpoolError(f"{path}: expected a JSON object, found {type(data).__name__}")
    return data


@dataclass(frozen=True)
class _Fields:
    """The typed fields of one stored object; a wrong one is refused by name, never read as absent."""

    path: Path
    data: dict[str, object]

    def text(self, key: str) -> str:
        value = self.data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise SpoolError(f"{self.path}: field {key!r} is missing or empty")
        return value

    def maybe_text(self, key: str) -> str | None:
        return None if self.data.get(key) is None else self.text(key)

    def free_text(self, key: str) -> str:
        """A text that may be empty or absent."""
        value = self.data.get(key, "")
        if not isinstance(value, str):
            raise SpoolError(f"{self.path}: field {key!r} must be a text, found {value!r}")
        return value

    def maybe_int(self, key: str) -> int | None:
        value = self.data.get(key)
        if value is None:
            return None
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise SpoolError(f"{self.path}: field {key!r} must be a whole number or null, found {value!r}")
        return value

    def stamp(self, key: str) -> str:
        value = self.text(key)
        parse_stamp(value, f"{self.path}: field {key!r}")
        return value

    def maybe_stamp(self, key: str) -> str | None:
        return None if self.data.get(key) is None else self.stamp(key)

    def identity(self) -> dict[str, str]:
        raw = self.data.get("identity", {})
        if not isinstance(raw, dict) or not all(
                key in IDENTITY_VARIABLES and isinstance(value, str) for key, value in raw.items()):
            raise SpoolError(f"{self.path}: field 'identity' may only hold {IDENTITY_VARIABLES}, found {raw!r}")
        return {str(key): str(value) for key, value in raw.items()}


def read_request(path: Path) -> Request:
    read = _Fields(path, read_object(path))
    if read.data.get("version") != REQUEST_VERSION:
        raise SpoolError(f"{path}: version {read.data.get('version')!r}, this spool reads version {REQUEST_VERSION}")
    head = read.text("expected_head")
    if not _SHA.fullmatch(head):
        raise SpoolError(f"{path}: expected_head {head!r} is not a full 40-character commit id")
    if read.text("id") != path.stem:
        raise SpoolError(f"{path}: id {read.text('id')!r} does not match its file name")
    return Request(
        id=path.stem, created_at=read.stamp("created_at"), owner_session=read.text("owner_session"),
        worktree=read.text("worktree"), branch=read.text("branch"), expected_head=head,
        origin_head=read.free_text("origin_head"), pr=read.maybe_int("pr"), title=read.maybe_text("title"),
        body_file=read.maybe_text("body_file"), review_json=read.maybe_text("review_json"), base=read.text("base"),
        ruling=read.maybe_text("ruling"), notify=read.maybe_text("notify"), identity=read.identity())


def read_result(spool: Spool, request_id: str) -> Result | None:
    path = spool.result_path(request_id)
    if not path.exists():
        return None
    read = _Fields(path, read_object(path))
    state, attempts = read.data.get("state"), read.maybe_int("attempts")
    if state not in STATES or attempts is None:
        raise SpoolError(f"{path}: state {state!r} with attempts {attempts!r} is no result; states: {sorted(STATES)}")
    return Result(
        id=read.text("id"), state=str(state), attempts=attempts, updated_at=read.stamp("updated_at"),
        pr=read.maybe_int("pr"), head=read.maybe_text("head"), reason=read.free_text("reason"),
        log=read.free_text("log"), next_after=read.maybe_stamp("next_after"),
        limited_since=read.maybe_stamp("limited_since"), started_at=read.maybe_stamp("started_at"),
        pid=read.maybe_int("pid"))


def write_request(spool: Spool, request: Request) -> None:
    write_json(spool.request_path(request.id), asdict(request))


def write_result(spool: Spool, result: Result) -> None:
    write_json(spool.result_path(result.id), asdict(result))


def _entry(spool: Spool, path: Path) -> Entry:
    request = None
    try:
        request = read_request(path)
        return Entry(path, request, read_result(spool, request.id))
    except SpoolError as exc:
        return Entry(path, request, error=str(exc))


def entries(spool: Spool) -> list[Entry]:
    """Every request in the order it starts: those that carry out a recorded decision, then the others, the oldest
    first in each. An unreadable one keeps its place among the others and is named by whoever reads the list."""
    found = [_entry(spool, path) for path in spool.folder("requests").glob("*.json") if not path.name.startswith(".")]
    return sorted(found, key=lambda entry: (entry.request is None or entry.request.ruling is None, entry.path.name))


@contextmanager
def try_lock(path: Path) -> Iterator[bool]:
    """A kernel lock taken without waiting: False when another process holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(descriptor)


def branch_lock(spool: Spool, branch: str) -> Path:
    return spool.folder("locks") / f"{file_name(branch)}.lock"


def branch_busy(spool: Spool, branch: str) -> bool:
    with try_lock(branch_lock(spool, branch)) as got:
        return not got


def outcome_line(request: Request, result: Result, now: datetime, zone: str) -> str:
    tries = f" {result.attempts}/{MAX_ATTEMPTS}" if result.state == "retry" else ""
    pr = f" PR #{result.pr}" if result.pr is not None else ""
    head = f" head {result.head[:10]}" if result.head else ""
    reason = f": {' '.join(result.reason.split())}" if result.reason else ""
    when = f"{now.astimezone(ZoneInfo(zone)):%Y-%m-%d} {local(now, zone)}"
    return f"{when} {request.id} {request.branch} {result.state.upper()}{tries}{pr}{head}{reason}"[:600]


def outcome_log(spool: Spool, session: str) -> Path:
    return spool.folder("outcomes") / f"{file_name(session)}.log"


def append_outcome(spool: Spool, request: Request, line: str) -> None:
    for path in {outcome_log(spool, request.owner_session), outcome_log(spool, "all")}:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
