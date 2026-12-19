#!/usr/bin/env python3
"""What the batch converger REMEMBERS: its lock, its live state, its outcomes.

Split out of ``scripts/main_ci_converge.py`` (which DECIDES and LOOPS) both to
keep that module under the 400-line file cap and because these are a different
concern: persistence that has to outlive the process writing it.

THE OUTCOME LEDGER MOVED. Everything about what a converger CONCLUDED — the
append-only ledger, its own short-lived lock, the review/ack contract and the
verified-RED classification — now lives in
``scripts/main_ci_converge_outcomes.py``. It was split out on the 400-line file
cap (agent-review MEDIUM, #7650) along the seam these two halves already had:
this module remembers what a converger is doing RIGHT NOW, that one remembers
what it concluded, which by design outlives the process.

What stays here is the single-converger lock, the live state a round
publishes, and :class:`ConvergeRun`'s bookkeeping. ``ConvergeRun.finish`` is
the one place the two meet: it hands the terminal outcome to
``record_outcome`` next door, because a detached converger's exit code goes
nowhere and that ledger is the only channel by which its verdict reaches a
human.

CONCURRENCY. The single-converger lock below is held for a daemon's WHOLE life
(hours), which is exactly why the outcome ledger does NOT share it — an
``ack`` would block behind a running converger.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_ledger import Discharge  # noqa: E402 — same bootstrap
from main_ci_converge_outcomes import (  # noqa: E402 — same bootstrap
    now_iso,
    open_lock_fd,
    record_outcome,
)
from main_ci_converge_report import SlotReading  # noqa: E402 — same bootstrap
from main_ci_lock import (  # noqa: E402 — sys.path bootstrap must precede the import
    describe_holder,
    stamp_holder,
)
from main_ci_slot import log  # noqa: E402 — same bootstrap


class ConvergerBusy(RuntimeError):
    """Another converger already holds the single-instance lock."""


@contextlib.contextmanager
def converger_lock(path: Path) -> Iterator[None]:
    """Hold the single-converger lock, or raise ``ConvergerBusy`` naming its holder.

    Non-blocking ON PURPOSE. Two ``ensure`` calls racing both spawn a daemon;
    the kernel decides which one takes the lock and the loser exits 0 having
    said so. A "check, then spawn" would leave a window; this does not.
    """
    fd = open_lock_fd(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        holder = describe_holder(path)
        os.close(fd)
        raise ConvergerBusy(
            f"a Main CI batch converger is already live on this host — {holder}"
        ) from exc
    except BaseException:
        os.close(fd)
        raise
    try:
        stamp_holder(fd)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def converger_is_live(path: Path) -> str | None:
    """``describe_holder`` for a live converger, or ``None`` when the lock is free."""
    if not path.exists():
        return None
    fd = open_lock_fd(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return describe_holder(path)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def write_state(path: Path, payload: dict[str, object]) -> None:
    """Publish what the loop knows RIGHT NOW (overwritten every round).

    Best-effort by design: an unwritable state file must never stop the
    convergence it merely DESCRIBES. It is named, never swallowed — and it is
    NOT where a terminal verdict is kept; that is ``record_outcome``, which is
    append-only precisely so a later round cannot overwrite it.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    except OSError as exc:
        log(f"WARNING — could not write the converger state file {path}: {exc}")


class UnreadableState(RuntimeError):
    """The state file EXISTS but cannot be read, parsed, or is not an object."""


def read_state(path: Path) -> dict[str, object]:
    """The last published state, or ``{}`` ONLY when nothing has published one.

    ``{}`` means ONLY "absent". A state file that exists but cannot be read,
    is not JSON, or holds a non-object payload raises :class:`UnreadableState`
    naming the file and the cause: mapping it to ``{}`` made ``status`` report
    "no converger has published a round yet" and exit 0 over a broken file —
    the same conflation #2305 removed from the review snapshot
    (``main_ci_converge_review._read_reported_snapshot``; review MEDIUM on
    #2305, hstack#2315).
    """
    if not path.exists():
        return {}
    try:
        parsed: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UnreadableState(f"the converger state file {path} is unreadable ({exc}).") from exc
    if not isinstance(parsed, dict):
        raise UnreadableState(
            f"the converger state file {path} holds {parsed!r}, not a JSON object of published state."
        )
    return dict(parsed)


