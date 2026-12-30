"""The ``reviews`` section's reader (hstack#4862): the window's merged PRs, each reduced to its Agent Review verdicts.

One listing of the window's merged PRs (``reviews_listing.merged_since``, hstack#5237: no search cap, cached an
hour), then one reduced record per merged PR, read in batches (``reviews_batch``, hstack#6447). The record keeps what
the rows grade and nothing else, because verdict bodies run to tens of KB each. Inside it, a head's first verdict
waits from the head's first pull_request run on THIS PR's head branch (hstack#5069), so a head two PRs share never
lends one PR's run to the other.

Where a record is kept (hstack#6447): the host's shared immutable cache (``gh_immutable_cache``), in its own
:data:`FAMILY` folder, under everything it depends on (:func:`_key`): the definition, the repository, the review check
and the PR's ``updatedAt`` as the listing gave it. A merged PR nobody touched is therefore read once, whatever happens
to the board's config or state directory; one updated since (an edited comment) has another key and is read again.
Until then a record lived in the board's ``cache.json`` under the fingerprint of the whole config, so any config
change re-read the window. Each batch is stored as soon as it is read, so a run its deadline cuts loses at most one
batch and the next run continues from there. An entry that cannot be read is named on stderr and read again.

A verdict is a TRUSTED Agent Review publication (``trusted_publications``, the classifier's own reader: comments and
submitted reviews by the Actions bot), so a lookalike comment never counts. Its severities come from the canonical
``_review_counts``, the parser ``own_pr_review_state.py`` routes on.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from _own_pr_review_state_locate import trusted_publications
from _own_pr_review_state_parse import _review_counts

from check_platform.context import Context, parse_instant
from check_platform.gh_immutable_cache import ImmutableCache, shared
from check_platform.reviews_batch import PRS_PER_CALL, HeadOf, attempts, first_run, read_heads, read_prs, side_by_side
from check_platform.reviews_listing import as_object as _dict
from check_platform.reviews_listing import fail as _fail
from check_platform.reviews_listing import merged_since, page_info
from check_platform.reviews_listing import objects as _objects
from check_platform.reviews_listing import whole as _whole
from check_platform.reviews_medium_verdict import carried_of, classes_of, from_record
from check_platform.rows import MeasureError

#: Which start a verdict's wait counts from (definition of 2026-11-27): the head's first verdict from its
#: pull_request CI run's creation, a later verdict of the same head from its own Agent Review attempt.
RULES = ("first", "rereview")
#: Fewer reviews than this give a rate no grade: one review would decide it (``reviews.py`` has the arithmetic).
MIN_REVIEWS = 20
_INFRASTRUCTURE = re.compile(r"^## Agent Review . INFRASTRUCTURE")
_VERDICT = re.compile(r"^## Agent Review\b")
_SHA = re.compile(r"^\*\*SHA:\*\*\s*`([0-9a-f]{40})`", re.MULTILINE)
#: A reused verdict re-affirms an earlier one on an unchanged head: no reviewer ran, so it is no review of a rung.
_REUSED = re.compile(r"^\*\*Reused verdict:\*\*", re.MULTILINE)
#: ``**Used reviewer:** `codex` (`gpt-6.2-sol, effort medium, …`)``: the rung is engine AND model, because the model
#: behind one engine changes with its weekly headroom (#4864: astra, then sol).
_RUN = re.compile(r"^\*\*Run:\*\*\s*\S*/actions/runs/(\d+)", re.MULTILINE)
_USED = re.compile(r"^\*\*(?:Used reviewer|Reviewed by):\*\*\s*`(?P<engine>[\w.-]+)`(?:\s*\(`(?P<model>[^,`]+))?",
                   re.MULTILINE)


@dataclass(frozen=True)
class Review:
    """One trusted, non-INFRASTRUCTURE Agent Review verdict on a merged PR, reduced to what the rows grade."""

    pr: int
    head: str
    rung: str
    high: int
    medium: int
    #: False for a reused verdict, which counts as a round of its head but as no review of a rung.
    fresh: bool
    #: The verdict's time minus its start (:data:`RULES`); None when it cannot be measured.
    wait_seconds: float | None
    #: Why ``wait_seconds`` is None: a key of :data:`UNMEASURED`; None when the wait was measured.
    unmeasured: str | None = None
    #: The rule that chose the start: ``first`` (the head's pull_request CI run) or ``rereview`` (its own attempt).
    rule: str = "first"
    #: The PR's changed lines (additions plus deletions, from the PR object): the HIGH row grades its low side only
    #: on PRs this large or larger (hstack#4783), without the synced files of ``files``.
    size: int = 0
    #: The Actions run id of the verdict's ``**Run:**`` line, ``""`` when it has none; the claude_review_unclaimed
    #: row matches it to the ledger's claims. ``at`` is the verdict's publication time (ISO 8601).
    run_id: str = ""
    at: str = ""
    #: The class of each MEDIUM, None for a verdict without the line; how many MEDIUMs, then HIGHs, the review
    #: tooling put in by rule (``reviews_medium_verdict.carried_of``).
    medium_classes: tuple[str, ...] | None = None
    carried_medium: int = 0
    carried_high: int = 0
    #: ``(path, changed lines)`` per changed file; None when GitHub cut the list (over 100 files), so the PR's lines
    #: outside the synced files are unknown and never guessed from the first 100.
    files: tuple[tuple[str, int], ...] | None = None


#: The rung of a verdict that names no reviewer.
UNNAMED = "unnamed"
#: The immutable cache's folder of these records: its own bound, so job pages and records never evict each other.
FAMILY = "reviews"
#: The definition a PR's reduced record was made under, the head of its cache key. Versioned (DECIDED on
#: hstack#5014): #4999's records carry no reason, v2's waits count from the head's first check suite (before
#: 2026-11-27), v3's can count from a pull_request run created after the verdict (hstack#5292), v4's from another PR's
#: run on a head two PRs share (hstack#5069), v5's carry no PR size (hstack#4783), v6's carry no run id (programme
#: claude-review-budget-2026-12 row 7), v7's no MEDIUM class, v8's no file list, which the HIGH row's low side reads
#: to leave synced files out (hstack#4783), v9's no count of re-posted HIGHs, v10's count leaves out the HIGHs the
#: runner adds to a follow-up's verdict, so none is read and every PR in the window is read again once.
CACHE_KEY = "reviews-pr:v11"

#: Why a fresh verdict's wait was not measured, as the wait row words it (hstack#5008: the two are different facts).
#: A start that cannot be read is never guessed: the verdict is counted here instead.
UNMEASURED = {
    "unlisted": "on a head no longer in its PR's last 100 commits",
    "no_pr_run": "first verdicts on a head with no pull_request-event CI run from its PR's own branch",
    "pr_run_after_verdict": "first verdicts published before their head's first pull_request-event CI run",
    "no_trigger": "re-reviews with no Agent Review attempt started since the head's previous verdict",
    "attempts_partial": "re-reviews on a head with more Agent Review attempts than one page lists",
}


def _listed_heads(pr: dict[str, object], number: int) -> set[str]:
    """The PR's last 100 commits, listed with no page info: an older head is absent, the same answer as a head a
    force-push dropped."""
    heads: set[str] = set()
    for node in _objects(pr.get("commits"), f"PR #{number} commits"):
        oid = _dict(node.get("commit"), f"PR #{number} commit").get("oid")
        if not isinstance(oid, str) or not oid:
            raise _fail(f"a listed commit of PR #{number} carries no oid; whether a head is absent cannot be told")
        heads.add(oid)
    return heads


def _rung(body: str) -> str:
    used = _USED.search(body)
    if used is None:
        return UNNAMED
    model = (used.group("model") or "").strip()
    return f"{used.group('engine')}:{model}" if model else used.group("engine")


def _run_id(body: str) -> str:
    """The Actions run id of the verdict's ``**Run:**`` link; ``""`` for a verdict that names none."""
    named = _RUN.search(body)
    return named.group(1) if named else ""


