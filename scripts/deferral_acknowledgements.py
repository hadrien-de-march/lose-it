#!/usr/bin/env python3
"""The acknowledgement ledger for ``audit_deferral_trackers``.

Split out of that module when it crossed the 400-line budget (review of
hstack#1576). The seam is a real responsibility boundary, not a line count: the
audit ASKS how each tracker was closed and decides what is a problem, while this
module owns the operator-written allowlist -- its on-disk form, the two shapes it
has had, and the fingerprint an entry is bound to. Nothing here reaches GitHub
and nothing here classifies a closure.

``audit_deferral_trackers`` re-exports these names, so a caller that imported
them from there before the split still works.
"""

from __future__ import annotations

import json
import pathlib
import sys
from typing import NamedTuple

from deferral_tracker_probe import AuditError, Closure


class Acknowledgement(NamedTuple):
    """One allowlist entry: why it was accepted, and WHAT was accepted.

    ``evidence`` is the closure fingerprint the acknowledgement was granted
    for. ``None`` marks a legacy entry that named only a tracker number and so
    covered every future state of it -- refused loudly at use, never honoured.
    """

    reason: str
    evidence: str | None


def closure_evidence(closure: Closure) -> str:
    """The fingerprint an acknowledgement is bound to: ONE close event.

    All FIVE fields. ``kind``/``actor``/``reference`` describe how a tracker was
    closed, and an earlier round argued that a second closure would differ in
    one of them -- it need not. A manual close, a reopen, and a second manual
    close by the same person produce a byte-identical triple, so the event's own
    ``closed_at`` was added to separate them.

    The instant is not enough either, and the timeline logic beside it says so
    outright: GitHub stamps events at SECOND resolution, ``_last_reopen_key``
    exists because close/reopen/re-close inside one second is a shape this probe
    must handle, and round 20 added a timeline-index tie-break for exactly that
    case. A same-actor same-second re-close therefore fingerprinted identically
    to the closure an operator had already signed off, and the acknowledgement
    suppressed a dropped fix nobody had looked at -- the hole this binding
    exists to close, one second wide (round-18 review of hstack#1576).

    ``event_id`` is the forge's own globally unique name for the event, so the
    fingerprint now names ONE close event rather than a second in which one may
    have happened.

    A closure that names an instant must name the event that produced it. A
    builder that dropped the id would silently emit the old four-field
    fingerprint -- the collision above, back, with nothing to see -- so it is
    refused here rather than written out (the same "no hidden failures" call
    the readers make on an unreadable response).

    NO legacy compatibility: a pre-cutover four-field fingerprint does not
    match, and is not made to. Accepting it as a prefix would accept the
    collision it encodes, which is the whole defect. The audit is unreleased,
    so the cost is re-granting the acknowledgements this repository ships --
    done in ``.deferral-audit-acknowledged.json`` in the same commit, from a
    probe of the real events.
    """

    if closure.closed_at and not closure.event_id:
        raise AuditError(
            f"a {closure.kind!r} closure at {closure.closed_at} carries no ClosedEvent id, "
            "so it cannot be fingerprinted: at second resolution the instant alone would "
            "bind an acknowledgement to every closure that happened in that second."
        )
    return (
        f"{closure.kind}:{closure.actor}:{closure.reference}:"
        f"{closure.closed_at}:{closure.event_id}"
    )


def load_acknowledged(path: str | None) -> dict[int, Acknowledgement]:
    """Trackers a human verified at code level, mapped to the evidence.

    Without this the audit ships permanently red: a fix can genuinely land in a
    PR that forgot the closing keyword, and a check that can never go green
    reports nothing at all. Each entry costs a written reason — acknowledging is
    meant to require looking.

    An ABSENT file is deliberately not an error: the rendered watchdog passes the
    flag in every consumer, but the allowlist is a repository-local file that
    ``hstack sync`` does not emit, so most consumers legitimately have none.
    Absent suppresses nothing — the safe direction — and says so out loud, so a
    silent suppression can never be mistaken for it.
    """
    if not path:
        return {}
    file = pathlib.Path(path)
    if not file.exists():
        print(
            f"deferral-tracker audit: no acknowledgement allowlist at {path} — "
            f"0 trackers suppressed, every abnormal closure below is unfiltered.",
            file=sys.stderr,
        )
        return {}
    entries = json.loads(file.read_text(encoding="utf-8"))
    if not isinstance(entries, dict):
        raise AuditError(f"{path}: expected an object mapping tracker number to reason")
    acknowledged: dict[int, Acknowledgement] = {}
    for key, entry in entries.items():
        acknowledged[int(key)] = _parse_acknowledgement(path, key, entry)
    return acknowledged


def _parse_acknowledgement(path: str, key: object, entry: object) -> Acknowledgement:
    """One allowlist value, in either the current or the legacy form."""

    if isinstance(entry, str):
        # Legacy: a bare reason, bound to nothing. Carried through so the
        # refusal at use can name the tracker AND the evidence it now shows.
        if not entry.strip():
            raise AuditError(
                f"{path}: tracker {key!r} has no reason. An acknowledgement without "
                f"evidence is indistinguishable from forgetting the finding."
            )
        return Acknowledgement(entry, None)
    if not isinstance(entry, dict):
        raise AuditError(
            f"{path}: tracker {key!r} is a {type(entry).__name__}; expected an object "
            f'like {{"reason": "...", "evidence": "manual:someone:#123"}}.'
        )
    reason = entry.get("reason")
    evidence = entry.get("evidence")
    if not isinstance(reason, str) or not reason.strip():
        raise AuditError(
            f"{path}: tracker {key!r} has no reason. An acknowledgement without "
            f"evidence is indistinguishable from forgetting the finding."
        )
    if not isinstance(evidence, str) or not evidence.strip():
        raise AuditError(
            f"{path}: tracker {key!r} has no 'evidence'. An acknowledgement must name the "
            "closure it was granted for, or it silences every later state of that tracker "
            "including ones nobody has looked at."
        )
    return Acknowledgement(reason, evidence)


def stale_acknowledgements(
    acknowledged: dict[int, Acknowledgement], seen: set[int]
) -> list[str]:
    """An allowlist entry naming a tracker the scan no longer sees.

    Its own hazard: it silences a number nobody checks, and would silence a
    DIFFERENT tracker if numbers were ever reused.
    """
    return [
        f"#{number} is acknowledged in the audit allowlist but is not a deferral "
        f"tracker in this scan — remove the stale entry."
        for number in sorted(set(acknowledged) - seen)
    ]
