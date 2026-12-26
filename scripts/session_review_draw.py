"""Which session reviews a server reviewer repeats (docs/session-review.md, "The random sample").

The job draws once per pull request and stores the draw before any reviewer starts. A draw is never repeated for the
same pull request or the same patch, so a re-run, a new head or a second pull request cannot roll it again. Where two
stored draws disagree (a patch moved between pull requests), the sampled one holds.
"""

from __future__ import annotations

import secrets
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from session_review_records import Draw, Records


def stored_draw(draws: Iterable[Draw], pr: int, patch12: str) -> bool | None:
    """The draw that already holds for this pull request or this patch, or None."""
    mine = [draw.sampled for draw in draws if draw.pr == pr or draw.patch12 == patch12]
    return any(mine) if mine else None


def draw(percent: int, roll: Callable[[int], int] = secrets.randbelow) -> bool:
    """A new draw: True with ``percent`` chances out of 100."""
    return roll(100) < percent


def decide(draws: Iterable[Draw], pr: int, patch12: str, percent: int, store: Callable[[bool], None],
           roll: Callable[[int], int] = secrets.randbelow) -> bool:
    """The stored draw, or a new one stored through ``store(sampled)`` before it is returned.

    A draw that held for the patch only is stored for this pull request too, so its later patches keep it. A failing
    ``store`` propagates: a draw nobody can read again is no draw.
    """
    known = list(draws)
    held = stored_draw(known, pr, patch12)
    sampled = draw(percent, roll) if held is None else held
    if not any(item.pr == pr and item.sampled == sampled for item in known):
        store(sampled)
    return sampled


def known_texts(known: Records, now_seen: Iterable[tuple[str, str]] = ()) -> frozenset[str]:
    """The harness texts that count, as 8 hex: what the harness tells the reviewer around its pinned instructions.

    A session could start its reviewer with a text of its own there. So a text counts once a server reviewer agreed
    with a run that had it, or once runs of two different sessions showed the same one; a text that one session alone
    shows never does, however often. *now_seen* are the (session, text) pairs of the runs under review.
    """
    bad = {item.run_id for item in known.audits if item.result == "tampered"}
    agreed = {item.harness8 for item in known.verdicts if item.agree in ("1", "extra") and item.run_id not in bad}
    seen = {(item.session8, item.harness8) for item in known.texts if item.run_id not in bad}
    seen |= {(item.session8, item.harness8) for item in known.verdicts if item.run_id not in bad}
    sessions = Counter(text for _session, text in seen | set(now_seen))
    return frozenset(agreed | {text for text, count in sessions.items() if count > 1})


@dataclass(frozen=True)
class History:
    """What the records say about the session and this review, as the checker read them."""

    session_reviews: int
    recent_miss: bool
    known_harness_text: bool
    unknown_attachment_kinds: tuple[str, ...]
    undelivered: int
    resolved_high: bool
    #: Earlier MEDIUM findings called repaired whose line the change still adds.
    same_line: int = 0


def forced_reasons(history: History, new_session_samples: int) -> list[str]:
    """Why this review is sampled whatever the draw says; empty when only the draw decides."""
    kinds = ", ".join(history.unknown_attachment_kinds)
    reasons = {
        f"review {history.session_reviews + 1} of the first {new_session_samples} of its session":
            history.session_reviews < new_session_samples,
        "the session missed a HIGH in the last 7 days": history.recent_miss,
        "the reviewer's harness text is new": not history.known_harness_text,
        f"the log holds attachment kinds never seen before ({kinds})": bool(kinds),
        f"{history.undelivered} review run(s) left no answer that can be read": history.undelivered > 0,
        "it declares an earlier HIGH resolved": history.resolved_high,
        f"it declares {history.same_line} earlier MEDIUM resolved on a line that did not change": history.same_line > 0,
    }
    return [reason for reason, holds in reasons.items() if holds]
