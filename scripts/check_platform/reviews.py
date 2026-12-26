"""``reviews`` section: the operator's review targets, graded daily over the PRs merged in the last 7 days.

OPERATOR goal (2026-11-25, the platform goals of ShapeVibeManager and TravelVibeManager): median rounds to
merge ≤ 2; reviewer wait p90 ≤ 5 min; every reviewer rung at 0.15-0.25 HIGH/review and ≤ 1 MEDIUM/review, measured
daily. Until hstack#4862 every consumer measured them by hand, and #4864 recorded the row design this follows.
The operator raised the MEDIUM target to at most 3 per review on 2026-12-06 (DECIDED on hstack#4862, comment
7455783566); the HIGH band is unchanged.

* ``review_rounds_median``: per merged PR, the distinct heads carrying a verdict (a reused verdict re-affirms its
  head, so it is no extra round). FAIL over :data:`ROUNDS_MAX`.
* ``review_wait_p90``: per FRESH verdict, its time minus its start (:data:`DEFINITION`, since 2026-11-27): a head's
  FIRST verdict from the creation of the head's pull_request-event CI run, the run that dispatches Agent Review; a
  LATER verdict of the same head (a re-review after a FAIL, a body edit or a rerun) from its own Agent Review attempt.
  Until then every verdict counted from the head's earliest check suite of any event, so a re-review carried the
  author's fix time and a push-event suite could start before the PR existed. FAIL over
  :data:`WAIT_P90_MAX_SECONDS`. A start that cannot be read (a head a force-push dropped, no pull_request run, no
  attempt since the previous verdict) measures nothing, and the value counts those by reason.
* ``review_rung_high/<engine:model>`` and ``review_rung_medium/<engine:model>``: HIGH and MEDIUM per FRESH verdict of
  that rung. WARN outside the band. NA under :data:`MIN_REVIEWS`, with n shown: at p = 0.2 the standard error is
  0.18 at n = 5 and still 0.09 at n = 20, against a band half-width of 0.05, so a smaller sample is one review's
  noise. Each value names the PR that contributes most and the rate without it, because one treadmill PR can be a
  whole week's rate (#4864: one PR made 76 of 113 reviews). The grade reads the full rate.
* ``review_healthy_rungs`` (programme loseit-reference-2026-12 row a25): the NAMED rungs that answered a fresh verdict
  in the window; PASS with 2 or more engines (two models of one engine share one login). Built from the verdicts
  already read, and under 2 from what the pool's other boards kept on this host (``reviews_pool``), so it costs no
  call. UNMEASURED when no second engine answered anywhere in the pool: a backup nobody asked proves nothing, and no
  reading says its login works. WARN when the pool could not be read; the dead-login case is ``reviewer_credentials``.
* ``review_rung_agreement``: per pair of rungs, HIGH per review on the PRs BOTH reviewed (each PR weighing the same),
  WARN when a graded pair differs by more than :data:`AGREEMENT_TOLERANCE`; a pair is graded from :data:`MIN_REVIEWS`
  reviews of each rung on those PRs, else NA with the counts shown (never PASS on a thin sample). Both rows read the
  verdict history of ``review_rung_high``/``review_rung_medium``: those two already carry the 0.15-0.25 HIGH band and
  the MEDIUM target, so they are not duplicated.
* ``review_medium_inflow`` and ``review_medium_class_recurrence``: ``reviews_medium.py``.
* The HIGH row's two sides grade different samples (DECIDED on hstack#4783, audit in its comment 7272288203): OVER
  the band reads every fresh verdict; UNDER it WARNs only when BOTH the all-PR rate and the rate on PRs of at least
  ``review_high_under_min_pr_lines`` changed lines (additions plus deletions, from :data:`MIN_REVIEWS` of them) are
  below the band (rule A, DECIDED on hstack#5472), so no rung that passed before turns WARN. The audit measured sol
  at 0.03 HIGH per review under 400 lines and 0.12 over, grok at 0.07-0.10 and 0.22, with 5 true HIGHs missed by
  sol and 6 by grok over 14 days, nearly all caught on the next head: a clean, small diff has few HIGHs to find.
* For that UNDER side only, a PR's size counts the changed lines of the files that the checkout's
  ``.hstack-rendered-hashes.json`` does not name, the manifest itself left out too. The review prompt forbids a
  finding on a synced file, so an hstack sync PR of thousands of lines could hardly give a HIGH and still counted as
  large: a repository that syncs daily and has few large PRs of its own warned by construction. This refines the size
  of #4783 and #5472, not their rule. A PR whose file list GitHub cut (over 100 files) has an unknown size and is not
  large. The value counts both kinds left out. Without a manifest every line counts.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from collections.abc import Sequence
from itertools import combinations
from pathlib import Path

from check_platform import reviews_listing, reviews_medium, reviews_pool, reviews_read
from check_platform.consumer_census import MANIFEST, managed_paths
from check_platform.context import Context
from check_platform.reviews_read import MIN_REVIEWS, UNNAMED, Review
from check_platform.rows import MeasureError, Row, Status, unknown_row

SECTION = "reviews"
ROW_ROUNDS = "review_rounds_median"
ROW_WAIT = "review_wait_p90"
ROW_HIGH = "review_rung_high"
ROW_MEDIUM = "review_rung_medium"
ROW_RUNGS = "review_rungs"
ROW_HEALTHY = "review_healthy_rungs"
ROW_AGREEMENT = "review_rung_agreement"
ROUNDS_MAX = 2
WAIT_P90_MAX_SECONDS = 300
HIGH_BAND = (0.15, 0.25)
#: OPERATOR decision 2026-12-15: at most 1 MEDIUM per review (was 3.0 from 2026-12-06), recorded on
#: hstack#4862, comment 7748667806.
MEDIUM_MAX = 1.0
#: Reviewer engines that answered a review in the window: one is a single point of failure (row a25).
MIN_HEALTHY_RUNGS = 2
#: OPERATOR ruling 2026-11-23: every model gives the same ratios on a similar PR. Two rungs
#: match when their HIGH per review on the PRs BOTH reviewed differs by at most this (the band's own half-width).
AGREEMENT_TOLERANCE = 0.05
WINDOW = f"merged in the last {reviews_listing.WINDOW_DAYS} days"
#: Named in the wait row's value, so a drop after 2026-11-27 reads as a metric change, not a speed gain.
DEFINITION = ("definition of 2026-11-27: a first verdict waits from its head's pull_request CI run, a re-review from "
              "its own Agent Review attempt")
TARGET_ROUNDS = f"median rounds to merge <= {ROUNDS_MAX}"
TARGET_WAIT = f"reviewer wait p90 <= {WAIT_P90_MAX_SECONDS // 60} min"
TARGET_HEALTHY = (f"rungs of at least {MIN_HEALTHY_RUNGS} engines answered a review {WINDOW}, here or in any "
                  "repository of the shared pool (a lone engine is a single point of failure)")
TARGET_AGREEMENT = (f"rungs within {AGREEMENT_TOLERANCE:.2f} HIGH per review of each other on the PRs both reviewed "
                    f"(graded from n >= {MIN_REVIEWS} reviews of each rung on those PRs)")
TARGET_MEDIUM = f"<= {MEDIUM_MAX:g} MEDIUM per review (graded from n >= {MIN_REVIEWS})"
RUBRIC = ("scripts/agent-review-prompt.md's severity rubric (OPERATOR RULINGS 2026-11-23: about 0.2 HIGH per review, "
          "the same for every model)")


def target_high(large_lines: int) -> str:
    """The HIGH row's target, naming the PR size its low side is graded from (hstack#4783)."""
    return (f"{HIGH_BAND[0]:.2f}-{HIGH_BAND[1]:.2f} HIGH per review (graded from n >= {MIN_REVIEWS}; the low side "
            f"on PRs of >= {large_lines} lines, synced files not counted)")


