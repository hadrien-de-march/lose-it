"""Rows ``review_medium_inflow`` and ``review_medium_class_recurrence`` of the ``reviews`` section: do reviews find
fewer MEDIUMs, and does a class that got a structural fix stay down?

They read the verdicts the section already read, one per head, so they cost no call. Targets, fixes
and checks are ``check_platform.medium_inflow`` of ``.hstack.yaml``; ``docs/check_platform.md`` gives the grading.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction
from zoneinfo import ZoneInfo

from check_platform import reviews_medium_history as history
from check_platform.context import Context, guarded
from check_platform.reviews_medium_verdict import NOT_ASKED, UNLABELLED
from check_platform.reviews_read import MIN_REVIEWS, UNNAMED, Review
from check_platform.rows import MeasureError, Row, Status

SECTION = "reviews"
ROW_INFLOW = "review_medium_inflow"
ROW_RECURRENCE = "review_medium_class_recurrence"
KNOB = "check_platform.medium_inflow"
TARGET_INFLOW = (f"own MEDIUMs per review at or under the bar of `{KNOB}`, and not rising two weeks running "
                 f"(graded from n >= {MIN_REVIEWS})")
TARGET_RECURRENCE = (f"a class with a fix in `{KNOB}.fixes` stays, per merged change, well under its rate of the week "
                     "before the fix")


@dataclass(frozen=True)
class Fix:
    """A class's structural fix: its PR, its merge day, and its MEDIUMs per merged change in the 7 days before."""

    pr: int
    merged: date
    baseline: Fraction


@dataclass(frozen=True)
class Policy:
    """The rendered ``medium_inflow`` block (``hstack.check_platform_medium_inflow`` validated it at sync)."""

    target_from: date | None
    #: ``(days after target_from, MEDIUMs per review)``, the later bar last.
    bars: tuple[tuple[int, Fraction], ...]
    graded_after: timedelta
    pass_at_most: Fraction
    fail_at_least: Fraction
    share_at_most: Fraction
    fixes: dict[str, Fix]
    #: The question a builder answers on its own diff, per class (``scripts/medium_classes.py``).
    checks: dict[str, str]


Build = Callable[[Context, Sequence[Review], Policy], Row]


def _policy(raw: dict[str, object]) -> Policy:
    """The parsed block; any missing or malformed key raises a plain error, which :func:`policy` names."""
    def number(key: str) -> Fraction:
        return Fraction(str(raw[key]))

    start, fixes, checks = raw["target_from"], raw["fixes"], raw["checks"]
    if not isinstance(fixes, dict) or not isinstance(checks, list):
        raise TypeError("fixes must be an object and checks a list of pairs")
    return Policy(
        None if start is None else date.fromisoformat(str(start)),
        tuple((int(number(f"{name}_after_days")), number(f"{name}_per_review")) for name in ("first", "second")),
        timedelta(days=int(number("graded_after_days"))), number("recurrence_pass_at_most"),
        number("recurrence_fail_at_least"), number("fixed_share_at_most"),
        {cid: Fix(int(fix["pr"]), date.fromisoformat(fix["merged"]),
                  Fraction(int(fix["baseline_week_count"]), int(fix["baseline_week_merges"])))
         for cid, fix in fixes.items()},
        {str(cid): str(check) for cid, check in checks})


def policy(raw: object) -> Policy | None:
    """The block as the rows read it; ``None`` for a config rendered before it existed."""
    if raw is None:
        return None
    try:
        if not isinstance(raw, dict):
            raise TypeError(f"it is {type(raw).__name__}, not an object")
        return _policy(raw)
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise MeasureError("read scripts/check_platform/config.json", "its medium_inflow block is unusable "
                           f"({type(exc).__name__}: {exc}); run `hstack sync`") from exc


def _own(review: Review) -> int:
    return review.medium - review.carried_medium


def one_per_head(reviews: Sequence[Review]) -> list[Review]:
    """One verdict per head: the one with the most MEDIUMs of its own, the newest on a tie (they come oldest first).

    A second review of an unchanged head finds the same MEDIUMs again, or re-posts them as a previous round's: adding
    it would count them twice, and keeping it alone would lose them. A reused verdict, and a runner gate's, which
    names no reviewer, are no review."""
    kept: dict[tuple[int, str], Review] = {}
    for review in reviews:
        held = kept.get((review.pr, review.head))
        if review.fresh and review.rung != UNNAMED and (held is None or _own(review) >= _own(held)):
            kept[(review.pr, review.head)] = review
    return list(kept.values())


