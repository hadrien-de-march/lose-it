"""The local state of session reviews: one folder per run under ``~/.hstack/session-review`` (docs/session-review.md).

A run is ``open`` from its start record until its evidence is on GitHub (``submitted``) or its owner gives it up
(``abandoned``). The brief is deleted at either; a compressed copy of the reviewer's log stays 14 days.
"""

from __future__ import annotations

import fcntl
import gzip
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from session_review_brief import Brief, render_prompt
from session_review_extract import RunFacts

ROOT_ENV = "HSTACK_SESSION_REVIEW_DIR"
STATE_FILE, AGENT_FILE, LOG_COPY = "run.json", "agent-file.md", "log.jsonl.gz"
#: The state of a lent run. Every checkout of the machine reads the same folder, and one of a version before lent runs
#: refuses a state it does not know: it passes over a folder without ``STATE_FILE``.
LENT_FILE = "lent.json"
OPEN, SUBMITTED, ABANDONED = "open", "submitted", "abandoned"
#: Its evidence is on GitHub, but nobody can read an answer in it: a lender reviews the same head again.
UNREADABLE = "unreadable"
BRIEF_SECONDS, KEEP_SECONDS = 24 * 3600, 14 * 24 * 3600
LOCK_FILE, LOCK_SECONDS = "state.lock", 60.0
_NAMED: set[str] = set()
LAUNCHED_FILE, LAUNCH_SECONDS = "launched", 120.0
HOOK_SECONDS = 2.0  # a launch hook has five seconds in all


@dataclass(frozen=True)
class Run:
    """One prepared review, as ``run.json`` keeps it. ``common`` and ``left_out`` are those of ``ChosenTests``."""

    run_id: str
    repo: str
    head: str
    base: str
    branch: str
    session_id: str
    patch_id: str
    body_sha256: str
    brief_sha256: str
    anchor: str
    server_free: bool
    created: float
    state: str = OPEN
    common: tuple[str, ...] = ()
    left_out: tuple[str, ...] = ()
    #: Made for a pull request of another session.
    lent: bool = False

    @property
    def folder(self) -> Path:
        """This run's folder."""
        return root() / self.run_id

    @property
    def brief_folder(self) -> str:
        """The folder the reviewer reads."""
        return str(self.folder / "brief")

    @property
    def prompt(self) -> str:
        """The one prompt this run may be launched with."""
        return render_prompt(self.run_id, self.repo, self.head, self.brief_folder, self.brief_sha256)

    def facts(self) -> RunFacts:
        """What the evidence repeats of the run."""
        return RunFacts(self.repo, self.run_id, self.head, self.base, self.patch_id, self.body_sha256,
                        self.brief_sha256, self.brief_folder)


def root() -> Path:
    """``$HSTACK_SESSION_REVIEW_DIR``, by default ``~/.hstack/session-review``."""
    return Path(os.environ.get(ROOT_ENV) or str(Path.home() / ".hstack" / "session-review"))


@contextmanager
def one_writer(wait: float = LOCK_SECONDS) -> Iterator[None]:
    """Hold the state of every run: a start, a submission and a give-up never cross. Raises after *wait* seconds."""
    root().mkdir(parents=True, exist_ok=True, mode=0o700)
    path, until = root() / LOCK_FILE, time.monotonic() + wait
    with path.open("ab") as held:
        while True:
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= until:
                    raise TimeoutError(f"another session review command held {path} for {wait:g} s") from error
            time.sleep(0.1)
        yield  # closing the file lets go


def write_atomic(path: Path, content: bytes) -> None:
    """The whole file or none of it, readable by this user only."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(content)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def save(run: Run) -> Run:
    """Write the run's state."""
    facts = asdict(run)
    if not run.lent:
        del facts["lent"]
    text = json.dumps(facts, indent=1, sort_keys=True) + "\n"
    write_atomic(run.folder / (LENT_FILE if run.lent else STATE_FILE), text.encode())
    return run


