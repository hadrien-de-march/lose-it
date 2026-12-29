"""Which audit of a session review counts, and what the three results are called (docs/session-review.md).

A pure reading of the records on GitHub, so the review job and the audit give the same answer. Python 3.8 and the
standard library only: the review job loads it.
"""

from __future__ import annotations

from collections.abc import Iterable

from session_review_records import Audit

DAY = 24 * 3600.0
CLEAN, MISSING, TAMPERED = "clean", "missing", "tampered"


def results(audits: Iterable[Audit]) -> dict[str, Audit]:
    """The audit that counts for each run: the first ``tampered`` for good, else the newest."""
    held: dict[str, Audit] = {}
    for one in audits:
        if one.run_id not in held or held[one.run_id].result != TAMPERED:
            held[one.run_id] = one
    return held
