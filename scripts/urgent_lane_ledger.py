#!/usr/bin/env python3
"""The urgent merge lane's ledger: the cap that bounds how many lane merges one incident may take.

One JSON line per event, appended under an exclusive ``flock`` so two lane merges of one incident
cannot both pass the cap:

* ``reserve``: written BEFORE the merge, under the lock, only when the incident still has room;
* ``merged``: written after the merge landed, naming the reservation;
* ``aborted``: written when the merge provably did not land, releasing its reservation.

The cap counts every reservation that was not aborted, so a crash between the reservation and the
merge keeps its slot taken: the cap fails closed. ``scripts/urgent_lane.py`` writes those three.

The post-merge review (danger plan row H3) appends, each naming the reservation ``id`` of its merge:
``review_dispatched`` (the Agent Review run on the merged PR), ``review_verdict``, ``followup`` (the
issue a HIGH or MEDIUM opened), ``fixer`` (the fixer hook started), ``lane_closed`` (a DESIGN_CONFLICT
closed the lane for the incident) and ``lane_reopened`` (a ``DECIDED:`` answered it). A closed
incident takes no lane merge until it is reopened (:func:`closure_refusal`, read by the cap).
"""

from __future__ import annotations

import fcntl
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

#: Founders' decision 2026-12-17: at most three lane merges per incident; more is their call.
MAX_MERGES_PER_INCIDENT = 3
#: Same decision: no lane merge for an incident older than 24 h.
MAX_INCIDENT_AGE = timedelta(hours=24)
LANE_EVENTS = ("reserve", "merged", "aborted")
REVIEW_EVENTS = ("review_dispatched", "review_verdict", "followup", "fixer", "lane_closed", "lane_reopened")
EVENTS = LANE_EVENTS + REVIEW_EVENTS


class LedgerError(Exception):
    """The ledger cannot be read or written; the lane refuses rather than guess its count."""


class CapRefused(Exception):
    """The incident has no lane merge left, or is too old for one."""


def _parse_ts(value: object, where: str) -> datetime:
    if not isinstance(value, str):
        raise LedgerError(f"{where}: `ts` must be an ISO-8601 string, got {value!r}")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise LedgerError(f"{where}: `ts` {value!r} is not ISO-8601") from exc
    if stamp.tzinfo is None:
        raise LedgerError(f"{where}: `ts` {value!r} carries no time zone")
    return stamp


