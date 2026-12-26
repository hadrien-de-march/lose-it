#!/usr/bin/env python3
"""One listing of the agent-pytest runs, read by every ``gated-pytest.sh --remote`` request that waits on this machine.

Ported from the reference consumer's ``pytest_offload_shared_runs.py`` (qtp-reference-2026-12/n39), where 24 waiting
requests of one loaded host each asked about their own run, and most asks ran into their time limit.

Here one request at a time (a file lock) lists the newest runs and writes the answer to a local file; the others read
that file. What a request gets is its own run's row, in the shape of its own GraphQL read, so
``agent_pytest_github.run_status_of`` proves the run's identity as before. The same listing proves that an abandoned
slot's run ended (``agent_pytest_slots.release_proof``).

What it never does: judge a deadline (the final read, the one that may cancel a run, stays the request's own), nor prove
that a request created no run. A listing that is old, missing, unreadable, shorter than GitHub's own count or without
the run is no answer: the request then asks GitHub by itself. The listing itself always comes from GitHub, never from
the answers the managed ``gh`` wrapper stores (``agent_pytest_github.run_cmd`` sets that for every listing of runs).

A listing that failed leaves a note beside the file, unless the cause is the sender's own (``own_cause``). While it is
young, nobody lists again: each request asks by itself, and judges a slot as the sender did.
Guard tests: tests/test_agent_pytest_shared_runs.py
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from agent_pytest_github import (
    GH_TIMEOUT_SECONDS,
    WORKFLOW,
    CommandFailed,
    Runner,
    checked,
    push_lock_path,
    say,
)

#: The folder of the listings, one file per GitHub repository; ``off`` makes every request ask by itself.
RUNS_DIR_VAR = "HSTACK_AGENT_PYTEST_RUNS_DIR"
RUNS_OFF = "off"
RUNS_FOLDER = "agent-pytest-runs"
#: UNVALIDATED (donor): how long a listing, or the note of a failed one, counts; a queued run is polled every 30 s.
LISTING_MAX_AGE_SECONDS = 20.0
#: How long a request waits for the listing another one is reading: a little over the listing's own time limit.
LISTING_WAIT_SECONDS = GH_TIMEOUT_SECONDS + 5.0
LOOK_SECONDS = 1.0
#: One page of GitHub's listing, newest first; an older run is asked for by itself.
RUNS_LISTED = 100
#: What a state read and a release proof use of one run, beside its id.
FIELDS = ("display_title", "status", "created_at")
LISTED_JQ = "{total_count, runs: [.workflow_runs[] | {id, display_title, status, created_at}]}"

Rows = list[dict[str, object]]


class ListedShort(CommandFailed):
    """GitHub's page holds fewer runs than its own count says it should: a run it leaves out may exist."""


#: What a note may say, by the word it starts with; the first kind that fits names the failure.
NOTED: dict[str, type[Exception]] = {"incomplete": ListedShort, "local": OSError, "failed": CommandFailed}
#: ``gh`` was killed, has no login (exit 4), or GitHub refused this login: the next request may have another one.
OWN_EXIT = re.compile(r"` exited (-\d+|4): |HTTP 40[134]\b")


def own_cause(exc: Exception) -> bool:
    """Whether the listing failed by the sender's own deadline, kill or login; a rate limit (HTTP 403) is not that."""
    cause = exc.__cause__
    if isinstance(cause, subprocess.TimeoutExpired):
        return cause.timeout < GH_TIMEOUT_SECONDS
    return OWN_EXIT.search(str(exc)) is not None and "rate limit" not in str(exc).lower()