def _rounds_row(reviews: Sequence[Review]) -> Row:
    heads: dict[int, set[str]] = defaultdict(set)
    for review in reviews:
        heads[review.pr].add(review.head)
    if not heads:
        return Row(ROW_ROUNDS, SECTION, Status.NA, f"no PR {WINDOW} carries an Agent Review verdict", TARGET_ROUNDS)
    rounds = {pr: len(shas) for pr, shas in heads.items()}
    median = statistics.median(rounds.values())
    worst = max(rounds, key=lambda pr: (rounds[pr], pr))
    value = f"median {median:g} over {len(rounds)} PRs {WINDOW} (max {rounds[worst]} on #{worst})"
    if median <= ROUNDS_MAX:
        return Row(ROW_ROUNDS, SECTION, Status.PASS, value, TARGET_ROUNDS)
    return Row(ROW_ROUNDS, SECTION, Status.FAIL, value, TARGET_ROUNDS, (f"#{worst}",),
               f"read what each round of #{worst} found: one push per round batching every fix, merge at the first "
               "full green, and a MEDIUM-only round is deferred, not fixed in the parent (own-pr.md)")


def _p90(values: Sequence[float]) -> float:
    """Nearest rank, so the value is one a verdict really waited."""
    ordered = sorted(values)
    return ordered[max(0, -(-len(ordered) * 9 // 10) - 1)]


def _minutes(seconds: float) -> str:
    return f"{seconds / 60:.1f} min"


def _wait_row(reviews: Sequence[Review]) -> Row:
    fresh = [r for r in reviews if r.fresh]
    waits = [r.wait_seconds for r in fresh if r.wait_seconds is not None]
    gaps = Counter(r.unmeasured for r in fresh if r.wait_seconds is None)
    named = ", ".join(f"{gaps[key]} {text}" for key, text in reviews_read.UNMEASURED.items() if gaps[key])
    note = f"; {sum(gaps.values())} not measured: {named}" if gaps else ""
    if not waits:
        return Row(ROW_WAIT, SECTION, Status.NA, f"no fresh verdict {WINDOW} has a measurable wait{note}; {DEFINITION}",
                   TARGET_WAIT)
    p90 = _p90(waits)
    rules = Counter(r.rule for r in fresh if r.wait_seconds is not None)
    value = (f"p90 {_minutes(p90)} (median {_minutes(statistics.median(waits))}, n={len(waits)}: "
             f"{rules['first']} first, {rules['rereview']} re-review){note}; {DEFINITION}")
    if p90 <= WAIT_P90_MAX_SECONDS:
        return Row(ROW_WAIT, SECTION, Status.PASS, value, TARGET_WAIT)
    return Row(ROW_WAIT, SECTION, Status.FAIL, value, TARGET_WAIT, (), "the tail is the head waiting for a review "
               "runner: read `ci_agent_review_latency` and `pool_queue_wait` for where it queued")


def _count(review: Review, severity: str) -> int:
    """A HIGH a later round re-posts is the same finding, so it counts once, in the round that found it."""
    return review.high - review.carried_high if severity == "high" else review.medium


def _rate_value(rows: Sequence[Review], severity: str) -> tuple[float, str]:
    """The rate per review and its value text, naming the PR that contributes most and the rate without it."""
    total, n = sum(_count(r, severity) for r in rows), len(rows)
    by_pr: dict[int, list[int]] = defaultdict(list)
    for review in rows:
        by_pr[review.pr].append(_count(review, severity))
    top = max(by_pr, key=lambda pr: (sum(by_pr[pr]), len(by_pr[pr]), pr))
    top_sum, top_n = sum(by_pr[top]), len(by_pr[top])
    rest = "nothing else" if top_n == n else f"{(total - top_sum) / (n - top_n):.2f} without it"
    value = (f"{total / n:.2f} {severity.upper()} per review (n={n}); most from #{top} "
             f"({top_sum} over {top_n} reviews), {rest}")
    return total / n, value


def synced_paths(repo_root: Path) -> frozenset[str]:
    """The paths whose lines do not count toward a large PR: the checkout's synced files and their manifest; none
    without a manifest. One that is there and cannot be read fails, naming it."""
    manifest = repo_root / MANIFEST
    try:
        return managed_paths(manifest.read_text(encoding="utf-8")) | {MANIFEST}
    except FileNotFoundError:
        return frozenset()
    except (OSError, UnicodeDecodeError, MeasureError) as exc:
        why = exc.detail if isinstance(exc, MeasureError) else str(exc)
        raise MeasureError(f"read {manifest}", f"{manifest} is unreadable: {why}") from exc


def _own_lines(review: Review, synced: frozenset[str]) -> int | None:
    """The PR's changed lines outside ``synced``; None when its file list was cut."""
    if not synced:
        return review.size
    if review.files is None:
        return None
    return sum(lines for path, lines in review.files if path not in synced)


def _large(rows: Sequence[Review], large_lines: int, synced: frozenset[str]) -> tuple[list[int], str]:
    """The HIGH count of each verdict on a PR of at least ``large_lines`` changed lines outside ``synced``, and the
    words for the verdicts on PRs that large in total which are left out."""
    high: list[int] = []
    mostly = cut = 0
    for review in (r for r in rows if r.size >= large_lines):
        own = _own_lines(review, synced)
        if own is None:
            cut += 1
        elif own >= large_lines:
            high.append(_count(review, "high"))
        else:
            mostly += 1
    why = [f"{mostly} on PRs under {large_lines} lines once synced files are left out"] if mostly else []
    why += [f"{cut} on PRs whose file list GitHub cut at 100 files, so their size is unknown"] if cut else []
    return high, f"; {mostly + cut} left out as large: {', '.join(why)}" if why else ""


def _high_row(row_id: str, rows: Sequence[Review], large_lines: int, synced: frozenset[str]) -> Row:
    """WARN over the band on every fresh verdict; under it only when the verdicts of PRs of at least ``large_lines``
    changed lines outside ``synced`` (from :data:`MIN_REVIEWS` of them) AND all verdicts are under it (#4783, rule A
    of #5472)."""
    high, value = _rate_value(rows, "high")
    large, left_out = _large(rows, large_lines, synced)
    target, under = target_high(large_lines), False
    if len(large) >= MIN_REVIEWS:  # rule A (DECIDED on #5472): BOTH rates under the band, so no PASS turns WARN
        under = high < HIGH_BAND[0] and sum(large) / len(large) < HIGH_BAND[0]
        value += f"; {sum(large) / len(large):.2f} on PRs of >= {large_lines} lines (n={len(large)})"
    else:
        value += f"; {len(large)} on PRs of >= {large_lines} lines, under {MIN_REVIEWS}: low side not graded"
    value += left_out
    if high > HIGH_BAND[1]:
        return Row(row_id, SECTION, Status.WARN, value, target, (), f"re-read this rung's HIGHs against {RUBRIC}, "
                   "and record each mislabelled one on hstack#4783 with the PR and the finding")
    if under:
        return Row(row_id, SECTION, Status.WARN, value, target, (), "compare this rung's HIGHs on its large PRs with "
                   f"another rung's on the same PRs against {RUBRIC}, and record each missed HIGH on hstack#4783 "
                   "with the PR and the finding")
    return Row(row_id, SECTION, Status.PASS, value, target)


def _rung_rows(rung: str, rows: Sequence[Review], large_lines: int, synced: frozenset[str]) -> list[Row]:
    medium, medium_value = _rate_value(rows, "medium")
    ids = (f"{ROW_HIGH}/{rung}", f"{ROW_MEDIUM}/{rung}")
    if len(rows) < MIN_REVIEWS:
        small = f"; n under {MIN_REVIEWS}, not graded"
        large, left_out = _large(rows, large_lines, synced)
        count = f"; {len(large)} on PRs of >= {large_lines} lines{left_out}"
        return [Row(ids[0], SECTION, Status.NA, _rate_value(rows, "high")[1] + count + small,
                    target_high(large_lines)),
                Row(ids[1], SECTION, Status.NA, medium_value + small, TARGET_MEDIUM)]
    return [
        _high_row(ids[0], rows, large_lines, synced),
        Row(ids[1], SECTION, Status.PASS if medium <= MEDIUM_MAX else Status.WARN, medium_value, TARGET_MEDIUM, (),
            "" if medium <= MEDIUM_MAX else f"re-read this rung's MEDIUMs against {RUBRIC}, and record each "
            "mislabelled one on hstack#4783 with the PR and the finding"),
    ]


def _fresh_by_rung(reviews: Sequence[Review]) -> dict[str, list[Review]]:
    """Fresh verdicts per NAMED rung: an ``unnamed`` verdict names no reviewer, so it proves and compares nothing."""
    out: dict[str, list[Review]] = defaultdict(list)
    for review in reviews:
        if review.fresh and review.rung != UNNAMED:
            out[review.rung].append(review)
    return dict(out)


def _healthy_row(by_rung: dict[str, list[Review]], pool: reviews_pool.Pool) -> Row:
    """The rungs that answered a review in the window, here or elsewhere in the shared pool (no extra call): a rung
    the cascade never reached is absent from the list, which the WARN names as unproven, not as dead."""
    seen = ", ".join(f"{rung} n={len(items)} last {max(r.at for r in items) or 'at an unknown time'}"
                     for rung, items in sorted(by_rung.items()))
    value = f"{len(by_rung)} rung(s) answered a review {WINDOW}: {seen or 'none'}"
    if pool.answers:
        value += "; in the shared pool: " + ", ".join(f"{a.rung} in {a.repo} at {a.at}" for a in pool.answers)
    if pool.unread:
        value += f"; the rest of the pool was not read: {pool.unread}"
    if reviews_pool.engine_count(by_rung) + len(pool.answers) >= MIN_HEALTHY_RUNGS:
        return Row(ROW_HEALTHY, SECTION, Status.PASS, value, TARGET_HEALTHY)
    if not pool.unread:
        return Row(ROW_HEALTHY, SECTION, Status.UNMEASURED, f"{value}; no second engine answered anywhere in the "
                   "shared pool, so nothing says whether its login works", TARGET_HEALTHY, (), "prove a second engine "
                   "of AGENT_REVIEW_REVIEWERS with one real review on it, in any repository of the pool; "
                   "`reviewer_credentials` names a dead login")
    return Row(ROW_HEALTHY, SECTION, Status.WARN, value, TARGET_HEALTHY, (), "make the pool readable, then read "
               "`reviewer_credentials` for a dead login and the cascade order in AGENT_REVIEW_REVIEWERS; a rung "
               "absent here is unproven, not dead, and the cascade is never narrowed for an exhausted rung")


def _per_pr_mean(items: Sequence[Review], severity: str) -> float:
    """The mean over PRs of each PR's mean per review, so a treadmill PR weighs the same as any other."""
    by_pr: dict[int, list[int]] = defaultdict(list)
    for review in items:
        by_pr[review.pr].append(_count(review, severity))
    return sum(sum(c) / len(c) for c in by_pr.values()) / len(by_pr)


def _pair_row(a: str, b: str, by_rung: dict[str, list[Review]]) -> tuple[str, int, float] | None:
    """``(evidence text, smaller n, |HIGH gap|)`` over the PRs both rungs reviewed; None when they share no PR."""
    shared = {r.pr for r in by_rung[a]} & {r.pr for r in by_rung[b]}
    if not shared:
        return None
    mine = {x: [r for r in by_rung[x] if r.pr in shared] for x in (a, b)}
    high, medium = (_per_pr_mean(mine[a], s) - _per_pr_mean(mine[b], s) for s in ("high", "medium"))
    n_a, n_b = len(mine[a]), len(mine[b])
    high_text = f"{high:+.2f}"
    if round(abs(high), 6) > AGREEMENT_TOLERANCE >= abs(float(high_text)):
        high_text = f"{high:+.6f}"  # a failing pair never reads as the passing boundary
    text = (f"{a} vs {b} on {len(shared)} shared PR(s): {n_a}+{n_b} reviews, HIGH gap {high_text}, "
            f"MEDIUM gap {medium:+.2f}")
    return text, min(n_a, n_b), abs(high)


def _agreement_row(by_rung: dict[str, list[Review]]) -> Row:
    pairs = [p for a, b in combinations(sorted(by_rung), 2) if (p := _pair_row(a, b, by_rung)) is not None]
    graded = [(text, gap) for text, n, gap in pairs if n >= MIN_REVIEWS]
    evidence = tuple(text for text, _, _ in pairs)
    if not graded:
        return Row(ROW_AGREEMENT, SECTION, Status.NA, f"{len(pairs)} rung pair(s) share a PR, none with n >= "
                   f"{MIN_REVIEWS} reviews of each rung on those PRs; not graded", TARGET_AGREEMENT, evidence)
    off = [text for text, gap in graded if round(gap, 6) > AGREEMENT_TOLERANCE]
    value = (f"{len(graded) - len(off)} of {len(graded)} graded pair(s) within {AGREEMENT_TOLERANCE:.2f}: "
             + "; ".join(text for text, _ in graded))
    if not off:
        return Row(ROW_AGREEMENT, SECTION, Status.PASS, value, TARGET_AGREEMENT, evidence)
    return Row(ROW_AGREEMENT, SECTION, Status.WARN, value, TARGET_AGREEMENT, evidence,
               f"read the same PRs for the pair(s) over the gap ({'; '.join(off)}): the harsher rung's HIGH that is "
               "not demonstrated or can be fixed afterwards becomes MEDIUM, and a demonstrated HIGH the other rung "
               f"missed tightens it, against {RUBRIC}; record each on hstack#4783")


def _comparison_rows(reviews: Sequence[Review], pool: reviews_pool.Pool) -> list[Row]:
    by_rung = _fresh_by_rung(reviews)
    return [_healthy_row(by_rung, pool), _agreement_row(by_rung)]


def _pool(ctx: Context, reviews: Sequence[Review]) -> reviews_pool.Pool:
    """The engines this repository's own verdicts leave unproven, looked for in the rest of the pool; not read when
    no verdict is fresh, because the row is then absent."""
    if not any(review.fresh for review in reviews):
        return reviews_pool.Pool()
    known = _fresh_by_rung(reviews)
    return reviews_pool.answered(ctx, known, MIN_HEALTHY_RUNGS - reviews_pool.engine_count(known))


def rows(reviews: Sequence[Review], large_lines: int, pool: reviews_pool.Pool,
         synced: frozenset[str]) -> list[Row]:
    """Every row; ``large_lines`` is ``review_high_under_min_pr_lines``, the PR size the HIGH low side grades, counted
    without the files of ``synced`` (:func:`synced_paths`)."""
    by_rung: dict[str, list[Review]] = defaultdict(list)
    for review in reviews:
        if review.fresh:
            by_rung[review.rung].append(review)
    rung_rows = [row for rung in sorted(by_rung) for row in _rung_rows(rung, by_rung[rung], large_lines, synced)]
    if not rung_rows:
        rung_rows = [Row(ROW_RUNGS, SECTION, Status.NA, f"no fresh verdict on a PR {WINDOW}",
                         target_high(large_lines))]
    compared = [] if not any(r.fresh for r in reviews) else _comparison_rows(reviews, pool)
    return [_rounds_row(reviews), _wait_row(reviews), *rung_rows, *compared]


def collect(ctx: Context) -> list[Row]:
    """One read. A failed read is UNKNOWN, one row per fixed id (exit 2, a stderr line), like ``guarded``."""
    large_lines = ctx.board.review_high_under_min_pr_lines
    try:
        synced = synced_paths(ctx.repo_root)
        reviews = reviews_read.read(ctx)
        pool = _pool(ctx, reviews)
    except Exception as exc:  # noqa: BLE001 - reported loudly as UNKNOWN rows, never swallowed
        targets = ((ROW_ROUNDS, TARGET_ROUNDS), (ROW_WAIT, TARGET_WAIT), (ROW_RUNGS, target_high(large_lines)),
                   (ROW_HEALTHY, TARGET_HEALTHY), (ROW_AGREEMENT, TARGET_AGREEMENT),
                   (reviews_medium.ROW_INFLOW, reviews_medium.TARGET_INFLOW),
                   (reviews_medium.ROW_RECURRENCE, reviews_medium.TARGET_RECURRENCE))
        return [unknown_row(row_id, SECTION, target, exc) for row_id, target in targets]
    return rows(reviews, large_lines, pool, synced) + reviews_medium.rows(ctx, reviews)
