#!/usr/bin/env python3
"""Is an OUTSTANDING converger outcome still the LIVE fact about ``main``?

WHY THIS EXISTS (operator ruling 2026-09-03, "correct its logic")
=================================================================
The outcome ledger is deliberately STICKY: a terminal outcome stays
outstanding until a human says they ACTED on it, and an outstanding
``verified_red`` makes a merge wrapper that gates on it REFUSE every
subsequent waiver merge. What no outcome ever did was RE-CHECK ITSELF against
later evidence — so "unacknowledged" was read as "currently red", forever.

MEASURED on the donor 2026-09-03 ~03:10Z. Its outcome ledger held
one entry from 2026-09-01T21:42:43Z (``rc=26 unconverged``, 16 SHAs under
``verified_red``, 8 under ``pending``, ``acknowledged: false``). Since then
``main`` had advanced ~60 merges AND a later ``workflow_dispatch`` Main CI run
(33708795810, 2026-09-03T02:44Z, head 28e11bcb5 — a descendant of every SHA
that entry named) had COMPLETED. ``report`` still graded those SHAs a PROVEN
RED (rc 24), so every waiver merge was refused — INCLUDING the PR that fixed
the then-current red — until somebody acked a token by hand. The block had
stopped describing main and had become a fact about the ledger.

WHAT SUPERSESSION IS, EXACTLY
=============================
An outstanding outcome is SUPERSEDED when a later COMPLETED full run has
SPOKEN for EVERY SHA the entry names (``verified_red`` ∪ ``pending``):

  * COVERAGE is the same ancestry the discharge already uses —
    ``main_ci_slot.covers`` over real objects: a run whose head DESCENDS from
    a SHA tested code that includes that merge. EVERY named SHA must be
    covered, because the entry is ONE fact — a run covering some of them
    speaks for some of them, which is not the same thing.
  * A VERDICT, never a START. Only ``success``/``failure``
    (``main_ci_slot.VERDICT_CONCLUSIONS``) and only from a run the ledger's own
    discharge would accept (``main_ci_ledger.verdict_run_of``: jobs materialised,
    and not a run whose every test lane was skipped). A
    ``cancelled``, reaped, or ``jobs=0`` run proves NOTHING and never
    supersedes — the identical doctrine ``main_ci_batch`` discharges on (r3
    DESIGN_CONFLICT on #7454).
  * LATER, PROVEN rather than assumed. The run that PRODUCED an outcome
    trivially covers that outcome's SHAs, so "a covering run exists" would
    make every red instantly supersede ITSELF — churn that rewrites the
    verdict without adding evidence. A candidate must therefore have been
    CREATED strictly after the outcome was RECORDED (``createdAt`` > the
    entry's ``at``) and must outrank any ``run_id`` the entry itself names.
    Residual, stated: a run already QUEUED when the outcome was written does
    not supersede it even if it later goes green — the next dispatched one
    does, and an operator ``ack`` is always available. That direction keeps a
    red BLOCKING, which is the safe half.
  * UNPROVABLE IS NOT SUPERSEDED. ``covers`` returning ``None`` (the object is
    absent from this checkout) or raising ``GitProbeError`` (git could not
    answer) leaves the entry OUTSTANDING and says so, per entry, in the
    report. "I cannot prove it" must never read as "it is handled" — that is
    the failure direction this whole mechanism exists to remove.

WHERE THE WRITE HAPPENS: nowhere here. This module only JUDGES;
``scripts/main_ci_converge_resolve.py`` turns a judgement into the bytes the
ledger should hold, and ``scripts/main_ci_converge_review.py`` owns the ledger,
its lock, and the ONE atomic rewrite that applies the plan.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_converge_outcomes import _sha_names  # noqa: E402 — sys.path bootstrap
from main_ci_gh import ProbeError  # noqa: E402 — same bootstrap
from main_ci_ledger import verdict_run_of  # noqa: E402 — same bootstrap
from main_ci_slot import VERDICT_CONCLUSIONS, completed_rows  # noqa: E402 — same bootstrap
from main_ci_slot_git import GitProbeError, covers  # noqa: E402 — same bootstrap

#: The ``outcome`` name a supersession-BY-FAILURE records. A distinct name
#: rather than a re-recorded ``converged``: this entry's whole point is that it
#: names the CURRENT red SHA (the one a fix-forward addresses) and says which
#: run proved it, so ``announce`` can tell a reader that and nothing else can
#: be mistaken for it.
SUPERSEDED_RED = "superseded_red"


@dataclasses.dataclass(frozen=True)
class Supersession:
    """The later COMPLETED run that has SPOKEN for every SHA of one outcome."""

    run_id: int
    head_sha: str
    conclusion: str

    @property
    def red(self) -> bool:
        """Did the superseding run FAIL? Then the block persists, on ITS SHA."""
        return self.conclusion == "failure"

    def describe(self) -> str:
        return f"run {self.run_id} (head {self.head_sha or '<unknown>'}, {self.conclusion})"


@dataclasses.dataclass(frozen=True)
class Verdict:
    """One outcome's supersession judgement, plus every note it owes a reader.

    ``notes`` is not decoration: it is where "a covering run exists but its
    coverage is UNPROVABLE here", "it materialised no jobs" and "it is not
    provably later" are said OUT LOUD. All three leave ``superseded_by``
    ``None``, and a reader told only "still outstanding" cannot tell any of
    them from "no later run has finished yet".
    """

    superseded_by: Supersession | None
    notes: tuple[str, ...] = ()


def entry_name(entry: dict[str, object]) -> str:
    """How one ledger entry is referred to in a note — its id and its outcome."""
    return f"outcome {entry.get('id', '<unstamped>')} ({entry.get('outcome', '<unnamed>')})"


def entry_shas(entry: dict[str, object]) -> list[str]:
    """EVERY SHA an outcome names — ``verified_red`` first, then ``pending``.

    The union, deliberately: a later run supersedes the entry only by speaking
    for the whole fact it records, and an entry that is part-red-part-pending
    (the measured 2026-09-01 shape: 16 red, 8 pending) is ONE fact.
    """
    names: list[str] = []
    for key in ("verified_red", "pending"):
        for sha in _sha_names(entry, key):
            if sha and sha not in names:
                names.append(sha)
    return names


def _as_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _parse_iso(raw: object) -> dt.datetime | None:
    """A UTC-aware timestamp, or ``None`` when the value cannot be trusted.

    ``None`` is load-bearing: an unparseable timestamp means lateness cannot
    be PROVEN, and the caller then refuses to supersede rather than guessing
    an order. GitHub stamps ``createdAt`` with a trailing ``Z`` and the ledger
    stamps ``at`` with ``+00:00``; both are accepted, a naive value is read as
    UTC (both writers are UTC by construction).
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)


