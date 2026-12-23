"""Rows, statuses and exit codes shared by every ``check-platform`` section.

Exit codes: 0 nonempty without DANGER, FAIL or UNKNOWN; 1 any DANGER or FAIL; 2 otherwise (UNKNOWN, or no row).
DANGER (money at risk now, emitted only by a consumer's own measurers) outranks FAIL in every ordering, count and
worst-of, never counts as passing, and shares FAIL's exit code 1 so no caller meets a new code. WARN, UNMEASURED and
NA never change the exit code; they are counted on the totals line. Every row that is not PASS or NA names an
``action`` to take now: the row type refuses to be built without one.

This module is part of the board's SHARED CONTRACT (row shape, the six base grades plus DANGER,
the exit codes): a section added later reads it and never changes it.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final, NoReturn

EXIT_PASS: Final[int] = 0
EXIT_FAIL: Final[int] = 1
EXIT_UNKNOWN: Final[int] = 2
BOARD_COMMAND: Final[str] = "scripts/check-platform"
VALUE_CHARS: Final[int] = 400


class Status(enum.Enum):
    """The grades, worst first, in the order the totals line prints them. DANGER is printed only when present."""

    DANGER = "DANGER"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"
    WARN = "WARN"
    UNMEASURED = "UNMEASURED"
    PASS = "PASS"
    NA = "NA"


#: Grades every board prints, in order: DANGER joins the front only when a row carries it, so a consumer that never
#: emits it sees the totals it always saw.
BASE_GRADES: Final[tuple[str, ...]] = tuple(s.value for s in Status if s is not Status.DANGER)
#: Grades that hold a row open as an alarm: FAIL, and DANGER above it.
ALARM_GRADES: Final[frozenset[Status]] = frozenset({Status.DANGER, Status.FAIL})
#: Grades that need no action: PASS, and NA (no target applies right now).
NO_ACTION_NEEDED: Final[frozenset[Status]] = frozenset({Status.PASS, Status.NA})


class MeasureError(RuntimeError):
    """A reused measurer could not answer. Carries the command and its stderr tail."""

    def __init__(self, command: str, detail: str) -> None:
        super().__init__(f"`{command}` failed: {detail}")
        self.command = command
        self.detail = detail


class GitHubNotFound(MeasureError):
    """``gh api`` answered an explicit HTTP 404: the object (a run deleted since it was listed) is gone. The one read
    failure a sampled read may skip; a malformed answer, an authorization or a network error is never one."""


class OfflineMiss(MeasureError):
    """An offline run asked for an answer the cache does not hold: not read, which is no failure of GitHub's."""


def raise_for_gh_failure(command: str, detail: str) -> NoReturn:
    """Raise the failure of a ``gh`` call that exited non-zero: :class:`GitHubNotFound` for an HTTP 404."""
    error = GitHubNotFound if "HTTP 404" in detail else MeasureError
    raise error(command, detail)


@dataclass(frozen=True)
class Row:
    """One graded measurement: what was measured, against what, proven by what."""

    id: str
    section: str
    status: Status
    value: str
    target: str
    evidence: tuple[str, ...] = ()
    action: str = ""

    def __post_init__(self) -> None:
        if self.status not in NO_ACTION_NEEDED and not self.action.strip():
            raise ValueError(f"row {self.id!r} is {self.status.value} and names no action to take now")

    def to_json(self) -> dict[str, object]:
        return {
            "id": self.id,
            "section": self.section,
            "status": self.status.value,
            "value": self.value,
            "target": self.target,
            "evidence": list(self.evidence),
            "action": self.action,
        }


def unknown_row(row_id: str, section: str, target: str, exc: BaseException) -> Row:
    """The row a measurer's failure becomes: UNKNOWN, naming the command and the cause."""
    if isinstance(exc, MeasureError):
        value = f"measurer failed: {exc.detail}"
        action = f"rerun `{exc.command}` and fix what it reports, then rerun {BOARD_COMMAND}"
    else:
        value = f"{type(exc).__name__}: {exc}"
        action = f"fix the reader of row {row_id} (scripts/check_platform/): it raised {type(exc).__name__}"
    return Row(row_id, section, Status.UNKNOWN, value[:VALUE_CHARS], target, (), action)


def displayed_grades(present: Iterable[str]) -> tuple[str, ...]:
    """The grades a table prints: DANGER first when any of ``present`` is DANGER, then the six base grades."""
    return (Status.DANGER.value, *BASE_GRADES) if Status.DANGER.value in set(present) else BASE_GRADES


def worst(rows: Sequence[Row]) -> Status | None:
    """The worst grade among ``rows`` (DANGER, FAIL, UNKNOWN, WARN, UNMEASURED, PASS, NA), ``None`` when empty."""
    order = list(Status)
    return min((row.status for row in rows), key=order.index, default=None)


def counts(rows: Sequence[Row]) -> dict[str, int]:
    """``{status: n}`` with every base status present (zero included), in display order; DANGER leads when present."""
    out = {grade: 0 for grade in displayed_grades(row.status.value for row in rows)}
    for row in rows:
        out[row.status.value] += 1
    return out


def exit_code(rows: Sequence[Row]) -> int:
    """DANGER and FAIL outrank UNKNOWN; a board with no row proved nothing, so it is UNKNOWN."""
    if any(row.status in ALARM_GRADES for row in rows):
        return EXIT_FAIL
    if not rows or any(row.status is Status.UNKNOWN for row in rows):
        return EXIT_UNKNOWN
    return EXIT_PASS
