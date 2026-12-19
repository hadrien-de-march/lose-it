#!/usr/bin/env python3
"""One Main CI full run, reduced to what the ONE full-run slot needs to know.

:class:`Run` is the model half of ``main_ci_slot.py`` — pure, with no ``gh`` or
``git`` call in it — and ``Run.describe`` is the one line every caller prints
about a run; :class:`Slot` is one pre-dispatch reading of the slot, and
``run_id_of``/``attempt_of``/``in_slot`` validate one listed row. Three
readings are load-bearing and are never inferred from something cheaper:

  * a run is LIVE iff its status is not ``completed``. GitHub does not promise
    which unfinished status it reports, so the negative is tested, never a
    literal;
  * a run is EXECUTING iff it has materialised JOBS. ``status`` cannot say so —
    a run reads ``queued`` both while its jobs execute and when it has none;
  * a COMPLETED run PROVED NOTHING when no declared test job ran and nothing
    failed except control, advisory and aggregate jobs — and a control job's
    failure is exempt only where THAT job is proven, on its own steps, to have
    died before its checkout. The proof travels with the job
    (:class:`JobOutcome`), never with its name: two jobs can share a name, and
    one's proof must not excuse the other's failure.

Every "cannot tell" reads toward KEEPING a verdict: a partial job list, a blank
conclusion, a consumer that declared no test jobs at all
(``main_ci.test_job_prefixes`` empty), and a RERUN whose earlier attempts this
reading never opened (:attr:`Run.attempt_history_unread`) all make
``proved_nothing`` false. An unprovable claim never discards a RED.

Ported from the porting program's donor ``main_ci_slot.py`` by Prompt 13 of
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.

Guard test: tests/test_main_ci_false_red_no_lanes.py
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from typing import NamedTuple

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from main_ci_gh import ProbeError  # noqa: E402
from main_ci_job_shape import (  # noqa: E402
    CONTROL_JOB_NAMES,
    LANE_FAILED,
    SKIPPED_CONCLUSIONS,
    YIELD_JOB_NAME,
    is_advisory,
    is_aggregate,
    is_test_job,
)


class JobOutcome(NamedTuple):
    """One materialised job, reduced to the three things the slot asks."""

    name: str
    #: GitHub's own conclusion, or ``""`` for a job that has not finished.
    conclusion: str
    #: THIS job is PROVEN, on its own steps, to have failed at or before its
    #: first checkout step.
    failed_before_code: bool


@dataclasses.dataclass(frozen=True)
class Run:
    """One Main CI run in the full-run slot."""

    run_id: int
    head_sha: str
    status: str
    conclusion: str
    jobs: int
    #: Every materialised job, in API order, each with its OWN conclusion and
    #: its OWN pre-code proof — one record per job, so nothing has to stay
    #: aligned and no proof is shared by name.
    outcomes: tuple[JobOutcome, ...] = ()
    #: The consumer's ``main_ci.test_job_prefixes``. Empty = no test job is
    #: declared, so silence can never be proven and ``proved_nothing`` is false.
    test_job_prefixes: tuple[str, ...] = ()
    #: The event that started it (``workflow_dispatch``, ``schedule``, ...).
    #: Blank when the payload did not say — never guessed.
    event: str = ""
    #: Which attempt of the run this reading describes; 0 = not read. A rerun
    #: reuses the run id, so an eviction is judged per ATTEMPT.
    attempt: int = 0

    @property
    def job_names(self) -> tuple[str, ...]:
        """Every materialised job name, in API order."""
        return tuple(outcome.name for outcome in self.outcomes)

    @property
    def job_conclusions(self) -> tuple[str, ...]:
        """Every materialised job's conclusion, in API order."""
        return tuple(outcome.conclusion for outcome in self.outcomes)

    @property
    def live(self) -> bool:
        """Unfinished, whichever unfinished status GitHub chose to report."""
        return self.status != "completed"

    @property
    def executing(self) -> bool:
        """``jobs > 0`` — GitHub materialises jobs only once a run starts."""
        return self.jobs > 0

    @property
    def yielding(self) -> bool:
        """Started, yet waiting in the pool-fairness yield with no lane begun.

        The yield job must be PRESENT, not merely tolerated: a push run skips
        the yield entirely, and during its selector job it would otherwise
        satisfy "only control jobs so far" and be reported as yielding.
        """
        if not self.executing or not self.live or YIELD_JOB_NAME not in self.job_names:
            return False
        return all(name in CONTROL_JOB_NAMES for name in self.job_names)

    @property
    def proved_nothing(self) -> bool:
        """COMPLETED, yet it measured NOTHING about the code.

        The shape it exists for: the selector died in the checkout on a stale
        ``.git/index.lock``, every lane was ``skipped``, the run concluded
        ``failure`` — and a ledger reading that conclusion told sixteen merges
        their code was broken on ``main`` when no test had touched it.

        A rerun is never GRANTED the claim on its own attempt's jobs — see
        :attr:`attempt_history_unread`.
        """
        return self.attempt_proved_nothing and not self.attempt_history_unread

    @property
    def attempt_history_unread(self) -> bool:
        """This reading is of attempt 2 or later, and it never read the earlier ones.

        GitHub can re-run a SUBSET of a run's jobs, so attempt 2 of a run whose
        attempt 1 failed ``pytest-unit`` can materialise the exempt aggregate
        job alone. Read attempt-locally that is indistinguishable from silence
        — no test job present, nothing failed that counts — and it would
        discard attempt 1's real RED. Pinning the jobs to ONE attempt is
        deliberate (a newer attempt must not vouch for an older one), so the
        unread history is STATED here rather than papered over by reading
        across attempts.
        """
        return self.attempt > 1

    @property
    def attempt_proved_nothing(self) -> bool:
        """:attr:`proved_nothing`, judged on THIS attempt's jobs alone — which is
        the whole claim only for a first attempt."""
        if not self._fully_read():
            return False
        if any(
            is_test_job(outcome.name, self.test_job_prefixes) and outcome.conclusion not in SKIPPED_CONCLUSIONS
            for outcome in self.outcomes
        ):
            return False
        return not any(_failure_is_a_verdict(outcome) for outcome in self.outcomes)

    def _fully_read(self) -> bool:
        """Completed, every counted job described and concluded, test jobs declared.

        Each clause that fails is a partial READING, and an empty list would
        satisfy "no lane ran" and "nothing failed" vacuously — so each keeps
        the verdict rather than claiming silence.
        """
        return (
            not self.live
            and self.executing
            and bool(self.test_job_prefixes)
            and len(self.outcomes) == self.jobs
            and all(outcome.conclusion for outcome in self.outcomes)
        )

    def describe(self) -> str:
        """The one line every caller prints — including what the status hides."""
        state = self.status if self.live else f"{self.status}/{self.conclusion or 'none'}"
        detail = f"jobs={self.jobs}"
        if self.yielding:
            detail += " — YIELDING to open-PR CI, no lane started yet"
        elif self.proved_nothing:
            detail += " — NO test job ran; it measured nothing about the code"
        elif self.attempt_proved_nothing and self.attempt_history_unread:
            detail += f" — NO test job ran in attempt {self.attempt}, but {self._earlier_attempts} unread"
        return f"run {self.run_id} (head {self.head_sha or '<unknown>'}, {state}, {detail})"

    @property
    def _earlier_attempts(self) -> str:
        """The attempts this reading did not open, as ``describe`` names them."""
        if self.attempt == 2:
            return "attempt 1 is"
        return f"attempts 1-{self.attempt - 1} are"