class SupersedeProbe:
    """ONE reading of the COMPLETED full-run slot, reused across every entry.

    A class rather than a function because a review judges every outstanding
    entry and both expensive reads — the ``gh run list`` and the per-run job
    count — are the SAME question for all of them. Re-asking per entry would
    multiply the API calls by the size of the ledger and could return
    DIFFERENT answers within one review, which is the two-reads-one-answer
    defect #7650 already filed once.
    """

    def __init__(self) -> None:
        self._rows: tuple[dict[str, object], ...] | None = None
        self._unreadable: str | None = None
        #: run id → whether ``verdict_run_of`` accepts it as a verdict, or
        #: ``None`` when its jobs were unreadable.
        self._verified: dict[int, bool | None] = {}
        # Ancestry itself no longer needs a cache HERE: a 24-SHA entry against
        # a 50-row listing is up to 1200 `git merge-base` forks, and a review
        # judges several entries that name overlapping SHAs — the same
        # question, asked on the MERGE path where the wait is a person's — but
        # `main_ci_slot.covers` now memoises every DEFINITIVE answer
        # PROCESS-WIDE (#10926), which is strictly the same saving without a
        # second cache to keep consistent with the first. `_ancestry` below is
        # kept as the one call site so every caller in this module still reads
        # the same name, but it no longer owns any state.

    def _rows_or_note(self) -> tuple[tuple[dict[str, object], ...], str | None]:
        """The candidate rows, read at most ONCE, or why they are unreadable.

        Lazy so a review with nothing outstanding — the ordinary case on every
        waiver merge — makes no API call at all. ``completed_rows`` already
        asks GitHub for ``main-ci.yml`` + ``--branch main`` +
        ``--event workflow_dispatch`` + ``--status completed``, so every row
        here is by construction a completed full run in THIS slot.
        """
        if self._rows is None:
            try:
                self._rows = tuple(completed_rows())
            except ProbeError as exc:
                self._rows = ()
                self._unreadable = (
                    "the COMPLETED Main CI run listing is UNREADABLE, so NO outcome can be "
                    f"proven superseded and every one stays outstanding: {exc}"
                )
        return self._rows, self._unreadable

    def judge(self, entry: dict[str, object], repo_root: Path) -> Verdict:
        """Has a later COMPLETED run spoken for every SHA *entry* names?"""
        rows, unreadable = self._rows_or_note()
        if unreadable is not None:
            return Verdict(None, (unreadable,))
        shas = entry_shas(entry)
        if not shas:
            return Verdict(None, (
                f"{entry_name(entry)} names no SHA, so no run can speak for it — it stays "
                "outstanding until somebody acks it.",
            ))
        recorded = _parse_iso(entry.get("at"))
        if recorded is None:
            return Verdict(None, (
                f"{entry_name(entry)} has no parseable 'at' timestamp ({entry.get('at')!r}), so "
                "no run can be PROVEN later than it — NOT superseded.",
            ))
        return self._first_speaking_run(entry, shas, recorded, rows, repo_root)

    def _first_speaking_run(
        self,
        entry: dict[str, object],
        shas: Sequence[str],
        recorded: dt.datetime,
        rows: Sequence[dict[str, object]],
        repo_root: Path,
    ) -> Verdict:
        """The newest qualifying run, or ``None`` plus every note owed.

        Newest-first, and the cheap filters run first: a row's own conclusion
        (no call), then coverage (local ``git``), then lateness, then the
        verdict check (one ``gh run view``). Coverage BEFORE lateness on purpose — a
        covering-but-not-later run is the one an operator most needs named,
        and only a covering run earns a note at all.
        """
        notes: list[str] = []
        floor = _as_int(entry.get("run_id"))
        for row in rows:
            conclusion = str(row.get("conclusion") or "")
            if conclusion not in VERDICT_CONCLUSIONS:
                continue
            speaks = self._speaks(row, shas, floor, recorded, repo_root, notes)
            if speaks is None:
                # UNKNOWN is never "no": an unreadable NEWER run may be the red
                # that matters, so no OLDER run may speak past it — whichever
                # check could not answer (review HIGHs on #2305, rounds 3-4).
                notes.append("a newer run's verdict is UNKNOWN (above), so no OLDER run supersedes this now.")
                return Verdict(None, tuple(notes))
            if speaks:
                run_id = int(str(row["databaseId"]))
                return Verdict(Supersession(run_id, str(row.get("headSha") or ""), conclusion), tuple(notes))
        return Verdict(None, tuple(notes))

    def _speaks(
        self, row: dict[str, object], shas: Sequence[str], floor: int | None,
        recorded: dt.datetime, repo_root: Path, notes: list[str],
    ) -> bool | None:
        """Does this verdict row speak for every SHA? ``None`` = UNKNOWN: its id,
        ancestry, creation time or jobs could not be read. Every check is
        three-valued, and the first non-``True`` answer is the row's answer."""
        run_id = _as_int(row.get("databaseId"))
        if run_id is None:
            notes.append(f"a completed run has an unreadable id ({row.get('databaseId')!r}).")
            return None
        answer = self._covers_every(shas, str(row.get("headSha") or ""), run_id, repo_root, notes)
        if answer is True:
            answer = _is_later(row, run_id, floor, recorded, notes)
        if answer is True:
            answer = self._a_verdict(row, run_id, notes)
        return answer

    def _covers_every(
        self,
        shas: Sequence[str],
        head: str,
        run_id: int,
        repo_root: Path,
        notes: list[str],
    ) -> bool | None:
        """Is EVERY SHA an ancestor of ``head``? ``False`` as soon as one SHA is
        PROVEN not covered; else ``None`` (+ a note) if any is unprovable."""
        unknown = False
        for sha in shas:
            covered = self._ancestry(sha, head, run_id, repo_root, notes)
            if covered is False:
                return False
            unknown = unknown or covered is None
        return None if unknown else True

    def _ancestry(self, sha: str, head: str, run_id: int, repo_root: Path, notes: list[str]) -> bool | None:
        """``covers``, with an unprovable answer NOTED: ``None`` for a missing
        object or a git failure alike. ``covers`` memoises only DEFINITIVE
        answers, so a transient failure is re-asked next review, never frozen."""
        try:
            covered = covers(sha, head, repo_root)
        except GitProbeError as exc:
            notes.append(f"whether run {run_id} covers {sha} is UNDECIDABLE — git itself failed ({exc}).")
            return None
        if covered is None:
            notes.append(
                f"whether run {run_id} covers {sha} is UNPROVABLE in this checkout (the object is missing): "
                "'cannot prove' is never 'handled' — fetch the object or ack the outcome by hand."
            )
        return covered

    def _a_verdict(self, row: dict[str, object], run_id: int, notes: list[str]) -> bool | None:
        """Would the ledger's own discharge accept this run as a VERDICT?

        One definition, ``main_ci_ledger.verdict_run_of``: a run with no jobs,
        or whose every declared test lane was SKIPPED, completed without
        measuring the code, so it can no more retire a red here than it can
        discharge a ledger SHA there (review HIGH on #2305: a job count alone
        let a ``success`` with skipped test lanes clear a genuine red).
        ``None`` = its jobs were unreadable: UNKNOWN, which the caller must not
        read as "no" and skip past.
        """
        if run_id not in self._verified:
            self._verified[run_id] = self._read_verdict(row, run_id, notes)
        accepted = self._verified[run_id]
        if accepted is False:
            notes.append(
                f"run {run_id} covers this outcome but verified NOTHING — no jobs, or every test "
                "lane skipped (see the log line above). It does NOT supersede."
            )
        return accepted

    def _read_verdict(self, row: dict[str, object], run_id: int, notes: list[str]) -> bool | None:
        try:
            return verdict_run_of(row) is not None
        except ProbeError as exc:
            notes.append(
                f"run {run_id} covers this outcome but its jobs are UNREADABLE ({exc}) — its verdict "
                "is UNKNOWN, so neither it nor any OLDER run supersedes this outcome now."
            )
            return None