def _is_verdict(publication: dict[str, object]) -> bool:
    """An Agent Review verdict that decides something: an INFRASTRUCTURE one decides nothing."""
    body = str(publication.get("body") or "")
    return bool(_VERDICT.match(body)) and not _INFRASTRUCTURE.match(body)


def _published_at(publication: dict[str, object]) -> datetime:
    return parse_instant(str(publication.get("createdAt") or publication.get("submittedAt")))


def _head(number: int, publication: dict[str, object]) -> str:
    sha = _SHA.search(str(publication.get("body") or ""))
    if sha is None:
        raise _fail(f"a trusted Agent Review verdict on PR #{number} names no **SHA:** line")
    return sha.group(1)


def _start(head: str, at: datetime, previous: datetime | None, starts: dict[str, datetime | None],
           attempts: dict[str, list[datetime] | None]) -> tuple[str, datetime | None, str | None]:
    """The rule, the start and why it is missing: a first verdict from the head's pull_request run, a later one
    from the newest Agent Review attempt started after the head's previous verdict and before this one."""
    rule = RULES[0] if previous is None else RULES[1]
    if head not in starts:
        return rule, None, "unlisted"
    if previous is None:
        pushed = starts[head]  # a run created after the verdict is no start: never a negative wait (hstack#5292)
        gap = "no_pr_run" if pushed is None else ("pr_run_after_verdict" if pushed > at else None)
        return rule, (pushed if gap is None else None), gap
    tries = attempts.get(head)
    if tries is None:
        return rule, None, "attempts_partial"
    own = [t for t in tries if previous < t <= at]
    return rule, (max(own) if own else None), (None if own else "no_trigger")


