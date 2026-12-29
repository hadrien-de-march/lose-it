#!/usr/bin/env python3
"""The ``gh`` half of the deferral tools: list trackers, fail CLOSED on any doubt.

Split out of ``check_deferral_duplicate.py`` by RESPONSIBILITY: this module
knows how to ask GitHub for candidate trackers and nothing about what makes two
of them the same deferral (that is ``deferral_tracker_match.py``). Every read
raises :class:`DuplicateCheckError` rather than returning a smaller answer,
because a listing that silently drops rows reads as "no duplicate" — the green
this tool exists to withhold.

``run_gh`` is the ONE subprocess boundary of the filing and pickup checks; tests
patch it (or ``subprocess``) HERE, and every caller reaches ``gh`` through it.

Ported from the reference consumer repository; ``#NNNN`` numbers in these
comments are that repository's issues and PRs.
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gh_read_retry
from _deferral_theme_close import SectionState
from _deferral_theme_sections import ThemeSectionError, is_theme_tracker, repo_permission
from _theme_void_bodies import void_checked_section_state  # a partial's seal is void (hstack#5756)
from _tracker_comment_rows import comment_rows, read_workers  # REST behind the ETag cache (hstack#6943)
from deferral_tracker_match import (
    _CANDIDATE_LABELS,
    DuplicateCheckError,
    TrackerIssue,
    parse_source_shas,
)
from gh_quota_deferral import spent_cause  # noqa: E402

#: A SANITY CEILING, not a page size. ``gh issue list`` paginates internally,
#: so ``--limit N`` returns up to N rows across as many API pages as it needs;
#: the number here only bounds how large a backlog this check is willing to
#: enumerate before declaring that something else is broken.
#:
#: It must sit AT the row cap ``gh issue list`` will return at all, never above
#: it. Measured on the reference consumer 2026-09-20: ``--limit 1005`` and
#: ``--limit 1100`` both return exactly 1000 rows against a real population of
#: 1005 (the search backend caps a result set at 1000). A ceiling above that
#: cap can never be reached, so the refusal below would be dead and the
#: truncation it exists to catch SILENT. At 1000 a full page raises, which is
#: the fail-closed direction. (It was once 100 — below the routine backlog of
#: 105 open trackers, so every caller hit the refusal and nobody could file.)
#:
#: This bounds a listing only where the listing is SCOPED to what the check
#: needs (see :func:`closed_trackers`). An unscoped listing of a population
#: that only grows is not made safe by any number here.
_GH_RESULT_CAP = 1000

_LIST_LIMIT = _GH_RESULT_CAP


def run_gh(args: list[str]) -> str:
    """One ``gh`` invocation, raising on any non-zero exit.

    PUBLIC because ``deferral_pickup`` and the CLI's head probe run their own
    ``gh`` reads and must fail closed the same way; a private copy elsewhere
    would be a second error contract to keep in step with this one. A READ that
    GitHub or the network dropped is asked again first (``gh_read_retry.py``).
    """
    argv = ["gh", *args]
    proc = gh_read_retry.ask(argv, lambda bound: subprocess.run(argv, capture_output=True, text=True, check=False,
                                                                timeout=bound))
    if proc.returncode != 0:
        raise DuplicateCheckError(
            f"`gh {' '.join(args)}` exited {proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '').strip()}"
        ) from spent_cause(proc)
    return proc.stdout


def resolve_repo() -> str:
    """``owner/name`` of the repo the current directory belongs to."""
    raw = run_gh(["repo", "view", "--json", "nameWithOwner"])
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise DuplicateCheckError(f"could not parse `gh repo view` output as JSON: {exc}") from exc
    slug = str(data.get("nameWithOwner") or "").strip() if isinstance(data, dict) else ""
    if not slug:
        raise DuplicateCheckError("`gh repo view` returned no nameWithOwner — pass --repo explicitly")
    return slug


def require_head_is_the_pr_head(repo: str, parent_pr: int, head: str) -> None:
    """Refuse a ``--head`` that is not PR ``parent_pr``'s CURRENT head.

    :func:`_validate_head` only checks the SHAPE, and a fabricated SHA has that
    shape. Measured on the reference consumer: an agent completed a printed
    12-character abbreviation with 28 invented characters; the check answered
    ``OK`` and granted a claim on a commit that does not exist, and a tracker
    carrying the phantom SHA was filed. A phantom SHA can never collide with a
    real tracker, so the query is guaranteed to come back clean — the guard
    says "go ahead" for precisely the input it exists to catch. The protocol
    validates a deferral against the CURRENT head, so any other head is an
    error here, never an intent.
    """
    actual = run_gh(["api", f"repos/{repo}/pulls/{parent_pr}", "--jq", ".head.sha"]).strip().lower()
    if not actual:
        raise DuplicateCheckError(
            f"could not read the head SHA of PR #{parent_pr} in {repo} — "
            "refusing to key a deferral on an unverified SHA."
        )
    if actual != head:
        raise DuplicateCheckError(
            f"--head {head} is NOT the current head of PR #{parent_pr}.\n"
            f"  given:   {head}\n"
            f"  current: {actual}\n"
            "The deferral protocol keys on the head the review verdict was "
            "issued against, so a different SHA produces artifacts the merge "
            "gate will reject. Resolve it rather than transcribing it:\n"
            f"  gh api repos/{repo}/pulls/{parent_pr} -q .head.sha\n"
            "(own_pr_review_state.py prints a 12-character ABBREVIATION in "
            "its rationale line — that is not a usable Source SHA.)"
        )


def parent_head_note(repo: str, parent_pr: int, source_sha: str) -> str | None:
    """For a PICKUP: where the parent stands when it left ``source_sha``, else ``None``.

    A pickup keys on the SHA its tracker records. The parent often takes a commit after the deferral and then merges;
    the finding stays as valid, and the parent's new head is on no tracker. A made-up SHA is refused by the pickup
    itself, which finds it on no tracker. A parent that cannot be read raises: unread is not unmoved.
    """
    raw = run_gh(["api", f"repos/{repo}/pulls/{parent_pr}", "--jq", '[.head.sha, .state, (.merged_at // "")] | join("|")'])
    fields = [field.strip().lower() for field in raw.split("|")]
    if len(fields) != 3 or not fields[0] or not fields[1]:
        raise DuplicateCheckError(f"could not read the head and state of parent PR #{parent_pr} in {repo} (got "
                                  f"{raw.strip()!r}), so whether its finding still stands is not known.")
    head, state, merged = fields
    if merged:
        return f"parent PR #{parent_pr} is merged (final head {head})"
    if state != "open":
        return (f"parent PR #{parent_pr} was closed without a merge (head {head}): check that the finding still applies "
                "to main")
    return None if head == source_sha else f"parent PR #{parent_pr} has moved on to {head}"


def require_recorded_in_full(repo: str, issue: TrackerIssue, parent_pr: int, head: str, *, sealing: bool) -> None:
    """For a PICKUP that *issue* covers: a stamp with only the beginning of a commit fits an invented one as well, so
    such a stamp counts only while ``head`` is the parent's current head. A seal closes a section already posted, by
    whatever stamp it has."""
    stamps = ([section.source_sha for section in issue.theme.counted if section.parent == parent_pr]
              if issue.theme is not None else parse_source_shas(issue.body))
    if sealing or head in [stamp.lower() for stamp in stamps]:
        return
    try:
        require_head_is_the_pr_head(repo, parent_pr, head)
    except DuplicateCheckError as error:
        raise DuplicateCheckError(f"tracker #{issue.number} records only the beginning of a commit for parent PR "
                                  f"#{parent_pr}, which does not prove --head: {error}") from error


def open_trackers(repo: str) -> list[TrackerIssue]:
    """Every OPEN issue in ``repo`` carrying ANY candidate tracker label.

    The UNION of the labels, gathered one query per label and merged on issue
    number — ``gh issue list --label A --label B`` is an AND, which is the
    opposite of what this needs. A row that appears under both labels is
    counted once.
    """
    merged: dict[int, TrackerIssue] = {}
    permission_for = repo_permission(repo)  # one reader per listing: each author asked once, not once per tracker
    for label in _CANDIDATE_LABELS:
        for issue in _issues_with_label(repo, label, state="open", permission_for=permission_for):
            merged[issue.number] = issue
    return [merged[number] for number in sorted(merged)]


def closed_trackers(repo: str, *, parent_pr: int) -> list[TrackerIssue]:
    """CLOSED candidate trackers in ``repo`` that could name ``parent_pr``.

    The DUPLICATE arm needs these and only the duplicate arm does (#10193).
    Measured twice in one session on the reference consumer: a tracker was
    filed for a (parent, Source SHA) that an already-CLOSED tracker cited and
    whose fix had already merged, because this check listed OPEN issues only
    and exited 0, "safe to file". A RESOLVED deferral is not an ABSENT one: the
    Source SHA identifies one review verdict on one head, and a closed tracker
    for it says the work was DONE — a stronger reason not to file than
    "someone else is holding it".

    SCOPED to the parent, and that is what makes this arm survivable. The OPEN
    population is DRAINED by resolution; the CLOSED one only ever grows, so an
    unscoped closed listing is a query whose result set only increases, and any
    ceiling over it is a date rather than a bound (#10199: 1005 closed trackers
    were truncated to 1000 without a word). The scope key is the PARENT because
    :func:`deferral_tracker_match.find_duplicates` requires ``#<parent>`` in the
    title or body, so a row the search drops on that key could not have matched
    anyway. The SHA would be the WRONG key: stamps match by prefix, so a tracker
    stamped with an abbreviation is invisible to a search for the full head.
    """
    merged: dict[int, TrackerIssue] = {}
    permission_for = repo_permission(repo)
    for label in _CANDIDATE_LABELS:
        # ``in:title,body,comments``: a closed THEME tracker names the parent only in its section COMMENT
        # (hstack#5496), so the search says outright that comments are in scope.
        for issue in _issues_with_label(repo, label, state="closed", search=f"{parent_pr} in:title,body,comments",
                                        permission_for=permission_for):
            merged[issue.number] = issue
    return [merged[number] for number in sorted(merged)]


def _issues_with_label(
    repo: str, label: str, *, state: str, search: str = "", permission_for: Callable[[str], str] | None = None
) -> list[TrackerIssue]:
    """Every issue in ``repo`` carrying exactly ``label``, in ``state``.

    ONE reader for both states, because the FAIL-CLOSED contract is the whole
    point of this function and a second copy is how one of the two stops
    honouring it. ``search`` narrows the population the ceiling has to bound;
    an EMPTY ``search`` enumerates the whole labelled population, honest only
    for one that DRAINS. The scope is named in every refusal.
    """
    scope = f"{state} {label}" + (f" (--search {search})" if search else "")
    raw = run_gh([
        "issue", "list", "--repo", repo, "--state", state, "--label", label,
        *(["--search", search] if search else []),
        "--json", "number,title,body,labels", "--limit", str(_LIST_LIMIT),
    ])
    rows = _decode_rows(raw, f"{scope} in {repo}")
    if len(rows) >= _LIST_LIMIT:
        raise DuplicateCheckError(_ceiling_refusal(scope, search))
    issues = [_tracker_from_row(row, f"{scope} in {repo} row {index}") for index, row in enumerate(rows)]
    return _with_theme_states(repo, issues, permission_for)


def _with_theme_states(
    repo: str, issues: list[TrackerIssue], permission_for: Callable[[str], str] | None
) -> list[TrackerIssue]:
    """:func:`with_theme_state` of every issue, in order, ``read_workers()`` at a time (hstack#6943).

    ``pool.map`` re-raises the first failed read in listing order, so one unreadable tracker still refuses the whole
    listing, as the one-at-a-time read did.
    """
    try:
        workers = read_workers()
    except ThemeSectionError as exc:
        raise DuplicateCheckError(f"cannot read the trackers of {repo}: {exc}") from exc
    if workers <= 1 or len(issues) <= 1:
        return [with_theme_state(repo, issue, permission_for) for issue in issues]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda issue: with_theme_state(repo, issue, permission_for), issues))


def with_theme_state(
    repo: str, issue: TrackerIssue, permission_for: Callable[[str], str] | None = None
) -> TrackerIssue:
    """A THEME tracker with its sections read from its comments; a per-parent tracker unchanged (no ``gh`` call)."""
    if not is_theme_tracker(issue.title, issue.body):
        return issue
    return dataclasses.replace(issue, theme=theme_state(repo, issue.number, permission_for))


def theme_state(repo: str, number: int, permission_for: Callable[[str], str] | None = None) -> SectionState:
    """Theme tracker ``number``'s counted sections, seal and ticks, from its comments.

    Its sections are comments, so this is the ONLY place a theme tracker's deferrals can be seen; an unread or
    malformed comment list refuses rather than reads as "no section". The comments come over conditional REST
    (``_tracker_comment_rows``, hstack#6943: an unchanged tracker costs a free 304, a changed one is re-read whole),
    else from ``gh issue view --json comments``. *permission_for* is the caller's writer lookup, shared across one
    listing so each author is asked once per run. A seal by a partial follow-up is void and read past
    (``_theme_inventory_scope.void_seals``; OPERATOR RULING 2026-12-01, hstack#5756), so ``--seal-pr`` seals such a
    tracker for a real closer.
    """
    where = f"comments of theme tracker {repo}#{number}"
    try:
        comments = comment_rows(repo, number, lambda: _graphql_comments(repo, number, where))
        permission = permission_for or repo_permission(repo)
        return void_checked_section_state(comments, permission, run_gh=run_gh, repo=repo, tracker=number)
    except (json.JSONDecodeError, KeyError, ThemeSectionError) as exc:
        raise DuplicateCheckError(f"could not read the {where}: {exc}") from exc


def _graphql_comments(repo: str, number: int, where: str) -> list[Mapping[str, object]]:
    """The legacy read, ``gh issue view --json comments`` (GraphQL); a payload without a comment array refuses."""
    raw = run_gh(["issue", "view", str(number), "--repo", repo, "--json", "comments"])
    payload = json.loads(raw)
    comments = payload["comments"] if isinstance(payload, dict) else None
    if not isinstance(comments, list):
        raise DuplicateCheckError(f"the {where} are not a JSON array: {raw[:200]!r}")
    return comments


def _decode_rows(raw: str, scope: str) -> list[object]:
    """The listing as a JSON array, or a refusal naming which listing broke.

    An EMPTY stdout is refused, never read as ``[]``: ``gh`` prints ``[]`` for an
    empty result, so a blank body means the query was intercepted or never ran,
    and reading it as "no trackers" would authorise filing a duplicate.
    """
    if not raw.strip():
        raise DuplicateCheckError(
            f"the {scope} issue list exited 0 but printed NOTHING — an unanswered query is not "
            "an empty backlog. Check `gh auth status` and any `gh` wrapper on PATH, then retry."
        )
    try:
        rows = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DuplicateCheckError(f"could not parse the {scope} issue list as JSON: {exc}") from exc
    if not isinstance(rows, list):
        raise DuplicateCheckError(f"the {scope} issue list is not a JSON array: {rows!r}")
    return rows


def _ceiling_refusal(scope: str, search: str) -> str:
    """Why a full page is a refusal — and the TRUE diagnosis, which differs by scope.

    An UNSCOPED page that fills means the labelled backlog has outgrown the
    protocol. A SCOPED page that fills means ONE parent's own trackers filled
    it, which is not a backlog story at all; telling that reader to triage the
    backlog would send them to the wrong place.
    """
    if search:
        diagnosis = (
            f"This is not a paging limit, and it is not the backlog: the query was already "
            f"NARROWED to `--search {search}`, so ONE scope alone filled the page. Something "
            "about that scope is wrong — a parent with that many trackers, or a search term "
            "matching far more than it should. It needs an OPERATOR to look at that scope."
        )
    else:
        diagnosis = (
            "This is not a paging limit: a backlog that large means the deferral protocol has "
            "stopped working. It needs an OPERATOR to triage the backlog and retire the "
            "trackers whose fixes have landed."
        )
    return (
        f"the {scope} issue list reached the {_LIST_LIMIT}-row sanity ceiling, so a duplicate "
        f"beyond it would be invisible — refusing to report a green. {diagnosis} Your own next "
        "step is to ESCALATE with a `USER DECISION REQUIRED:` comment naming this refusal — "
        "never to skip the check and file the tracker anyway."
    )


def _tracker_from_row(row: object, where: str) -> TrackerIssue:
    """One listing row as a :class:`TrackerIssue`, or a refusal naming the row and field.

    Every REQUESTED field must be present and well-typed. ``gh`` returns every
    key named in ``--json`` (an issue with no body returns ``""``, never
    ``null``), so a missing or ``null`` field is a schema shift; coercing it to
    ``""`` would hide a Source SHA stamp and read a real duplicate as absent.
    """
    if not isinstance(row, dict):
        raise DuplicateCheckError(f"{where} is not a JSON object: {row!r}")
    number = row.get("number")
    if isinstance(number, bool) or not isinstance(number, int):
        raise DuplicateCheckError(f"{where} has no integer 'number': {row!r}")
    title, body = (_required_text(row, key, where) for key in ("title", "body"))
    return TrackerIssue(number=number, title=title, body=body, labels=_label_names(row, where))


def _required_text(row: dict[object, object], key: str, where: str) -> str:
    value = row.get(key)
    if not isinstance(value, str):
        raise DuplicateCheckError(
            f"{where} has an unusable {key!r} ({value!r}) — refusing to read a field this check "
            "cannot see as an empty one, because an unseen stamp reads as 'no duplicate'."
        )
    return value


def _label_names(row: dict[object, object], where: str) -> tuple[str, ...]:
    labels = row.get("labels")
    if not isinstance(labels, list):
        raise DuplicateCheckError(f"{where} has a 'labels' field that is not a JSON array: {labels!r}")
    names: list[str] = []
    for entry in labels:
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name:
            raise DuplicateCheckError(f"{where} has an unreadable label entry: {entry!r}")
        names.append(name)
    return tuple(names)