def read_events(ledger: Path) -> list[dict[str, object]]:
    """Every event of the ledger; a missing file is an empty ledger, a malformed line an error."""
    if not ledger.exists():
        return []
    events: list[dict[str, object]] = []
    for number, line in enumerate(ledger.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        where = f"{ledger}:{number}"
        try:
            event = json.loads(line)
        except ValueError as exc:
            raise LedgerError(f"{where}: not JSON ({exc})") from exc
        if not isinstance(event, dict) or event.get("event") not in EVENTS:
            raise LedgerError(f"{where}: expected an object whose `event` is one of {EVENTS}, got {line[:120]!r}")
        _parse_ts(event.get("ts"), where)
        events.append(event)
    return events


def incident_key(value: object) -> int:
    """The incident's numeric issue-comment id: the cap's key, whatever the spelling of its URL.

    GitHub serves ``Acme/Repo`` and ``acme/repo`` as one comment, so keying the cap by the URL text
    would let a respelled URL take three more lane merges; the comment id is global and unique.
    """
    _, marker, comment = value.rpartition("#issuecomment-") if isinstance(value, str) else ("", "", "")
    if not marker or not comment.isdecimal():
        raise LedgerError(f"incident {value!r} is not a GitHub issue-comment URL ending in #issuecomment-<id>")
    return int(comment)


def incident_standing(events: list[dict[str, object]], incident: str) -> tuple[int, datetime | None]:
    """How many live reservations the incident holds, and when its first one was taken."""
    aborted = {e.get("id") for e in events if e.get("event") == "aborted"}
    key = incident_key(incident)
    live = [e for e in events if e.get("event") == "reserve" and incident_key(e.get("incident")) == key
            and e.get("id") not in aborted]
    first = min((_parse_ts(e.get("ts"), "ledger") for e in live), default=None)
    return len(live), first


def open_closures(events: list[dict[str, object]], key: int) -> list[dict[str, object]]:
    """The closing lines of the incident's closures no ``lane_reopened`` answered, replayed in ledger order.

    A recorded DESIGN_CONFLICT verdict opens a closure by itself (a failed decision comment or fixer never
    leaves the lane open) and ``lane_closed`` joins it; ``lane_reopened`` answers only the closures recorded
    before it, so a NEW conflict recorded after a reopening closes the lane again until its own ``DECIDED:``.
    """
    active: dict[str, list[dict[str, object]]] = {}
    for event in events:
        kind, reservation = event.get("event"), str(event.get("id"))
        if kind == "lane_reopened":
            active.pop(reservation, None)
        elif kind == "review_verdict" and event.get("design_conflict") and incident_key(event.get("incident")) == key:
            active[reservation] = [event]  # a new conflict: a reopening of an earlier one does not answer it
        elif kind == "lane_closed" and incident_key(event.get("incident")) == key:
            active.setdefault(reservation, []).append(event)
    return [line for lines in active.values() for line in lines]


def closure_refusal(events: list[dict[str, object]], incident: str) -> str | None:
    """Danger plan row H3: a DESIGN_CONFLICT in the review of a lane merge closes the lane for its incident."""
    closed = open_closures(events, incident_key(incident))
    if not closed:
        return None
    where = next((e.get("comment") for e in closed if e.get("event") == "lane_closed"), closed[0].get("verdict_url"))
    return (f"closed: the post-merge review of lane PR #{closed[0].get('pr')} found a DESIGN_CONFLICT ({where}), so "
            f"the lane is closed for incident {incident} until a top-level `DECIDED:` comment on that PR answers it "
            "and `python3 scripts/urgent_lane_review.py tick` reads it")


def cap_refusal(events: list[dict[str, object]], incident: str, now: datetime) -> str | None:
    """The cap clause the incident breaks (a closure first), or None when it still has room."""
    closure = closure_refusal(events, incident)
    if closure is not None:
        return closure
    taken, first = incident_standing(events, incident)
    if taken >= MAX_MERGES_PER_INCIDENT:
        return (f"cap: incident {incident} already took {taken} lane merge(s), the most one incident may take "
                f"is {MAX_MERGES_PER_INCIDENT}; further merges take the normal gate")
    if first is not None and now - first > MAX_INCIDENT_AGE:
        return (f"cap: incident {incident} took its first lane merge at {first.isoformat()}, more than "
                f"{int(MAX_INCIDENT_AGE.total_seconds() // 3600)} h ago; the lane is closed for it")
    return None


@contextmanager
def locked(ledger: Path) -> Iterator[None]:
    """Hold the ledger's exclusive lock (a sibling ``.lock`` file) for the block."""
    try:
        ledger.parent.mkdir(parents=True, exist_ok=True)
        handle = open(ledger.with_name(ledger.name + ".lock"), "a", encoding="utf-8")  # noqa: SIM115
    except OSError as exc:
        raise LedgerError(f"cannot open the lock of ledger {ledger}: {exc}") from exc
    with handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _append(ledger: Path, event: dict[str, object]) -> None:
    try:
        with ledger.open("a", encoding="utf-8") as out:
            out.write(json.dumps(event, sort_keys=True) + "\n")
    except OSError as exc:
        raise LedgerError(f"cannot append to ledger {ledger}: {exc}") from exc


def reserve(ledger: Path, entry: dict[str, object], now: datetime) -> str:
    """Take one of the incident's lane merges, under the lock; raise :class:`CapRefused` when none is left."""
    incident = str(entry["incident"])
    with locked(ledger):
        refusal = cap_refusal(read_events(ledger), incident, now)
        if refusal is not None:
            raise CapRefused(refusal)
        reservation = uuid.uuid4().hex
        _append(ledger, {**entry, "event": "reserve", "id": reservation, "ts": now.isoformat()})
    return reservation


def record(ledger: Path, event: str, fields: dict[str, object]) -> None:
    """Append one post-merge review event (row H3) under the lock; ``fields`` names the merge's ``id``."""
    if event not in REVIEW_EVENTS or not isinstance(fields.get("id"), str):
        raise LedgerError(f"record: {event!r} is not a review event of {REVIEW_EVENTS}, or names no reservation id")
    with locked(ledger):
        _append(ledger, {**fields, "event": event, "ts": datetime.now(UTC).isoformat()})


def settle(ledger: Path, reservation: str, event: str, entry: dict[str, object]) -> None:
    """Record what became of a reservation: ``merged`` or ``aborted``."""
    if event not in ("merged", "aborted"):
        raise LedgerError(f"settle: event must be merged or aborted, got {event!r}")
    with locked(ledger):
        known = {e.get("id") for e in read_events(ledger) if e.get("event") == "reserve"}
        if reservation not in known:
            raise LedgerError(f"settle: ledger {ledger} holds no reservation {reservation!r}")
        _append(ledger, {**entry, "event": event, "id": reservation, "ts": datetime.now(UTC).isoformat()})