def _failure_is_a_verdict(outcome: JobOutcome) -> bool:
    """A failed job that is not advisory, not an aggregate, and not a control job
    proven — on its OWN steps — to have died before its checkout."""
    return (
        outcome.conclusion in LANE_FAILED
        and not is_advisory(outcome.name)
        and not is_aggregate(outcome.name)
        and not (outcome.name in CONTROL_JOB_NAMES and outcome.failed_before_code)
    )


#: ``(run id, attempt)`` — what one listing of a run actually describes.
Observation = tuple[int, int]

#: The one event whose runs live in a DIFFERENT concurrency group.
PUSH_EVENT = "push"


def run_id_of(row: dict[str, object]) -> int:
    """The row's ``databaseId`` as an int, or :class:`ProbeError`."""
    try:
        return int(str(row["databaseId"]))
    except (KeyError, ValueError) as exc:
        raise ProbeError(f"gh run list row has no integer databaseId: {row!r}") from exc


def attempt_of(row: dict[str, object]) -> int:
    """The row's ``attempt`` — which attempt its status and conclusion describe.

    A rerun reuses the run id, so the id alone cannot pin the jobs to the
    conclusion. A row without a usable attempt is refused, never assumed to be 1.
    """
    attempt = row.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        raise ProbeError(
            f"gh run list row carries no usable attempt number: {row!r}; its jobs cannot be pinned "
            f"to the attempt its conclusion describes."
        )
    return attempt


def observation_of(row: dict[str, object]) -> Observation:
    """``(run id, attempt)`` of a listed row."""
    return run_id_of(row), attempt_of(row)


def in_slot(row: dict[str, object]) -> bool:
    """Every non-push run shares the ``-full`` group. A row that names no event is
    KEPT: an invisible live run is one a dispatch evicts."""
    return str(row.get("event") or "") != PUSH_EVENT


@dataclasses.dataclass(frozen=True)
class Slot:
    """ONE reading of the full-run slot, taken BEFORE a dispatch."""

    #: The highest run id seen — the baseline "our dispatch is newer than this".
    newest_id: int
    #: Every UNFINISHED run at reading time, each on its freshest listing.
    live: tuple[Run, ...]
    #: Every ``(run id, attempt)`` the reading saw at all, finished ones included.
    #: Attempts, not ids: a rerun reuses the id, and a seen attempt 1 must not
    #: vouch for an attempt 2 that started after the look.
    seen: frozenset[Observation]

    @property
    def seen_runs(self) -> frozenset[int]:
        """The run ids behind :attr:`seen`."""
        return frozenset(run_id for run_id, _attempt in self.seen)


def known_at_reading(slot: Slot) -> frozenset[Observation]:
    """The attempts a dispatch cannot have killed unawares: those the reading saw
    finished, and those it saw executing."""
    live = {(run.run_id, run.attempt) for run in slot.live}
    executing = {(run.run_id, run.attempt) for run in slot.live if run.executing}
    return frozenset((slot.seen - live) | executing)
