"""What the per-rung rates of the ``reviews`` section are made of: own findings, an interval, the calibration epoch.

* **Own findings.** A finding the review tooling puts into a verdict by rule (``reviews_medium_verdict.carried_of``) is
  not the judgement of the rung that answered. The review still counts.
* **An interval.** A rate is outside its target only when its whole interval is (``reviews_interval``), at the
  confidence of ``check_platform.review_rates`` (95 % by default).
* **The epoch.** A change of the review prompt or of the models changes how a rung labels findings, and a window that
  mixes the verdicts before and after it grades a prompt that no longer runs. ``check_platform.review_rates.epochs``
  names each such change. A rung is graded on its verdicts from the latest one that covers it, even one still to come;
  the earlier ones are counted and shown. With no epoch the whole window is graded.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from zoneinfo import ZoneInfo

from check_platform.context import parse_instant
from check_platform.reviews_interval import RateInterval, rate_interval
from check_platform.reviews_read import Review
from check_platform.rows import MeasureError

KNOB = "check_platform.review_rates"
DEFAULT_CONFIDENCE = 0.95
#: An engine as the sync accepts it (``hstack.check_platform_review_rates``).
ENGINE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*")


def engine_of(rung: str) -> str:
    """``claude3:some-model`` is ``claude``: a numbered rung is one more login of its engine, under the same prompt."""
    return re.sub(r"\d+$", "", rung.split(":", 1)[0])


@dataclass(frozen=True)
class Epoch:
    """One change of the review prompt or models: what a rung posted before ``start`` is not graded."""

    start: datetime
    #: The engines it covers; empty: every rung.
    engines: frozenset[str]
    reason: str

    def covers(self, rung: str) -> bool:
        return not self.engines or engine_of(rung) in self.engines


def own_count(review: Review, severity: str) -> int:
    """The findings of ``severity`` that are the rung's own. More findings put in by rule than the verdict counts is a
    changed comment format, never a negative count."""
    found, carried = ((review.high, review.carried_high) if severity == "high"
                      else (review.medium, review.carried_medium))
    if carried > found:
        raise MeasureError("read the findings of a verdict", f"PR #{review.pr} head {review.head[:12]} counts {found} "
                           f"{severity.upper()}(s), {carried} of them put in by rule; the verdict comment's format "
                           "changed")
    return found - carried


def by_rule_note(rows: Sequence[Review], severity: str) -> str:
    """How many findings of ``severity`` the rate leaves out; empty when none."""
    left = sum(r.carried_high if severity == "high" else r.carried_medium for r in rows)
    return f"; {left} {severity.upper()}(s) put in by rule, not counted" if left else ""


@dataclass(frozen=True)
class Policy:
    """The rendered ``review_rates`` block (``hstack.check_platform_review_rates`` validated it at sync)."""

    confidence: float = DEFAULT_CONFIDENCE
    epochs: tuple[Epoch, ...] = ()
    zone: tzinfo = UTC

    def interval(self, counts: Sequence[int]) -> RateInterval:
        """The rate of ``counts``, one number of findings per review."""
        return rate_interval(sum(counts), len(counts), self.confidence)

    def graded(self, rung: str, rows: Sequence[Review]) -> tuple[list[Review], str]:
        """The verdicts of ``rung`` since its epoch, and the words for the earlier ones; all of them without one."""
        covering = [epoch for epoch in self.epochs if epoch.covers(rung)]
        if not covering:
            return list(rows), ""
        epoch = max(covering, key=lambda one: one.start)
        kept = [r for r in rows if parse_instant(r.at) >= epoch.start]
        earlier = [own_count(r, "high") for r in rows if parse_instant(r.at) < epoch.start]
        rate = f" at {sum(earlier) / len(earlier):.2f} HIGH per review" if earlier else ""
        return kept, (f"; graded since {epoch.start.astimezone(self.zone):%Y-%m-%d %H:%M %Z} ({epoch.reason}), "
                      f"{len(earlier)} earlier review(s){rate} left out")


def _epoch(raw: dict[str, object]) -> Epoch:
    engines, reason = raw["engines"], raw["reason"]
    if not isinstance(engines, list) or not isinstance(reason, str):
        raise TypeError("an epoch needs a list of engines and a reason")
    if wrong := [one for one in engines if not (isinstance(one, str) and ENGINE_RE.fullmatch(one))]:
        raise ValueError(f"an epoch names {wrong!r}, which is no reviewer engine such as 'codex'")
    return Epoch(parse_instant(str(raw["start"])), frozenset(engine_of(one) for one in engines), reason)


def policy(raw: object, timezone: str) -> Policy:
    """The block as the rows read it; every default when the project declares none."""
    zone = ZoneInfo(timezone)
    if raw is None:
        return Policy(zone=zone)
    try:
        if not isinstance(raw, dict) or not isinstance(raw["epochs"], list):
            raise TypeError("it must be an object with a list of epochs")
        confidence = raw.get("confidence", DEFAULT_CONFIDENCE)
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 < confidence < 1:
            raise ValueError(f"confidence {confidence!r} is not between 0 and 1")
        return Policy(float(confidence), tuple(_epoch(one) for one in raw["epochs"]), zone)
    except (KeyError, TypeError, ValueError) as exc:
        raise MeasureError("read scripts/check_platform/config.json", f"its review_rates block (`{KNOB}`) is unusable "
                           f"({type(exc).__name__}: {exc}); run `hstack sync`") from exc