def class_counts(reviews: Sequence[Review]) -> Counter[str]:
    """MEDIUMs per class, re-posts included. A verdict without the class line counts :data:`NOT_ASKED`: its reviewer
    never got the question, which is no :data:`UNLABELLED` answer."""
    counts: Counter[str] = Counter()
    for review in reviews:
        classes = (NOT_ASKED,) * review.medium if review.medium_classes is None else review.medium_classes
        if len(classes) != review.medium or review.carried_medium > review.medium:
            raise MeasureError("read the MEDIUM classes of a verdict", f"PR #{review.pr} head {review.head[:12]} has "
                               f"{review.medium} MEDIUM(s), {len(classes)} class(es) and {review.carried_medium} "
                               "re-posted; the verdict comment's format changed")
        counts.update(classes)
    return counts


def without_class(counts: Counter[str]) -> list[str]:
    """One sentence per reason why MEDIUMs have no class, with their number; empty when every MEDIUM has one."""
    unasked, unnamed = counts[NOT_ASKED], counts[UNLABELLED]
    said = []
    if unasked:
        said.append(f"{unasked:,} of {sum(counts.values()):,} MEDIUMs come from reviews that were not asked for a "
                    "class: their verdicts have no class line")
    if unnamed:
        said.append(f"{unnamed:,} MEDIUMs were asked for a class and carry none")
    return said


def _counts_text(counts: Counter[str]) -> str:
    ranked = sorted(counts.keys() - {NOT_ASKED, UNLABELLED}, key=lambda cid: (0 - counts[cid], cid))
    named = ", ".join(f"{cid} {counts[cid]}" for cid in ranked) or "none"
    return "; ".join([f"by class: {named}", *without_class(counts)])


def _today(ctx: Context) -> date:
    return ctx.now.astimezone(ZoneInfo(ctx.board.timezone)).date()


def _bar(rules: Policy, today: date) -> tuple[Fraction, Status, str]:
    """The bar to read against today, the status of a reading that misses it, and the sentence that says since or
    from when it applies. Before the first bar applies, a reading is held to it already, and a miss only warns."""
    first = rules.bars[0][1]
    if rules.target_from is None:
        return first, Status.WARN, (f"the bar of {float(first):.2f} has no start date: set `{KNOB}.target_from` to the "
                                    "day the class fixes and checks were in place")
    starts = [(rules.target_from + timedelta(days=days), bar) for days, bar in rules.bars]
    live = [(start, bar) for start, bar in starts if start <= today]
    if not live:
        return first, Status.WARN, f"the bar of {float(first):.2f} applies from {starts[0][0]}"
    return live[-1][1], Status.FAIL, f"the bar of {float(live[-1][1]):.2f} applies since {live[-1][0]}"


def _reading(ctx: Context, reviews: Sequence[Review]) -> history.Week:
    return history.Week(history.week_of(ctx), sum(map(_own, reviews)), len(reviews))


def inflow_row(ctx: Context, reviews: Sequence[Review], rules: Policy) -> Row:
    counts, current = class_counts(reviews), _reading(ctx, reviews)
    shown = history.trend(history.load(ctx), current)
    if not ctx.offline:
        history.record(ctx, current)
    value = (f"{current.mediums} own MEDIUMs over {current.reviews} reviews = {float(current.per_review):.2f} per "
             "review; trend " + ", ".join(f"{week.week} {float(week.per_review):.2f}" for week in shown)
             + f"; {_counts_text(counts)}")
    bar, missed, when = _bar(rules, _today(ctx))
    if current.reviews < MIN_REVIEWS:
        value += f"; n under {MIN_REVIEWS}, not graded"
        return Row(ROW_INFLOW, SECTION, Status.NA, value, TARGET_INFLOW, (when,))
    # A week under MIN_REVIEWS is shown, never graded: without it the run of consecutive weeks is broken.
    rising = history.rising_two_weeks([week for week in shown if week.reviews >= MIN_REVIEWS])
    if current.per_review <= bar and not rising:
        return Row(ROW_INFLOW, SECTION, Status.PASS, value, TARGET_INFLOW, (when,))
    why = "rose two weeks running" if rising else f"is above {float(bar):.2f}"
    return Row(ROW_INFLOW, SECTION, missed, value, TARGET_INFLOW, (when,), f"the inflow {why}: give the largest "
               f"class a structural fix (a guard or a shared helper) and record it in `{KNOB}.fixes`")