class ConvergeRun:
    """One convergence loop's mutable bookkeeping — rounds, redness, last slot.

    Lives here rather than in ``main_ci_converge`` because it IS the
    remembering: ``publish`` overwrites the live state each round and
    ``finish`` durably records the TERMINAL outcome, which is the only way a
    detached converger's verdict reaches anyone (the #7650 HIGH).
    """

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.rounds = 0
        self.saw_red = False
        #: SHAs discharged in a round whose flush returned a RED verdict. Every
        #: one of them sits UNDER that failed run, so naming them is what makes
        #: the outcome actionable: "a merge is broken" with no SHA is the
        #: generic-error defect CLAUDE.md forbids, and it is what a detached
        #: converger would otherwise hand its reader.
        self.red_shas: list[str] = []
        self.slot: SlotReading = []
        self.deadline = time.monotonic() + args.max_sec

    def publish(self, outcome: str, pending: Sequence[str], rc: int | None = None) -> None:
        payload: dict[str, object] = {
            "pid": os.getpid(), "updated_at": now_iso(), "rounds": self.rounds,
            "pending": list(pending), "outcome": outcome, "saw_red": self.saw_red,
            "slot": self.slot,
        }
        if rc is not None:
            payload["last_rc"] = rc
        write_state(self.args.state, payload)

    def note_verdicts(self, discharges: Sequence[Discharge]) -> None:
        """Remember EXACTLY which merges a round's discharges proved RED.

        Read from the discharge records themselves, SHA by SHA. The donor
        inferred them from the flush's exit code plus the ledger rows that
        vanished, which lost a red whenever the same flush then failed its
        dispatch (a different exit code) and labelled green SHAs red in a round
        with mixed verdicts (review HIGH on #2305).
        """
        for result in discharges:
            for verified in result.red:
                if verified.sha not in self.red_shas:
                    self.red_shas.append(verified.sha)
        self.saw_red = bool(self.red_shas)

    def finish(self, outcome: str, rc: int, pending: Sequence[str]) -> int:
        """Publish AND durably record a TERMINAL outcome, then return its code.

        The record is what makes a detached converger's verdict reachable at
        all — see ``main_ci_converge_state``. A zero rc self-acknowledges.
        """
        self.publish(outcome, pending, rc)
        record_outcome(
            self.args.outcomes,
            {
                "rc": rc, "outcome": outcome, "rounds": self.rounds,
                "pending": list(pending), "saw_red": self.saw_red,
                "verified_red": list(self.red_shas),
            },
        )
        return rc

    def out_of_time(self) -> bool:
        """The ROUND cap is reached, or the deadline itself has passed. Not
        "the deadline would pass during the next sleep": that expired the loop a
        whole interval early, so ``--max-sec 60`` with a 300 s interval gave up
        after ONE round (review HIGH on #2305). The sleep is capped instead —
        :meth:`sleep_seconds` — so one last round runs AT the deadline."""
        return self._rounds_exhausted() or time.monotonic() >= self.deadline

    def sleep_seconds(self) -> float:
        """The next sleep: the interval, never past the deadline."""
        return max(0.0, min(float(self.args.interval), self.deadline - time.monotonic()))

    def _rounds_exhausted(self) -> bool:
        cap = int(self.args.max_rounds)
        return bool(cap) and self.rounds >= cap

    def why_stopped(self) -> str:
        if self._rounds_exhausted():
            return f"--max-rounds {self.args.max_rounds} was reached."
        return (
            f"the {self.args.max_sec:g}s convergence deadline expired "
            f"after {self.rounds} round(s)."
        )
