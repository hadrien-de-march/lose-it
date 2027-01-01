"""When the red of a job of NAMED test files ends: once a run of ``main`` ran those files green, in any job.

Such a job is called ``... files k/n (<digest>)``, or ``... whole tree k/n (<digest>)`` for the whole-tree tests that
run beside the named ones: the digest of its one list of files. The next run of the same tests is another list or a
whole shard, under another name, so "a green run of the job" never came: on 24 Dec 2026 the reds of two merged pull
requests (hstack#7388) could only leave at a complete run without a single red. Here each failure ends by its FILE, at a
run of ``main`` that holds every commit of the red:

* a complete run whose jobs all reached their end ran every file: one it does not call red was green;
* a run of some shards or of named files proves the files its jobs list, of a red job those it does not call red;
* a file that the run's commit no longer has can never run again: its failure ends, and the issue says why;
* a failure that names no file (an unreadable log, a job that died before its tests) and those only counted end at a
  complete run: it showed the state of every file, and a red one has its own shard's section.

Anything less leaves the red where it is: a log that lists no file, and any run with a judged job that was cut or
whose log is unreadable, whatever its other jobs show. Its own job, green again, ends it as it ends any job's red.

Two parts of the follower are here because their own files have no room: :func:`load` finds the rolling issue and reads
its record, :func:`since` says after which commit a new failure came in.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_red_evidence import RED, TARGETED_MARK, UNREADABLE, Found, Job, Reader, Run
from main_red_state import LABEL, MARKER, Cleared, Entry, Ledger, StateError, unpack
from pytest_freshness_gh import GhRunner, WatchdogInputError, read_json

if TYPE_CHECKING:
    from main_red_issue import Tick

COMPLETE = "the complete suite ran to its end"
SHOWN_REASONS = 3


@dataclass(frozen=True)
class Ran:
    """The test files one run ran to their end, ``None`` for every one, and those with a failure."""

    files: frozenset[str] | None
    red: frozenset[str]


def what_ran(reader: Reader, run: Run, jobs: Sequence[Job]) -> Ran | None:
    """``None`` for a run with a job that did not reach its end: it proves nothing. In a complete run a green job's
    log is not read: its files are in the suite, and there are over a hundred."""
    complete = TARGETED_MARK not in run.title
    read = [reader.tested(job) for job in jobs if job.conclusion in RED or not complete]
    if run.run_id in reader.cut or not all(job.end for job in read):
        return None
    red = frozenset[str]().union(*(job.red for job in read))
    return Ran(None if complete else frozenset[str]().union(*(job.given for job in read)), red)


def why_over(reader: Reader, run: Run, ran: Ran, path: str) -> str:
    """Why the failures of the file at ``path`` ended at ``run``, ``""`` while they did not. No path: no file known."""
    if not path:
        return COMPLETE if ran.files is None else ""
    if path in ran.red:
        return ""
    if not reader.has_file(path, run.sha):
        return f"`{path}` no longer exists"
    return f"`{path}` ran green" if ran.files is None or path in ran.files else ""


def settle_named_files(tick: Tick, run: Run, jobs: Sequence[Job]) -> None:
    """End what ``run``, a run of main whose judged jobs are ``jobs``, proves over in the jobs of named files."""
    for entry in [entry for entry in tick.ledger.entries.values() if entry.named_files]:
        prefix = tick.prefix(entry.job)
        kin = [job for job in jobs if tick.prefix(job.name) == prefix]
        if kin and all(tick.settles(run, sha, entry.newest.at) for sha in sorted(entry.shas)):
            if (ran := what_ran(tick.reader, run, kin)) is not None:
                _settle(tick, run, entry, ran)


def _settle(tick: Tick, run: Run, entry: Entry, ran: Ran) -> None:
    why = {path: why_over(tick.reader, run, ran, path) for path in sorted({item.file for item in entry.failures})}
    over = [failure for failure in entry.failures if why[failure.file]]
    kept = [failure for failure in entry.failures if not why[failure.file]]
    whole = not kept and (not entry.more or ran.files is None)
    if not over and not whole:
        return
    reasons = list(dict.fromkeys(why[failure.file] for failure in over)) or [COMPLETE]
    more = len(reasons) - SHOWN_REASONS
    note = ", ".join(reasons[:SHOWN_REASONS]) + (f" and {more} more" if more > 0 else "")
    keys = (*(failure.key for failure in over if failure.text != UNREADABLE), *(entry.counted if whole else ()))
    done = Cleared(entry.job, keys, run.sha, run.url, run.at, whole, note)
    tick.ledger.remember(done)
    if whole:
        del tick.ledger.entries[entry.job]
        tick.cleared.append(done)
    else:
        entry.failures = kept


def since(tick: Tick, entry: Entry, run: Run, job: Job, found: Found) -> str:
    """The commit after which the failures that the section lacks came in: that of the newest run of main before ``run``
    that was green or would have shown them, and ``""`` when none is listed: then no merge is named, as in
    :meth:`Tick.trace`. A section that only a branch opened keeps the commit of that branch's merge."""
    if entry.newest.prs or not any(map(entry.lacks, found.texts)):
        return entry.newest.sha
    earlier = (pair for pair in tick.decided(job.name, run) if pair[0].order < run.order)
    return next((other.sha for other, seen in earlier
                 if seen.conclusion not in RED or tick.reader.failures(seen).rules_out(found)), "")


@dataclass(frozen=True)
class Rolling:
    """The newest rolling issue: its number while it is open, and its record."""

    number: int | None
    ledger: Ledger


def _issues(repo: str, state: str, gh: GhRunner) -> list[dict[str, object]]:
    path = f"repos/{repo}/issues?labels={LABEL}&state={state}&per_page=100"
    rows = read_json(gh(["api", path]), f"`gh api {path}`")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise WatchdogInputError(f"`gh api {path}` returned {rows!r:.200}, not a list of issues")
    return [row for row in rows if str(row.get("body") or "").startswith(MARKER)]


def load(repo: str, gh: GhRunner) -> Rolling:
    """The open rolling issue; else a fresh one that remembers only what the last closed one cleared."""
    for state in ("open", "closed"):
        for row in _issues(repo, state, gh)[:1]:
            try:
                ledger = unpack(str(row["body"]))
            except StateError as exc:
                raise WatchdogInputError(
                    f"issue #{row['number']}: {exc}. Restore its body from the edit history, or take the `{LABEL}` "
                    "label off it: the next red run then opens a new one") from exc
            number = int(str(row["number"]))
            return Rolling(number, ledger) if state == "open" else Rolling(None, Ledger({}, ledger.cleared))
    return Rolling(None, Ledger())
