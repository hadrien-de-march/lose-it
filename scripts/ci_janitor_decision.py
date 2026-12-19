"""The janitor's verdict vocabulary, shared by every arm.

Its own module purely so the WEDGE arm and the run oracle can both use it
without importing each other.
"""

from __future__ import annotations

from dataclasses import dataclass

REAP = "reap"
ALIVE = "alive"
INDETERMINATE = "indeterminate"
#: The RERUN arm's two verdicts (issue #7201). Deliberately NOT spelled as
#: REAP/ALIVE: that pair answers "may this run be cancelled?", while these
#: answer "may this run's CURRENT ATTEMPT be replaced?" — a different question
#: about a different unit of work, and collapsing the two vocabularies is how
#: the janitor came to reason about a run as if it were one piece of work.
READY = "ready"
HOLD = "hold"


@dataclass(frozen=True)
class Decision:
    """One verdict plus the reason that goes verbatim into the janitor log."""

    verdict: str
    why: str

    def token(self) -> str:
        return f"{self.verdict}|{self.why}"