def _size(node: dict[str, object], what: str) -> int:
    """A PR's or a file's changed lines, additions plus deletions; a missing or negative count is refused, never 0."""
    counts = (node.get("additions"), node.get("deletions"))
    if not all(isinstance(c, int) and not isinstance(c, bool) and c >= 0 for c in counts):
        raise _fail(f"{what} has unreadable additions or deletions {counts!r}; its size cannot be graded")
    return sum(c for c in counts if isinstance(c, int))


def _files(pr: dict[str, object], number: int) -> list[list[object]] | None:
    """``[path, changed lines]`` per changed file; None when GitHub listed only the first 100."""
    what = f"PR #{number} files"
    if page_info(pr.get("files"), what)[0]:
        return None
    files: list[list[object]] = []
    for node in _objects(pr.get("files"), what):
        path = node.get("path")
        if not isinstance(path, str) or not path:
            raise _fail(f"a changed file of PR #{number} carries no path ({path!r}); it cannot be told from a synced "
                        "one")
        files.append([path, _size(node, f"file {path} of PR #{number}")])
    return files


def _review(number: int, publication: dict[str, object], start: tuple[str, datetime | None, str | None],
            size: int, files: list[list[object]] | None) -> dict[str, object]:
    """One verdict publication as a review record."""
    body = str(publication.get("body") or "")
    at, head, counts = _published_at(publication), _head(number, publication), _review_counts(body)
    rule, began, gap = start
    return {"pr": number, "head": head, "rung": _rung(body), "high": counts["high"], "medium": counts["medium"],
            "fresh": _REUSED.search(body) is None, "at": at.isoformat(), "unmeasured": gap, "rule": rule,
            "wait_seconds": None if began is None else (at - began).total_seconds(), "size": size,
            "files": files, "run": _run_id(body), "classes": classes_of(body),
            "carried": carried_of(body, "MEDIUM"), "carried_high": carried_of(body, "HIGH")}


@dataclass(frozen=True)
class _Verdict:
    """One verdict published before its PR's merge; ``previous`` is when its head's verdict before it came."""

    at: datetime
    head: str
    previous: datetime | None
    publication: dict[str, object]