def _state_path(folder: Path) -> Path:
    lent = folder / LENT_FILE
    return lent if lent.is_file() else folder / STATE_FILE


def _run(document: object, path: Path) -> Run:
    names = {field.name for field in fields(Run)}
    if (not isinstance(document, Mapping) or {*document, "lent"} != names  # only a lent run names it
            or not isinstance(document["created"], (int, float))):
        raise ValueError(f"{path} is not the state of a session review")
    run = Run(**{str(key): tuple(value) if isinstance(value, list) else value for key, value in document.items()})
    if run.run_id != path.parent.name or run.state not in (OPEN, SUBMITTED, ABANDONED, UNREADABLE):
        raise ValueError(f"{path} names run {run.run_id!r} in state {run.state!r}")
    return run


def load(run_id: str) -> Run:
    """The state of one run; a missing or unreadable one raises ``ValueError``."""
    if not re.fullmatch(r"[0-9]{1,20}", run_id):
        raise ValueError(f"{run_id!r} is not a run id")
    path = _state_path(root() / run_id)
    try:
        return _run(json.loads(path.read_text(encoding="utf-8")), path)
    except OSError as error:
        raise ValueError(f"no session review {run_id} on this machine ({error})") from error


def _load_or_name(run_id: str) -> Run | None:
    """The run, or None after one line that names its damaged or foreign state: it must not stop the other reviews."""
    try:
        return load(run_id)
    except ValueError as error:
        if run_id not in _NAMED:
            print(f"session-review: WARNING run {run_id} is skipped, move its folder away: {error}", file=sys.stderr)
        _NAMED.add(run_id)
        return None


def every_run() -> list[Run]:
    """Every run on this machine whose state can be read, oldest first; the others are named once on stderr."""
    here = root()
    names = [entry.name for entry in here.iterdir() if entry.name.isdecimal()] if here.is_dir() else []
    found = (_load_or_name(name) for name in names if _state_path(here / name).is_file())
    return sorted((run for run in found if run), key=lambda run: run.created)


def open_runs(repo: str, branch: str, lender: str = "") -> list[Run]:
    """The runs of a branch whose result is not on GitHub yet: its owner's, or those that session *lender* lends."""
    return [run for run in every_run() if run.state == OPEN and (run.repo, run.branch) == (repo, branch)
            and run.lent == bool(lender) and lender in ("", run.session_id)]


def write_brief(run: Run, brief: Brief, agent_file: str) -> None:
    """The files the reviewer reads, and main's copy of its instructions for the evidence."""
    for name, content in brief.files:
        write_atomic(run.folder / "brief" / name, content)
    write_atomic(run.folder / AGENT_FILE, agent_file.encode("utf-8"))


def finish(run: Run, state: str, log: bytes = b"") -> Run:
    """Close the run: keep a compressed copy of the log, delete the brief."""
    if log:
        write_atomic(run.folder / LOG_COPY, gzip.compress(log))
    done = save(replace(run, state=state))
    if (run.folder / "brief").is_dir():
        shutil.rmtree(run.folder / "brief")
    return done


def first_launch(run: Run, now: float) -> bool:
    """Take the one launch of a run, also from two calls at once. A launch that another hook stopped, or whose agent
    never started, may be made again after ``LAUNCH_SECONDS``."""
    mark = run.folder / LAUNCHED_FILE
    with one_writer(HOOK_SECONDS):
        if mark.is_file() and now - mark.stat().st_mtime < LAUNCH_SECONDS:
            return False
        write_atomic(mark, b"")
    return True


def sweep(now: float) -> None:
    """Delete the briefs over a day old and the closed runs over 14 days old."""
    for run in every_run():
        age = now - run.created
        if age > KEEP_SECONDS and run.state != OPEN:
            shutil.rmtree(run.folder)
        elif age > BRIEF_SECONDS and (run.folder / "brief").is_dir():
            shutil.rmtree(run.folder / "brief")
