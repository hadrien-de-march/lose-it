#!/usr/bin/env python3
"""What a SUPERSESSION PASS makes the outcome ledger BE.

The third of the ledger's three modules, split at the seam the other two
already draw: ``scripts/main_ci_converge_outcomes.py`` owns the raw
append-only lines, ``scripts/main_ci_converge_review.py`` owns the
review/ack TOKEN contract and performs the write, and
``scripts/main_ci_converge_supersede.py`` JUDGES one entry against the later
COMPLETED full runs. This module is what turns a pile of per-entry judgements
into the exact bytes the ledger should now hold.

It is a PLANNER, and that is load-bearing (operator ruling 2026-09-03).
Acknowledging a superseded entry and appending the replacement
``superseded_red`` must reach disk as ONE ``os.replace``: two independent
writes can crash in between, leaving the stale entry cleared and the CURRENT
red never recorded — a block that vanishes rather than moves, which is the one
direction this ledger must never fail in. So nothing here touches the
filesystem; :func:`main_ci_converge_review.review_outstanding` applies the
plan under the lock it already holds.
"""

from __future__ import annotations

import dataclasses
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_batch import RC_VERIFIED_RED  # noqa: E402 — sys.path bootstrap
from main_ci_converge_outcomes import (  # noqa: E402 — same bootstrap
    now_iso,
    stamp_outcome,
)
from main_ci_converge_supersede import (  # noqa: E402 — same bootstrap
    SUPERSEDED_RED,
    SupersedeProbe,
    Supersession,
    already_superseded_red,
    entry_name,
)


def acknowledged_as_superseded(
    entry: dict[str, object], by: Supersession
) -> dict[str, object]:
    """*entry*, acknowledged BECAUSE a later run spoke for all of its SHAs.

    Acknowledged, never deleted, and the stamped ``superseded_*`` fields say
    WHY it stopped being outstanding — which a bare ack would not.
    """
    at = now_iso()
    return {
        **entry,
        "acknowledged": True,
        "acked_at": at,
        "superseded_by": by.run_id,
        "superseded_at": at,
        "superseded_conclusion": by.conclusion,
    }


def superseded_red_body(entry: dict[str, object], by: Supersession) -> dict[str, object]:
    """The NEW outcome a supersession-by-FAILURE records — the CURRENT red.

    The block must persist (main IS red) but must stop naming SHAs a later run
    has already spoken past: it names the failing run's OWN head, which is the
    SHA a fix-forward addresses, and the run id that proved it.
    """
    return {
        "rc": RC_VERIFIED_RED,
        "outcome": SUPERSEDED_RED,
        "verified_red": [by.head_sha],
        "pending": [],
        "superseded_from": str(entry.get("id", "<unstamped>")),
        "run_id": by.run_id,
    }


@dataclasses.dataclass(frozen=True)
class Resolution:
    """What ONE supersession pass would make the ledger BE.

    Planned as a value, applied as a single ``os.replace``: acknowledging a
    superseded entry and appending its replacement ``superseded_red`` must be
    ONE write, or a crash between two writes leaves the stale entry cleared
    and the current red never recorded — losing the block entirely, which is
    the one direction this ledger must never fail in.
    """

    #: The WHOLE new ledger, in order: every line as it should now read,
    #: followed by whatever this pass appended.
    ledger: tuple[dict[str, object], ...]
    #: What is STILL outstanding afterwards — what a review displays.
    remaining: tuple[dict[str, object], ...]
    #: Everything a reader is owed about the pass, entry by entry.
    notes: tuple[str, ...]
    #: Did anything actually change? No change ⇒ no write, so a plain
    #: ``report`` on a settled ledger stays read-only in practice.
    changed: bool


class _Resolver:
    """Applies :class:`SupersedeProbe`'s judgement to a whole ledger read.

    A class only because the per-entry step appends to four collections at
    once; splitting it across free functions would mean threading all four
    through every call, which is the shape that drifts.
    """

    def __init__(self, entries: Sequence[dict[str, object]], repo_root: Path) -> None:
        self._all = list(entries)
        self._repo_root = repo_root
        self._probe = SupersedeProbe()
        self._lines: list[dict[str, object]] = []
        self._remaining: list[dict[str, object]] = []
        self._appended: list[dict[str, object]] = []
        self._notes: list[str] = []
        self._changed = False

    def resolve(self) -> Resolution:
        for entry in self._all:
            self._one(entry)
        return Resolution(
            tuple([*self._lines, *self._appended]),
            tuple(self._remaining),
            tuple(self._notes),
            self._changed,
        )

    def _one(self, entry: dict[str, object]) -> None:
        if entry.get("acknowledged"):
            self._lines.append(entry)
            return
        verdict = self._probe.judge(entry, self._repo_root)
        self._notes.extend(verdict.notes)
        if verdict.superseded_by is None:
            self._lines.append(entry)
            self._remaining.append(entry)
            return
        self._supersede(entry, verdict.superseded_by)

    def _supersede(self, entry: dict[str, object], by: Supersession) -> None:
        """Retire *entry*, and — only for a FAILING run — replace the block."""
        self._lines.append(acknowledged_as_superseded(entry, by))
        self._changed = True
        self._notes.append(
            f"{entry_name(entry)} is SUPERSEDED by {by.describe()}, which covers every SHA it "
            "named — auto-acknowledged; it no longer blocks a waiver merge."
        )
        if not by.red:
            return
        if already_superseded_red([*self._all, *self._appended], by.run_id):
            self._notes.append(
                f"  run {by.run_id}'s RED is already recorded in this ledger — not duplicated."
            )
            return
        fresh = stamp_outcome(superseded_red_body(entry, by))
        self._appended.append(fresh)
        self._remaining.append(fresh)
        self._notes.append(
            f"  but {by.describe()} FAILED, so the block persists on the CURRENT red SHA "
            f"{by.head_sha} — recorded as a fresh {SUPERSEDED_RED} outcome."
        )


def resolve_supersessions(
    entries: Sequence[dict[str, object]], repo_root: Path
) -> Resolution:
    """Judge every outstanding entry against the later COMPLETED runs."""
    return _Resolver(entries, repo_root).resolve()