def _verdicts(number: int, pr: dict[str, object], comments: list[dict[str, object]]) -> list[_Verdict]:
    """The PR's verdicts published before its merge, oldest first."""
    reviews = _whole(pr.get("reviews"), f"PR #{number} reviews",
                     f"PR #{number} has more than 100 reviews; its verdicts may be partial")
    merged = parse_instant(str(pr.get("mergedAt")))
    # The cutoff comes BEFORE parsing (hstack#5008): a post-merge publication is outside the sample, so even a
    # malformed one cannot make the section UNKNOWN.
    # The verdict test runs before the date is parsed (hstack#5014 review): an ordinary bot comment is no sample.
    found = [p for p in trusted_publications({"comments": comments, "reviews": reviews}) if _is_verdict(p)]
    kept = sorted(((_published_at(p), _head(number, p), p) for p in found if _published_at(p) <= merged),
                  key=lambda item: item[0])
    previous: dict[str, datetime] = {}
    out: list[_Verdict] = []
    for at, head, publication in kept:
        out.append(_Verdict(at, head, previous.get(head), publication))
        previous[head] = at
    return out


def _records(ctx: Context, number: int, pr: dict[str, object], verdicts: Sequence[_Verdict],
             commits: dict[str, object]) -> list[dict[str, object]]:
    """The PR's verdicts as JSON the cache can keep; ``commits`` holds the listed heads that carry one."""
    starts: dict[str, datetime | None] = {}
    for oid in sorted({v.head for v in verdicts} & _listed_heads(pr, number)):
        branch = pr.get("headRefName")
        if not isinstance(branch, str) or not branch.strip():
            raise _fail(f"PR #{number} has an invalid headRefName ({branch!r}); its own runs cannot be told apart")
        starts[oid] = first_run(ctx, commits[oid], HeadOf(oid, branch, parse_instant(str(pr.get("createdAt")))))
    again = {v.head for v in verdicts if v.previous is not None and v.head in starts}
    tries = {oid: attempts(commits[oid], oid) for oid in sorted(again)}
    size, files = _size(pr, f"PR #{number}"), _files(pr, number)
    return [_review(number, v.publication, _start(v.head, v.at, v.previous, starts, tries), size, files)
            for v in verdicts]


def _read_batch(ctx: Context, numbers: Sequence[int]) -> dict[int, list[dict[str, object]]]:
    """The records of ``numbers``, two GraphQL calls for all of them (``reviews_batch`` names what costs more)."""
    prs = read_prs(ctx, numbers)
    verdicts = {number: _verdicts(number, pr, comments) for number, (pr, comments) in prs.items()}
    # Only the listed heads that carry a verdict are read; a head absent from them is unlisted.
    heads: dict[str, bool] = {}
    for number, (pr, _) in prs.items():
        listed = _listed_heads(pr, number)
        for verdict in verdicts[number]:
            if verdict.head in listed:
                heads[verdict.head] = heads.get(verdict.head, False) or verdict.previous is not None
    commits = read_heads(ctx, heads)
    return side_by_side(list(prs), lambda number: _records(ctx, number, prs[number][0], verdicts[number], commits))


def _kept_files(row: dict[str, object], where: str) -> tuple[tuple[str, int], ...] | None:
    """A record's file list; null is a list GitHub cut, so an omitted field is refused."""
    if "files" not in row:
        raise _fail(f"{where} has no files field; an omitted file list is not a cut one")
    files = row["files"]
    if files is None:
        return None
    if not isinstance(files, list) or not all(
            isinstance(item, list) and len(item) == 2 and isinstance(item[0], str) and type(item[1]) is int
            and item[1] >= 0 for item in files):
        raise _fail(f"{where} has files {str(files)[:200]}, not [path, changed lines] pairs or null")
    return tuple((str(path), int(lines)) for path, lines in files)