def _missing_classes_decide(counts: Counter[str], graded: Sequence[str], rules: Policy, changes: int) -> bool:
    """Whether a PASS would end if the MEDIUMs without a class all belonged to one fixed class."""
    missing = counts[UNLABELLED] + counts[NOT_ASKED]
    share = Fraction(sum(counts[cid] for cid in graded) + missing, sum(counts.values()) or 1)
    return share > rules.share_at_most or any(
        Fraction(counts[cid] + missing, changes) / rules.fixes[cid].baseline > rules.pass_at_most for cid in graded)


def _recurrence_text(fix: Fix, rate: Fraction, graded: bool) -> str:
    return (f"{float(rate / fix.baseline):.2f} (fix #{fix.pr}, {float(rate) * 100:.1f} per 100 merged changes, "
            f"{float(fix.baseline) * 100:.1f} before it{'' if graded else ', not graded yet'})")


def recurrence_row(ctx: Context, reviews: Sequence[Review], rules: Policy) -> Row:
    """Per merged change, because more changes a week give more MEDIUMs of a class whose fix holds. A change counts
    when a reviewer answered on it; the row names their number, which is the next fix's ``baseline_week_merges``."""
    counts, fixes, changes = class_counts(reviews), rules.fixes, len({review.pr for review in reviews})
    found = f"{changes} merged changes reviewed; {_counts_text(counts)}"
    if not fixes:
        return Row(ROW_RECURRENCE, SECTION, Status.NA, f"no class has a recorded fix; {found}", TARGET_RECURRENCE)
    graded = [cid for cid, fix in fixes.items() if _today(ctx) >= fix.merged + rules.graded_after]
    rates = {cid: Fraction(counts[cid], changes) for cid in fixes}
    ratios = {cid: rates[cid] / fix.baseline for cid, fix in fixes.items()}
    share = Fraction(sum(counts[cid] for cid in graded), sum(counts.values()) or 1)
    shown = ", ".join(f"{cid} {_recurrence_text(fix, rates[cid], cid in graded)}" for cid, fix in fixes.items())
    value = f"recurrence {shown}; {float(share):.0%} of the MEDIUMs in fixed classes; {found}"
    if not graded:
        return Row(ROW_RECURRENCE, SECTION, Status.NA, value, TARGET_RECURRENCE)
    failed = ", ".join(cid for cid in graded if ratios[cid] >= rules.fail_at_least)
    over = ", ".join(cid for cid in graded if ratios[cid] > rules.pass_at_most)
    if failed:
        return Row(ROW_RECURRENCE, SECTION, Status.FAIL, value, TARGET_RECURRENCE, (),
                   f"the fix of {failed} did not hold: read the class's new MEDIUMs and extend the fix")
    if over or share > rules.share_at_most:
        return Row(ROW_RECURRENCE, SECTION, Status.WARN, value, TARGET_RECURRENCE, (),
                   f"over the bar ({over or 'the share in fixed classes'}): read those MEDIUMs and extend the fix")
    if _missing_classes_decide(counts, graded, rules, changes):
        return Row(ROW_RECURRENCE, SECTION, Status.UNKNOWN, value, TARGET_RECURRENCE, (),
                   f"{counts[UNLABELLED] + counts[NOT_ASKED]} MEDIUMs have no class and could hide a class that came "
                   "back: find why their verdicts name none (`review.medium_classes`)")
    return Row(ROW_RECURRENCE, SECTION, Status.PASS, value, TARGET_RECURRENCE)


def rows(ctx: Context, reviews: Sequence[Review]) -> list[Row]:
    """Both rows; none when no named reviewer answered in the window."""
    kept = one_per_head(reviews)

    def graded(row_id: str, target: str, build: Build) -> list[Row]:
        def one() -> Row:
            rules = policy(ctx.board.medium_inflow)
            if rules is None:
                return Row(row_id, SECTION, Status.NA, "the rendered board config predates this row: it has no "
                           "medium_inflow block until the next `hstack sync`", target)
            return build(ctx, kept, rules)
        return guarded(row_id, SECTION, target, one)

    if not kept:
        return []
    return (graded(ROW_INFLOW, TARGET_INFLOW, inflow_row)
            + graded(ROW_RECURRENCE, TARGET_RECURRENCE, recurrence_row))
