#!/usr/bin/env python3
"""The converger's TERMINAL OUTCOME LEDGER — the raw append-only half.

Split out of ``scripts/main_ci_converge_state.py`` on the 400-line file cap
(agent-review MEDIUM, #7650), along the seam the two halves already had: that
module remembers what a converger is doing RIGHT NOW (its lock, its live
state, its round bookkeeping) and this one remembers what a converger
CONCLUDED, which has to outlive the process by design.

THE LEDGER IS THE POINT. The converger is DETACHED — that is its entire value,
since an agent session ends while the ledger does not — and a detached
process's exit code goes nowhere. A verified RED, an expired deadline, or an
operator-owned refusal would otherwise reach only a log file that, by
construction, nobody is watching.

So every TERMINAL outcome is appended here as one JSON line and stays
UNACKNOWLEDGED until someone says otherwise. A merge wrapper can gate on
reads it before every waiver merge and ``main_ci_converge report`` exits
non-zero while anything is outstanding, so the verdict surfaces on the exact
path an agent already walks rather than waiting to be looked for.

THE REVIEW/ACK CONTRACT MOVED. What used to live here too — the single locked
read that answers both "what do I show?" and "is any of it a PROVEN red?"
(agent-review HIGH, #7650), and the token an ``ack`` must quote back to prove
it is answering the same review it displayed — is now
``scripts/main_ci_converge_review.py``, split out on the SAME 400-line file
cap once this module's own line count made room for it. That module imports
:func:`outcome_lock`, :func:`read_outcome_lines`, :func:`_sha_names` and
:func:`describe_outcome` from here rather than duplicating the ledger primitives.

Only NON-ZERO outcomes are outstanding: a clean convergence is recorded for the
audit trail and is acknowledged the moment it is written, because there is
nothing for anyone to do about it.

CONCURRENCY. The single-converger lock lives next door and is held for a
daemon's WHOLE life (hours), so this ledger cannot use it — an ``ack`` would
block behind a running converger. It takes its own short-lived
``fcntl.flock`` on a sidecar, and every rewrite lands through ``os.replace``
(``main_ci_lock``), so an append racing an acknowledgement is ordered rather
than lost.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import sys
import uuid
from collections.abc import Iterator, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_lock import write_lines_atomically  # noqa: E402 — sys.path bootstrap
from main_ci_slot import log  # noqa: E402 — same bootstrap


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def open_lock_fd(path: Path) -> int:
    """A lock file descriptor for *path*, created if absent.

    Public because the single-converger lock next door opens its own lock the
    same way; one definition rather than two that can drift in permissions or
    in the ``O_CLOEXEC`` flag.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)