def _as_review(record: object) -> Review:
    row = _dict(record, "a cached review record")
    where = f"the cached record of PR #{row.get('pr')} head {str(row.get('head'))[:12]}"
    if "wait_seconds" not in row:
        raise _fail(f"{where} has no wait_seconds field; an omitted wait is not a null one")
    wait, gap, rule = row["wait_seconds"], row.get("unmeasured"), row.get("rule")
    # Types first: a boolean is an int in Python, and an unhashable reason would raise a bare TypeError.
    if isinstance(wait, bool) or not (wait is None or isinstance(wait, (int, float))):
        raise _fail(f"{where} has wait_seconds {wait!r}, not a number or null")
    if wait is None and not (isinstance(gap, str) and gap in UNMEASURED):
        raise _fail(f"{where} has an unmeasured wait with reason {gap!r}, not one of {sorted(UNMEASURED)}")
    if rule not in RULES:
        raise _fail(f"{where} has rule {rule!r}, not one of {list(RULES)}")
    size = row.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise _fail(f"{where} has size {size!r}, not a count of changed lines")
    measured = None if wait is None else float(wait)
    reason = None if measured is not None else str(gap)
    run, at = row.get("run"), row.get("at")
    if not isinstance(run, str) or not isinstance(at, str):
        raise _fail(f"{where} has run {run!r} and at {at!r}, not two texts")
    try:
        parse_instant(at)
    except ValueError as exc:
        raise _fail(f"{where} was published at {at!r}, which is no instant: {exc}") from exc
    return Review(int(str(row["pr"])), str(row["head"]), str(row["rung"]), int(str(row["high"])),
                  int(str(row["medium"])), row.get("fresh") is True, measured, reason, str(rule), size, run, at,
                  *from_record(row, where), files=_kept_files(row, where))


def _key(ctx: Context, number: int, updated: str) -> str:
    """Everything the PR's record depends on; ``updated`` is the PR's ``updatedAt``."""
    return f"{CACHE_KEY}|{ctx.repo}|{ctx.board.review_check}|{number}|{updated}"


def repo_of(key: str) -> str | None:
    """The repository of a record kept under this definition (:func:`_key`); None for any other key."""
    parts = key.split("|")
    return parts[1] if len(parts) == 5 and parts[0] == CACHE_KEY else None


def _parsed(text: str) -> list[Review]:
    records = json.loads(text)
    if not isinstance(records, list):
        raise _fail(f"it is {type(records).__name__}, not a list of reviews")
    return [_as_review(record) for record in records]


def kept_reviews(key: str, text: str) -> list[Review]:
    """The reviews of a record another repository's board kept; a damaged one is named on stderr and proves nothing."""
    try:
        return _parsed(text)
    except (KeyError, ValueError, MeasureError) as exc:
        print(f"check-platform: the kept review record of key {key!r} is damaged: {type(exc).__name__}: {exc}; "
              "skipped", file=sys.stderr)
        return []


def _stored(store: ImmutableCache, key: str) -> list[Review] | None:
    """The record kept under ``key``; None when there is none, or when it cannot be read, which is named on stderr."""
    text = store.read(key)
    if text is None:
        return None
    try:
        return _parsed(text)
    except (KeyError, ValueError, MeasureError) as exc:
        print(f"check-platform: the kept review record {store.path_of(key)} (key {key!r}) is damaged: "
              f"{type(exc).__name__}: {exc}; the PR is read again", file=sys.stderr)
        return None


def read(ctx: Context) -> list[Review]:
    """Every verdict on every PR merged in the window; a PR is read once until it is updated."""
    store = shared(FAMILY)
    keys = {number: _key(ctx, number, updated) for number, updated in merged_since(ctx)}
    found = {number: kept for number, key in keys.items() if (kept := _stored(store, key)) is not None}
    missing = [number for number in keys if number not in found]
    for first in range(0, len(missing), PRS_PER_CALL):
        for number, records in _read_batch(ctx, missing[first:first + PRS_PER_CALL]).items():
            found[number] = [_as_review(record) for record in records]
            store.write(keys[number], json.dumps(records))
    return [review for number in keys for review in found[number]]