def _is_later(
    row: dict[str, object],
    run_id: int,
    floor: int | None,
    recorded: dt.datetime,
    notes: list[str],
) -> bool | None:
    """Was this run created AFTER the outcome was recorded? ``None`` when its
    ``createdAt`` is unparseable: lateness is then UNKNOWN, never "no"."""
    if floor is not None and run_id <= floor:
        return False
    created = _parse_iso(row.get("createdAt"))
    if created is None:
        notes.append(
            f"run {run_id} covers this outcome but its createdAt is unparseable "
            f"({row.get('createdAt')!r}), so whether it is later is UNKNOWN."
        )
        return None
    if created <= recorded:
        notes.append(
            f"run {run_id} covers this outcome but was created {created.isoformat()}, not after "
            f"the outcome was recorded {recorded.isoformat()} — a run that already existed "
            "cannot supersede the outcome that reported it."
        )
        return False
    return True


def already_superseded_red(entries: Sequence[dict[str, object]], run_id: int) -> bool:
    """Has this run's RED already been recorded — outstanding OR acknowledged?

    Idempotence across re-reviews, and it must consider ACKNOWLEDGED entries
    too: an operator who acted on the ``superseded_red`` and acked it must not
    have it re-minted by the next ``report``, which would make the block
    unclearable — the exact deadlock this whole mechanism removes.
    """
    return any(
        str(entry.get("outcome")) == SUPERSEDED_RED and _as_int(entry.get("run_id")) == run_id
        for entry in entries
    )