def listing_argv(repo: str) -> list[str]:
    """The REST GET of the newest agent-pytest runs."""
    return ["gh", "api", f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?per_page={RUNS_LISTED}", "--jq", LISTED_JQ]


def parsed_rows(rows: object) -> Rows:
    """``rows`` as a listing; ValueError when it is not a list of runs with an id and the FIELDS."""
    if not isinstance(rows, list):
        raise ValueError(f"a {type(rows).__name__}, not a list of runs")
    for row in rows:
        if not (isinstance(row, dict) and type(row.get("id")) is int
                and all(isinstance(row.get(name), str) for name in FIELDS)):
            raise ValueError(f"not a run with an id, {', '.join(FIELDS)}: {json.dumps(row)[:200]}")
    return rows


def answered_rows(text: str) -> Rows:
    """The runs of GitHub's answer; ValueError when it is not one, ListedShort when it ends short of its own count."""
    answer = json.loads(text)
    if not isinstance(answer, dict) or type(answer.get("total_count")) is not int:
        raise ValueError(f"no count of runs: {text[:200]}")
    rows, due = parsed_rows(answer.get("runs")), min(RUNS_LISTED, answer["total_count"])
    if len(rows) < due:
        raise ListedShort(f"it ended at {len(rows)} of {due} runs: incomplete")
    return rows


@contextmanager
def only_one(lock: Path) -> Iterator[bool]:
    """True for the request that may list now, False while another one does; the kernel frees a dead holder's lock."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:  # another request is listing, which is the answer
            yield False
            return
        yield True


def text_of(path: Path) -> str | None:
    """What ``path`` holds; None when it is missing, or dated more than LISTING_MAX_AGE_SECONDS from now, either way."""
    try:
        if abs(time.time() - path.stat().st_mtime) > LISTING_MAX_AGE_SECONDS:
            return None
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def put(path: Path, text: str) -> None:
    """Write ``path`` whole or not at all, through one partial file: only the lock's holder writes."""
    partial = path.with_suffix(".partial")
    try:
        partial.write_text(text, encoding="utf-8")
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


@dataclass(frozen=True)
class SharedRuns:
    """This machine's listing of one repository's runs, in the file ``path``."""

    run: Runner
    root: Path
    repo: str
    path: Path
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic

    def state(self, run_id: int, left: float, ask: Callable[[], str]) -> str:
        """Run ``run_id``'s state as its own GraphQL read words it: from the listing, else from ``ask``. No request is
        sent once ``left`` seconds have passed: the caller's final read is due then."""
        end, subject = self.clock() + left, f"run {run_id}"
        rows: Rows = []
        wait = min(LISTING_WAIT_SECONDS, left)
        try:
            listed = self.rows(wait, subject, end) if left > 0 else None
            if listed is None and self.clock() < end:
                say(f"{subject}: the shared run listing {self.path} did not come within {wait:.0f} s; this request "
                    "asks by itself")
            rows = listed or []
        except (CommandFailed, OSError) as exc:
            say(f"{subject}: the shared run listing {self.path} cannot be used ({exc}); this request asks by itself")
        for row in rows:
            if row["id"] == run_id:
                return json.dumps({"data": {"resource": {
                    "__typename": "WorkflowRun", "databaseId": run_id, "displayTitle": row["display_title"],
                    "checkSuite": {"status": str(row["status"]).upper()}}}})
        if self.clock() >= end:
            raise CommandFailed(f"{subject}: its deadline arrived before its state could be asked for")
        return ask()

    def rows(self, wait: float, subject: str, by: float = math.inf) -> Rows | None:
        """The rows of a fresh listing: the one on disk, one this request reads now, or the one another request is
        reading, waited for up to ``wait`` seconds and never past ``by`` on the clock. None when that one did not land in
        time; raises what the last one failed with, sent by this request or by another."""
        end, told = min(self.clock() + wait, by), False
        while True:
            if (fresh := self.fresh()) is not None:
                return fresh
            with only_one(self.path.with_suffix(".lock")) as mine:
                if mine:
                    fresh = self.fresh()  # one that landed, or failed, between the look above and the lock
                    if fresh is None and wait > 0 and self.clock() >= end:
                        return None  # opening the file and the lock took the rest of the time
                    return self.refresh() if fresh is None else fresh
            if not told and wait > 0:
                say(f"{subject}: another request is reading the run listing; waiting up to {wait:.0f} s for it")
                told = True
            self.sleep(min(LOOK_SECONDS, max(0.0, end - self.clock())))
            if self.clock() >= end:
                return self.fresh()

    def fresh(self) -> Rows | None:
        """The rows on disk while they are young enough (``text_of``), None when a new listing is due; an unreadable
        file is said. While the note of a failed listing is that young, raises the kind of failure it names."""
        try:
            if (listed := text_of(self.path)) is not None:
                return parsed_rows(json.loads(listed))
        except ValueError as exc:
            say(f"the shared run listing {self.path} is unreadable ({exc}); a new one is due")
        failed = text_of(self.path.with_suffix(".failed"))
        if failed is None:
            return None
        kind = NOTED.get(failed.split(":", 1)[0], CommandFailed)
        raise kind(f"not sent again within {LISTING_MAX_AGE_SECONDS:.0f} s of its failure: {failed}")

    def refresh(self) -> Rows:
        """List the runs and share the answer, or raise the failure, noted unless it is this request's own (a ``gh``
        that could not start is no CommandFailed); the caller holds the lock."""
        try:
            rows = self.listed()
            put(self.path, json.dumps(rows))
        except (CommandFailed, OSError) as exc:
            if own_cause(exc):
                raise
            word = next(word for word, kind in NOTED.items() if isinstance(exc, kind))
            try:
                put(self.path.with_suffix(".failed"), f"{word}: {exc}")
            except OSError as lost:
                say(f"the failed run listing could not be noted beside {self.path} ({lost}): the next request sends it "
                    "again")
            raise
        return rows

    def listed(self) -> Rows:
        """GitHub's newest runs. CommandFailed when it gives no usable listing, ListedShort when it is incomplete."""
        what = f"listing the newest agent-pytest runs of {self.repo}"
        out = checked(self.run, listing_argv(self.repo), self.root, what)
        try:
            return answered_rows(out)
        except ValueError as exc:
            raise CommandFailed(f"{what}: unreadable answer ({exc})") from exc
        except ListedShort as exc:
            raise ListedShort(f"{what}: {exc}") from exc


def shared_runs(run: Runner, root: Path, repo: str, sleep: Callable[[float], None] = time.sleep,
                clock: Callable[[], float] = time.monotonic) -> SharedRuns | None:
    """The machine's listing for ``repo``, beside the scratch-push lock or in $HSTACK_AGENT_PYTEST_RUNS_DIR; None when
    that variable says ``off``."""
    named = os.environ.get(RUNS_DIR_VAR, "").strip()
    if named == RUNS_OFF:
        return None
    folder = Path(named) if named else push_lock_path().parent / RUNS_FOLDER
    return SharedRuns(run, root, repo, folder / f"{repo.replace('/', '--')}.json", sleep, clock)


def recent_runs(run: Runner, root: Path, repo: str, since: str) -> Rows:
    """Every run created from ``since`` (GitHub's UTC format) to the shared listing's own time; none when no listing is
    at hand, it ended short or it does not reach back that far, so an empty answer proves nothing. It never waits for
    the listing another request is reading: a slot scan has its own deadline. A refused one raises CommandFailed."""
    shared = shared_runs(run, root, repo)
    try:
        rows = shared.rows(0.0, "a slot") if shared is not None else None
    except (OSError, ListedShort) as exc:
        say(f"a slot: the shared run listing cannot be used ({exc}); this request lists the slot's runs by itself")
        return []
    if rows is None or (len(rows) >= RUNS_LISTED and str(rows[-1]["created_at"]) >= since):
        return []
    return rows