@contextlib.contextmanager
def outcome_lock(path: Path) -> Iterator[None]:
    """Short-held exclusive access to the outcome ledger.

    Its OWN lock, never the single-converger one: that is held for a daemon's
    whole life, so an ``ack`` behind it would block for hours. Public — not
    ``_``-prefixed — because ``scripts/main_ci_converge_review.py`` (the
    review/ack half, split out on the 400-line file cap, #7650 MEDIUM) reads
    and mutates the SAME ledger under it.
    """
    fd = open_lock_fd(path.with_suffix(path.suffix + ".lock"))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def read_outcome_lines(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    entries: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            parsed: object = json.loads(line)
        except ValueError:
            # A corrupt line is KEPT visible rather than dropped: silently
            # discarding it could discard the one RED verdict nobody has seen.
            entries.append({"outcome": "UNPARSEABLE", "raw": line, "acknowledged": False})
            continue
        entries.append(dict(parsed) if isinstance(parsed, dict) else {"raw": line})
    return entries


def stamp_outcome(entry: dict[str, object]) -> dict[str, object]:
    """The stamped LINE shape one outcome takes — id, timestamp, pid, ack state.

    Public and separate from :func:`record_outcome` because a SECOND writer
    needs the identical shape without the append: the review's supersession
    pass (``scripts/main_ci_converge_review.py``) acknowledges a superseded
    entry and appends the replacement ``superseded_red`` in ONE atomic
    rewrite, already holding :func:`outcome_lock`. It cannot call
    :func:`record_outcome` for two independent reasons, and both are bugs
    rather than preferences: that function takes the SAME non-reentrant
    ``flock`` (a second acquisition in one process DEADLOCKS), and two
    separate writes can crash in between — leaving the old entry acknowledged
    and the replacement red never recorded, which is the one direction this
    ledger must never fail in.

    One definition of the shape, two writers, so ``id``/``at``/``acknowledged``
    cannot drift apart between them.
    """
    payload: dict[str, object] = {**entry, "at": now_iso(), "pid": os.getpid()}
    raw_rc = payload.get("rc", 0)
    clean = isinstance(raw_rc, int) and raw_rc == 0
    payload.setdefault("acknowledged", clean)
    # A stable identity independent of position or timestamp — the ack-race
    # fix (agent-review HIGH, #7650) keys acknowledgement to exactly the
    # entries a prior `report` showed, and it needs something to key BY that
    # survives the read-modify-write in `acknowledge`.
    payload.setdefault("id", uuid.uuid4().hex)
    return payload


def record_outcome(path: Path, entry: dict[str, object]) -> None:
    """Append ONE terminal outcome. Non-zero ones stay outstanding until acked.

    Written even when the process is about to die: this is the only durable
    trace a DETACHED converger leaves, and the whole reason the HIGH was filed.
    """
    payload = stamp_outcome(entry)
    try:
        with outcome_lock(path):
            existing = read_outcome_lines(path)
            write_lines_atomically(
                path, [json.dumps(e, sort_keys=True) for e in [*existing, payload]]
            )
    except OSError as exc:
        log(f"ERROR — could not record the converger outcome in {path}: {exc}")
        log(f"  The outcome was: {entry}. It is now ONLY in this log.")
        # RE-RAISE. This file is the detached converger's ONLY durable channel:
        # its exit code goes nowhere and its stdout is an unattended log nobody
        # opens unless already suspicious. Swallowing the write failure here
        # left `report`/`outstanding` with nothing to surface, so a verified
        # RED merge read as "no outcome recorded yet" — indistinguishable from
        # a converger still working (agent-review HIGH, #7650).
        #
        # Raising cannot make the outcome durable, but it stops the process
        # CLAIMING it did: the child dies non-zero with a traceback naming the
        # path and the errno, which is the loudest signal still available once
        # the only durable channel is gone (CLAUDE.md, "fail more — no hidden
        # failures").
        raise


def outstanding(path: Path) -> list[dict[str, object]]:
    """Terminal outcomes nobody has acknowledged — the ones still OWED."""
    return [e for e in read_outcome_lines(path) if not e.get("acknowledged")]


def _sha_names(entry: dict[str, object], key: str) -> list[str]:
    """The SHAs recorded under ``key``, as a list, whatever shape they took."""
    value = entry.get(key)
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Sequence):
        return [str(item) for item in value]
    return [str(value)]


def describe_outcome(entry: dict[str, object]) -> str:
    """One line naming EVERY SHA the outcome recorded, RED ones first.

    This was ``entry.get("pending") or entry.get("verified_red") or []``, and
    ``or`` short-circuits: with a multi-SHA ledger where one merge is verified
    RED and another is still pending, the truthy ``pending`` list won and the
    line named ONLY the pending SHA. The broken merge — the single thing this
    alert exists to surface, and the one an agent must act on NOW — went
    unnamed (agent-review HIGH, #7650).

    So both keys are reported, each labelled, and ``verified_red`` is printed
    FIRST because it is the actionable half. A key with no SHAs is omitted
    rather than printed empty, so the common single-outcome line stays short.
    """
    red = _sha_names(entry, "verified_red")
    pending = _sha_names(entry, "pending")
    parts: list[str] = []
    if red:
        parts.append(f"verified_red={', '.join(red)}")
    if pending:
        parts.append(f"pending={', '.join(pending)}")
    names = "; ".join(parts)
    return (
        f"[{entry.get('at', '<unstamped>')}] rc={entry.get('rc', '?')} "
        f"{entry.get('outcome', '<unnamed>')} — {names or 'no SHAs named'}"
    )


#: ``Review``, ``review_outstanding``, ``announce``, ``report_outstanding``,
#: ``acknowledge`` and the token/snapshot machinery live in
#: ``scripts/main_ci_converge_review.py`` (400-line file cap, #7650 MEDIUM).
#: This module keeps only the raw append-only ledger every one of them reads
#: through: ``record_outcome``, ``outstanding``, ``outcome_lock``,
#: ``read_outcome_lines``, and the two SHA-naming helpers above.
