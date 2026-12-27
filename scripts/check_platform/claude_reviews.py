"""Section ``claude_reviews`` (programme claude-review-budget-2026-12, row 7; hstack#6573): what the Claude reviewer
rungs spent, against the founders' approvals.

Founders' decisions, 2026-12-16: a Claude rung runs only with an approval worth 20 reviews, and a rung that gives more
than 20 reviews in a day WARNs. The ledger and its rules are the grant helper's (``claude_reviews_ledger.py`` reads it;
``claude_review_grants_rules.py`` counts). An unreadable ledger makes every row UNKNOWN (exit 2), never green.

* ``claude_reviews_rung_daily/<rung>``: counted claims of that rung in the last 24 h over the whole ledger, with the
  repositories that used most. WARN above :data:`WARN_REVIEWS_PER_DAY`; PASS otherwise; one NA row when none ran.
* ``claude_review_grants``: open grants, slots left, the last approval. FAIL for a slot label or an unreleased claim
  beyond a grant's size, for an approval that fails the approval test, and for an OPEN copy naming an approval a
  lower-numbered grant names (a copy closed as a duplicate is harmless). WARN for a grant unspent after 7 days. NA with
  no grant. A grant older than the read window is graded on its slot labels only (its claims are not read).
* ``claude_review_request``: see ``claude_reviews_request.py``.
* ``claude_review_unclaimed``: a fresh verdict of a Claude rung, newer than the first grant, whose run has no claim:
  a Claude review ran outside the gate. FAIL naming up to :data:`NAMED_PRS` PRs. A verdict older than the review
  window, while a closed grant's claims were not read, proves nothing: UNKNOWN when no other verdict is unclaimed, else
  named as unverified beside the FAIL.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable
from datetime import timedelta

import claude_review_grants_rules as rules

from check_platform import claude_reviews_request, reviews_read
from check_platform.claude_reviews_ledger import GrantReading, Ledger, read
from check_platform.context import Context, guarded, parse_instant
from check_platform.reviews_listing import WINDOW_DAYS
from check_platform.reviews_read import Review
from check_platform.rows import Row, Status, unknown_row

SECTION = "claude_reviews"
PLACE = 10
ROW_DAILY = "claude_reviews_rung_daily"
ROW_GRANTS = "claude_review_grants"
ROW_REQUEST = claude_reviews_request.ROW
ROW_UNCLAIMED = "claude_review_unclaimed"
#: Founders' decision, 2026-12-16 (hstack#6573): more Claude reviews than this from one rung in 24 h WARNs.
WARN_REVIEWS_PER_DAY = 20
UNSPENT_DAYS = 7
NAMED_PRS = 5
TOP_REPOS = 3
TARGET_DAILY = f"at most {WARN_REVIEWS_PER_DAY} Claude reviews per rung per 24 h"
TARGET_GRANTS = "every approval valid, at most 20 reviews spent on it, no grant left unspent for 7 days"
TARGET_UNCLAIMED = "no Claude verdict without a claim in the ledger"
#: A PLAN Claude rung; the claude-api rung is billed to an API key and takes no approval slot (founders' decision
#: 2026-12-18, hstack#6573), so its verdicts are never unclaimed.
_CLAUDE_RUNG = re.compile(r"(?!claude-api(?::|$))claude[\w-]*(:.*)?")


def _daily(ledger: Ledger) -> list[Row]:
    pairs = [(claim.at, claim.fields) for claim in ledger.claims]
    totals = rules.rung_counts(pairs, ledger.now, 24)
    if not totals:
        return [Row(ROW_DAILY, SECTION, Status.NA, "no Claude review in the last 24 h over the ledger", TARGET_DAILY)]
    by_repo: dict[str, list[tuple[str, dict[str, str]]]] = defaultdict(list)
    for at, fields in pairs:
        by_repo[fields["repo"]].append((at, dict(fields)))
    return [_daily_row(rung, n, {repo: rules.rung_counts(items, ledger.now, 24).get(rung, 0)
                                 for repo, items in by_repo.items()}) for rung, n in totals.items()]


def _daily_row(rung: str, total: int, per_repo: dict[str, int]) -> Row:
    top = sorted(((n, repo) for repo, n in per_repo.items() if n), key=lambda item: (-item[0], item[1]))[:TOP_REPOS]
    value = f"{total} Claude reviews in 24 h; most from " + ", ".join(f"{repo} ({n})" for n, repo in top)
    if total <= WARN_REVIEWS_PER_DAY:
        return Row(f"{ROW_DAILY}/{rung}", SECTION, Status.PASS, value, TARGET_DAILY)
    return Row(f"{ROW_DAILY}/{rung}", SECTION, Status.WARN, value, TARGET_DAILY, (),
               f"read why rung {rung} gave {total} reviews in a day in {top[0][1]} (a treadmill of pushes or re-runs "
               "burns the account): fix the cause there; every 20 reviews needs a new founders' approval anyway")


def _grant_faults(reading: GrantReading) -> list[str]:
    grant, summary = reading.grant, reading.summary
    named = f"grant #{grant.issue} (approval {grant.approval})"
    found = []
    if summary["over"]:
        found.append(f"{named} holds {summary['slot_labels']} slot labels and {summary['valid_claims']} unreleased "
                     f"claims for a size of {reading.size}")
    if reading.fault:
        found.append(f"{named}: {reading.fault}")
    found += [f"grant #{copy} names approval {grant.approval}, which grant #{grant.issue} already names"
              for copy in reading.copies]
    return found


def _unspent(reading: GrantReading, ledger: Ledger) -> bool:
    return (reading.grant.state == "open" and reading.summary["slots_left"] == reading.size
            and rules.age_hours(reading.created_at, ledger.now) > UNSPENT_DAYS * 24)


def _last_approval(ledger: Ledger, ctx: Context) -> str:
    valid = [r.approval for r in ledger.grants if r.approval is not None and not r.fault]
    if not valid:
        return "no valid approval read"
    last = max(valid, key=lambda comment: rules.parse_time(comment.created_at))
    url = f"https://github.com/{ledger.repo}/issues/{last.issue}#issuecomment-{last.id}"
    return f"last approval {url} by {last.author} at {ctx.when(rules.parse_time(last.created_at))}"


def grants_row(ledger: Ledger, ctx: Context) -> Row:
    """The grants row; see the module docstring."""
    if not ledger.grants:
        return Row(ROW_GRANTS, SECTION, Status.NA, f"no grant in the ledger {ledger.repo}", TARGET_GRANTS)
    faults = [fault for reading in ledger.grants for fault in _grant_faults(reading)]
    idle = [f"grant #{r.grant.issue} unspent for over {UNSPENT_DAYS} days" for r in ledger.grants
            if _unspent(r, ledger)]
    left = sum(int(str(r.summary["slots_left"])) for r in ledger.grants if not r.fault)
    opened = sum(1 for r in ledger.grants if r.grant.state == "open")
    value = f"{opened} open grants, {left} slots left; {_last_approval(ledger, ctx)}"
    if faults:
        return Row(ROW_GRANTS, SECTION, Status.FAIL, "; ".join([*faults, *idle])[:400], TARGET_GRANTS, (),
                   f"in {ledger.repo}: read the grant issue and its approval comment named above; a review beyond "
                   "an approval, or one on an invalid approval, ran without the founders' consent: find its claim, "
                   "and stop the rung until a valid approval covers it")
    if idle:
        return Row(ROW_GRANTS, SECTION, Status.WARN, "; ".join([value, *idle])[:400], TARGET_GRANTS, (),
                   "an approval nobody used is stale: find why no review reaches the Claude rung. Closing its grant "
                   "issue does not revoke it: its free slots stay spendable")
    return Row(ROW_GRANTS, SECTION, Status.PASS, value, TARGET_GRANTS)


def _uncheckable(stray: list[Review], ledger: Ledger) -> list[Review]:
    """The unclaimed verdicts whose claim may exist unread. A grant is skipped only when it is closed and untouched for
    ``READ_DAYS``, a day more than the review window, so a verdict inside the window always had its claim read."""
    since = ledger.now - timedelta(days=WINDOW_DAYS)
    return [r for r in stray if ledger.skipped_grants and r.run_id and parse_instant(r.at) < since]


def _named(verdicts: list[Review]) -> tuple[str, tuple[str, ...]]:
    """The PRs of ``verdicts`` as text and as evidence, :data:`NAMED_PRS` at most."""
    prs = sorted({r.pr for r in verdicts})
    shown = tuple(f"#{pr}" for pr in prs[:NAMED_PRS])
    return ", ".join(shown) + (f" and {len(prs) - NAMED_PRS} more" if len(prs) > NAMED_PRS else ""), shown


def _unproven_row(old: list[Review], ledger: Ledger) -> Row:
    named, evidence = _named(old)
    return Row(ROW_UNCLAIMED, SECTION, Status.UNKNOWN,
               f"{len(old)} Claude verdicts older than {WINDOW_DAYS} days have no claim among those read, on {named}; "
               f"{ledger.skipped_grants} closed grants were not read", TARGET_UNCLAIMED, evidence,
               f"in {ledger.repo}: look for each verdict's run in the claim comments of the closed grants; a run with "
               "no claim there is a Claude review that ran outside the gate")


def unclaimed_row(ledger: Ledger, ctx: Context) -> Row:
    """A fresh Claude verdict, newer than the first grant, whose run has no claim."""
    if not ledger.first_grant_at:
        return Row(ROW_UNCLAIMED, SECTION, Status.NA, "no grant yet: the gate has not started", TARGET_UNCLAIMED)
    first = parse_instant(ledger.first_grant_at)
    claimed = {(claim.fields["repo"].lower(), claim.fields["run"]) for claim in ledger.claims}
    verdicts = [r for r in reviews_read.read(ctx) if r.fresh and _CLAUDE_RUNG.fullmatch(r.rung)
                and r.at and parse_instant(r.at) > first]
    unmatched = [r for r in verdicts if (ctx.repo.lower(), r.run_id) not in claimed]
    old = _uncheckable(unmatched, ledger)
    stray = [r for r in unmatched if r not in old]
    if old and not stray:
        return _unproven_row(old, ledger)
    if not stray:
        return Row(ROW_UNCLAIMED, SECTION, Status.PASS,
                   f"{len(verdicts)} Claude verdicts since the first grant, each with a claim", TARGET_UNCLAIMED)
    named, evidence = _named(stray)
    unverified = (f"; {len(old)} older ones, on {_named(old)[0]}, unverified: {ledger.skipped_grants} closed grants "
                  "were not read") if old else ""
    return Row(ROW_UNCLAIMED, SECTION, Status.FAIL,
               f"{len(stray)} Claude verdicts with no claim, on {named}: a Claude review ran outside the gate"
               f"{unverified}",
               TARGET_UNCLAIMED, evidence,
               "open each PR's verdict, read its Run line and the runner behind it: that runner's agent-review.sh "
               "predates the Claude gate; update it, and set AGENT_REVIEW_DISABLED_REVIEWERS for the rung until then")


_BUILDERS: tuple[tuple[str, str, Callable[[Ledger, Context], list[Row] | Row]], ...] = (
    (ROW_DAILY, TARGET_DAILY, lambda ledger, _ctx: _daily(ledger)),
    (ROW_GRANTS, TARGET_GRANTS, grants_row),
    (ROW_REQUEST, claude_reviews_request.TARGET, lambda ledger, ctx: claude_reviews_request.request_row(ledger, ctx)),
    (ROW_UNCLAIMED, TARGET_UNCLAIMED, unclaimed_row),
)


def _guard(row_id: str, target: str, build: Callable[[Ledger, Context], list[Row] | Row], ledger: Ledger,
           ctx: Context) -> list[Row]:
    return guarded(row_id, SECTION, target, lambda: build(ledger, ctx))


def collect(ctx: Context) -> list[Row]:
    """One ledger read; a failed one is UNKNOWN on every row, a failed row builder only its own."""
    try:
        ledger = read(ctx)
    except Exception as exc:  # noqa: BLE001 - reported loudly as UNKNOWN rows, never swallowed
        return [unknown_row(row_id, SECTION, target, exc) for row_id, target, _ in _BUILDERS]
    return [row for row_id, target, build in _BUILDERS for row in _guard(row_id, target, build, ledger, ctx)]

