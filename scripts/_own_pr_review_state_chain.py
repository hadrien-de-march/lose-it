"""A follow-up PR's trackers, deferral chain depth and current inventory (hstack#4702).

Split out of ``own_pr_review_state.py``. ONE resolver decides which trackers a PR addresses (round 4 of #4704): the
UNION of its closing references, its ledger-mode ``fix-issue-<n>-*`` branch and its ``Fix #<n>:`` title, deduplicated
by :class:`TrackerRef` ``(owner/repo, number)``, each kept only once its title proves it is a deferral tracker; plus
the THEME trackers a partial follow-up declares in its body (``Sections:`` with ``Refs #<n>`` or ``Partially addresses
#<n> (tracker stays open: <what remains>)``, the ruled form of hstack#5641/#5647: a bare ``Partially addresses #<n>``
without its remainder resolves nothing), the form lose-it's grader reads (its
``agent_review_original_mediums_theme.tracker_refs``). Its result, written under :data:`TRACKERS_KEY` for the PR AND
for each parent, is THE follow-up decision (:func:`is_followup_by`): it feeds the follow-up test, the parent lookup (in
the TRACKER's repository) and the inventory digest. ``agent-review.sh`` (``followup_tracker_refs``) enumerates the same
union, the partial form through the same ``_theme_inventory_scope.partial_tracker_numbers``. The digest costs a ``gh``
call per tracker; it is read for EVERY verdict of a follow-up (round 6 of #4704: a clean PASS and a verdict with no
originals section included, so a manifest tracker linked after the review is caught); the depth only for a MEDIUM-only
verdict whose route it can change (``depth_needed``, which reads the review round: hstack#4891).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache

from _deferral_theme_sections import THEME_TITLE_RE, ThemeSectionError
from _deferral_theme_sections import repo_permission as theme_repo_permission
from _own_pr_review_state_bound import depth_needed, read_review_round
from _own_pr_review_state_fetch import (
    _closing_issue_targets,
    _fetch_closing_issue_title,
    closing_issue_titles,
    gh_parent_views,
)
from _own_pr_review_state_followup import (
    CHAIN_DEPTH_KEY,
    EMPTY_INVENTORY,
    INVENTORY_KEY,
    UNMANIFESTED_KEY,
    TrackerRef,
    chain_depth,
    current_inventory,
    followup_context,
    inventory_digest,
    parent_refs,
    parse_original_grades,
    reviewer_grades_none,
)
from _own_pr_review_state_locate import _latest_review_at_head, trusted_publications
from _own_pr_review_state_manifest import ManifestError, theme_body_parents
from _own_pr_review_state_parse import JsonObject, _review_counts
from _own_pr_review_state_rest import rest_issue_view, rest_or_legacy
from _theme_inventory_scope import (
    partial_tracker_numbers,
    pr_body_sections,
    tracker_material,
    verdict_sealed_counts,
    verified_folded,
)
from _theme_void_bodies import gh_cli, void_checked_theme_body
from gh_backoff import run_with_backoff

#: The ``issues.agent_close: ledger_pr`` real-fix branch (``fix-issue-<n>-<slug>``, last path segment): that PR leaves
#: its tracker OPEN, so it may name the tracker only here (``tests/test_own_pr_closure_policy.py``).
_LEDGER_BRANCH_RE = re.compile(r"(?:^|/)fix-issue-(\d+)(?:-[^/]*)?$")
#: A ``Fix #<n>:`` title names issue <n> of the PR's own repository.
#: The label put on a pure canonical propagation PR (hstack#6313: such a PR is never a follow-up).
SYNC_LABEL = "hstack-sync"
_FIX_TITLE_RE = re.compile(r"^Fix #(\d+):", re.IGNORECASE)
_PR_URL_REPO_RE = re.compile(r"^https://[^/]+/([^/]+/[^/]+)/pull/\d+")
_ISSUE_URL_RE = re.compile(r"^https://[^/]+/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)$")
#: The key the resolver writes the VERIFIED trackers under (``["<owner>/<repo>#<n>", ...]``,
#: possibly empty); absent means the resolver never saw the payload.
TRACKERS_KEY = "deferralTrackers"

Tracker = tuple[TrackerRef, str]
TitleFetch = Callable[[int, str], str]


def _pr_repo(pr_data: JsonObject, repo: str | None) -> str | None:
    """The PR's own ``owner/name``: the caller's ``--repo``, else the PR ``url``."""
    if repo:
        return repo
    match = _PR_URL_REPO_RE.match(str(pr_data.get("url") or ""))
    return match.group(1) if match is not None else None


def tracker_candidates(pr_data: JsonObject, repo: str | None) -> list[TrackerRef]:
    """The UNION of the issues the PR may resolve, deduplicated by ``(repo, number)``.

    Every closing reference, each in its OWN repository, plus the issue a ledger-mode ``fix-issue-<n>-*`` branch names
    and the one a ``Fix #<n>:`` title names, both in the PR's own repository. A closing reference never erases the
    branch's tracker. None counts before :func:`resolve_trackers` verifies its title; a named issue whose repository is
    unknown refuses loudly.
    """
    found = {TrackerRef.of(r, n) for n, r in _closing_issue_targets(pr_data)}
    named = [
        match.group(1)
        for match in (
            _LEDGER_BRANCH_RE.search(str(pr_data.get("headRefName") or "")),
            _FIX_TITLE_RE.match(str(pr_data.get("title") or "")),
        )
        if match is not None
    ]
    own_repo = _pr_repo(pr_data, repo)
    if named and own_repo is None:
        raise SystemExit(
            f"own_pr_review_state: the branch or title names issue #{named[0]}, but the PR repository is "
            "unknown (no --repo and no PR url); refusing to decide the follow-up without its tracker"
        )
    found.update(TrackerRef.of(str(own_repo), int(number)) for number in named)
    return sorted(found)


def partial_theme_candidates(pr_data: JsonObject, repo: str | None) -> list[TrackerRef]:
    """The trackers a PARTIAL theme follow-up names without closing them, in the PR's own repository.

    A theme tracker stays open across several follow-ups, so each one declares, in its body's prose, a
    ``Sections: #<parent>, ...`` line and ``Refs #<tracker>`` or ``Partially addresses #<tracker> (tracker
    stays open: ...)``. Without a ``Sections:`` line nothing counts: a ``#N`` in prose is never a candidate.
    :func:`resolve_trackers` keeps one only when its title is a THEME tracker's; an unknown repository is loud.
    """
    numbers = set(partial_tracker_numbers(pr_data.get("body")))  # THE grammar, the reviewer's too
    own_repo = _pr_repo(pr_data, repo)
    if numbers and own_repo is None:
        raise SystemExit(
            f"own_pr_review_state: the body names theme tracker #{min(numbers)} as a partial, but the PR repository "
            "is unknown (no --repo and no PR url); refusing to decide the follow-up without its tracker"
        )
    return sorted(TrackerRef.of(str(own_repo), number) for number in numbers)


def resolve_trackers(
    pr_data: JsonObject,
    repo: str | None,
    *,
    is_tracker: Callable[[str], bool],
    fetch_title: TitleFetch = _fetch_closing_issue_title,
) -> list[Tracker]:
    """THE resolver: each candidate of :func:`tracker_candidates` whose title is a deferral tracker title, and
    each of :func:`partial_theme_candidates` whose title is a deferral tracker's AND a theme tracker's."""
    closing = tracker_candidates(pr_data, repo)
    partial = [ref for ref in partial_theme_candidates(pr_data, repo) if ref not in closing]
    titled = [(ref, fetch_title(ref.number, ref.repo)) for ref in closing]
    titled_partial = [(ref, fetch_title(ref.number, ref.repo)) for ref in partial]
    kept = [(ref, title) for ref, title in titled if is_tracker(title)]
    kept += [(ref, title) for ref, title in titled_partial if is_tracker(title) and is_theme_title(title)]
    return sorted(kept)


def record_trackers(pr_data: JsonObject, titles_key: str, trackers: list[Tracker]) -> None:
    """Write the resolver's result: the verified tracker titles and identities."""
    pr_data[titles_key] = [title for _, title in trackers]
    pr_data[TRACKERS_KEY] = [str(ref) for ref, _ in trackers]


def is_followup_by(
    pr_data: Mapping[str, object], title: re.Match[str] | None, branch: re.Match[str] | None, *, closes: bool
) -> bool:
    """THE follow-up decision, from the classifier's title and branch matches.

    A closing reference, a ``Fix #<n>:`` title and a ``fix-issue-<n>-*`` branch
    name a TRACKER: once the resolver ran they count only through its verified
    trackers, so a ``Fix #9:`` PR whose #9 is an ordinary issue is no follow-up.
    The legacy ``Follow-up ... from #<p>`` title and ``...-followup-from-<p>``
    branch name no tracker and count on their own. A payload the resolver never
    saw reads every route unverified (*closes*: it closes a tracker-titled
    issue), the strict reading.

    A PR labelled ``hstack-sync`` is never a follow-up (hstack#6313): its bytes are canonical, so it cannot fix a
    MEDIUM in place, and its ``Fixes <tracker>`` lines close the consumer trackers that the canonical fix it carries
    discharged. It defers its own MEDIUMs like a parent. No ``labels`` list reads as no label, the strict reading.
    """
    labels = pr_data.get("labels")
    if isinstance(labels, list) and any(isinstance(e, dict) and e.get("name") == SYNC_LABEL for e in labels):
        return False
    legacy = (title is not None and _FIX_TITLE_RE.match(title.group(0)) is None) or (
        branch is not None and "fix-issue-" not in branch.group(0)
    )
    verified = pr_data.get(TRACKERS_KEY)
    if isinstance(verified, list):
        return legacy or bool(verified)
    return title is not None or branch is not None or closes


def _gh_issue_view(ref: TrackerRef, fields: str) -> tuple[object, str]:
    """``(payload, raw text)`` of ``gh issue view`` (GraphQL) of *ref*; a failed read is a loud ``SystemExit``."""
    cmd = ["gh", "issue", "view", str(ref.number), "--repo", ref.repo, "--json", fields]
    result = run_with_backoff(lambda: subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False),
                              f"gh issue view {ref}")
    if result.returncode != 0:
        raise SystemExit(f"own_pr_review_state: gh issue view {ref} failed (rc={result.returncode}): {result.stderr}")
    return json.loads(result.stdout), result.stdout


def _rest_issue_view(ref: TrackerRef, fields: str) -> tuple[object, str]:
    payload = rest_issue_view(ref.number, ref.repo, fields)
    return payload, json.dumps(payload)


def _issue_view(ref: TrackerRef, fields: str) -> JsonObject:
    """*ref* with *fields*, over REST (ETag-cached, hstack#6502) else ``gh issue view``; a failed read or another
    issue's answer is a loud ``SystemExit``."""
    payload, raw = rest_or_legacy(
        f"{ref} (issue)", lambda: _rest_issue_view(ref, fields), lambda: _gh_issue_view(ref, fields)
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("body"), str):
        raise SystemExit(f"own_pr_review_state: gh issue view {ref} returned no string body: {raw[:200]!r}")
    url = _ISSUE_URL_RE.match(str(payload.get("url") or ""))
    answered = TrackerRef.of(url.group(1), int(url.group(2))) if url is not None else None
    if answered != ref or payload.get("number") != ref.number:
        raise SystemExit(f"own_pr_review_state: gh issue view {ref} answered another issue: {raw[:200]!r}")
    return payload


def fetch_issue_body(ref: TrackerRef) -> str:
    """One per-parent tracker body via ``gh issue view``; a failed read or another issue's answer is loud."""
    return str(_issue_view(ref, "number,url,body")["body"])


def repo_permission(repo: str) -> Callable[[str], str]:
    """*repo*'s permission reader: ``_deferral_theme_sections.repo_permission``, the one lookup (the Actions bot
    answered ``write``), with its refusal as a :class:`ManifestError` naming the author and the repository."""
    lookup = theme_repo_permission(repo)

    def permission(login: str) -> str:
        try:
            return lookup(login)
        except ThemeSectionError as exc:
            raise ManifestError(str(exc)) from exc

    return permission


def fetch_theme_tracker_body(
    ref: TrackerRef,
    view: Callable[[TrackerRef, str], JsonObject] = _issue_view,
    permissions: Callable[[str], Callable[[str], str]] = repo_permission,
    run_gh: Callable[[Sequence[str]], str] = gh_cli,
) -> str:
    """A THEME tracker's body as the reviewer reads it (``void_checked_theme_body``: past a partial's void seal,
    whose PR *run_gh* reads). A comment list that is not one, a section or sealer PR that cannot be read, or an
    author who cannot write to ``ref.repo`` (*permissions*) is a :class:`ManifestError` naming the tracker."""
    comments = view(ref, "number,url,body,comments").get("comments")
    if not isinstance(comments, list):
        raise ManifestError(f"theme tracker {ref}: gh returned {type(comments).__name__} for comments, not a list")
    try:
        return void_checked_theme_body(comments, permissions(ref.repo), run_gh=run_gh, repo=ref.repo,
                                       tracker=ref.number)
    except (ThemeSectionError, ManifestError) as exc:
        raise ManifestError(f"theme tracker {ref}: {exc}") from exc


def is_theme_title(title: str) -> bool:
    """Whether *title* is a theme tracker's (``Deferred MEDIUM findings, theme <theme>``)."""
    return THEME_TITLE_RE.match(title) is not None


def followup_parents(
    own_repo: str | None, title: str, trackers: list[Tracker], bodies: Mapping[TrackerRef, str]
) -> list[TrackerRef]:
    """The parents a follow-up names: a per-parent tracker's ``from #<p>``, and a theme tracker's section parents.

    With no theme tracker this is :func:`parent_refs` unchanged (the per-parent path). A theme tracker's
    parents are its counted sections' (read from its :func:`theme_tracker_body`, in its own repository).
    With a theme tracker the PR title is never read: a theme follow-up is titled after its TRACKER
    (``Follow-up MEDIUMs from #<tracker>``), so its ``#<n>`` is an issue, not a parent. A theme tracker
    with no counted section makes the whole result empty, so the depth is unknown and fails closed, even
    beside a tracker that names a parent.
    """
    themed = [(ref, t) for ref, t in trackers if is_theme_title(t)]
    if not themed:
        return parent_refs(own_repo, title, trackers)
    sections = [theme_body_parents(bodies[ref]) for ref, _ in themed]
    if not all(sections):  # a theme tracker that names no parent makes the depth unknown, whatever its siblings name
        return []
    legacy = [(ref, t) for ref, t in trackers if not is_theme_title(t)]
    found = {TrackerRef.of(ref.repo, parent) for (ref, _), parents in zip(themed, sections) for parent in parents}
    return sorted(found | set(parent_refs(own_repo, "", legacy)))


def record_inventory(
    pr_data: JsonObject, trackers: list[Tracker], fetch_body: Callable[[TrackerRef], str], verdict: str = ""
) -> None:
    """Write the CURRENT trackers' digest and the trackers with no manifest; a malformed manifest is loud.

    A theme tracker is hashed as :func:`_theme_inventory_scope.theme_scope`, never whole, so another parent's
    section appended after the review leaves the grades of *verdict* current. A *verdict* whose reviewer grades
    no originals (:func:`reviewer_grades_none`) leaves every tracker unmanifested and the inventory empty, so the
    #4891 round bound applies to its theme trackers too instead of ``originals_stale`` on every verdict."""
    digest: str | None
    try:
        digest, unmanifested = current_inventory((str(ref), fetch_body(ref)) for ref, _ in trackers)
        if reviewer_grades_none(verdict):
            digest, unmanifested = EMPTY_INVENTORY, sorted(str(ref) for ref, _ in trackers)
        elif any(is_theme_title(title) for _, title in trackers):
            digest = _scoped_digest(pr_data, trackers, fetch_body, frozenset(unmanifested), verdict)
    except ManifestError as exc:
        raise SystemExit(f"own_pr_review_state: {exc}") from exc
    pr_data[INVENTORY_KEY] = digest
    pr_data[UNMANIFESTED_KEY] = unmanifested


def _scoped_digest(
    pr_data: JsonObject, trackers: list[Tracker], fetch_body: Callable[[TrackerRef], str],
    unmanifested: frozenset[str], verdict: str,
) -> str | None:
    """The inventory digest with each theme tracker scoped to the sections the follow-up's grading covers: those
    its ``Sections:`` line names, else those the verdict graded. ``None`` (unread: fails closed as stale) for a
    ``Sections:`` line that does not parse, named on stderr with the PR (hstack#5644: an operator tells a bad
    declaration from an edited tracker)."""
    try:
        parents = pr_body_sections(pr_data.get("body"))
    except ThemeSectionError as exc:
        print(f"own_pr_review_state: PR {pr_data.get('url') or '(no url)'}: its theme tracker inventory reads as "
              f"unread, so the grades are stale, because its `Sections:` declaration does not parse: {exc}",
              file=sys.stderr)
        return None
    sealed = verdict_sealed_counts(verdict) if parents is None else {}
    rows = [
        (str(ref), tracker_material(fetch_body(ref), theme=is_theme_title(title), parents=parents,
                                    upto=sealed.get(str(ref)), folded=verified_folded(
            pr_data.get("body"), ref.number, fetch_body(ref), lambda n: fetch_body(TrackerRef.of(ref.repo, n)))))
        for ref, title in trackers if str(ref) not in unmanifested
    ]
    return inventory_digest(rows)


def _body_reader(
    trackers: list[Tracker], fetch_body: Callable[[TrackerRef], str], fetch_theme_body: Callable[[TrackerRef], str],
) -> tuple[Callable[[TrackerRef], str], dict[TrackerRef, str]]:
    """A reader of each tracker's body, once, and the bodies it read: *fetch_theme_body* but for a per-parent one."""
    legacy = {ref for ref, title in trackers if not is_theme_title(title)}  # any other ref is a fold's destination
    bodies: dict[TrackerRef, str] = {}

    def fetch(ref: TrackerRef) -> str:
        if ref not in bodies:
            bodies[ref] = (fetch_body if ref in legacy else fetch_theme_body)(ref)
        return bodies[ref]

    return fetch, bodies


def _parent_is_followup(
    parents: list[TrackerRef], titles_key: str, is_tracker: Callable[[str], bool],
    is_followup: Callable[[JsonObject], bool], fetch_title: TitleFetch,
) -> Callable[[TrackerRef], bool]:
    """Whether a parent PR (all *parents* are read together) is a follow-up, by the SAME resolver in its repository."""
    views = gh_parent_views(parents) if parents else {}

    def parent_is_followup(parent: TrackerRef) -> bool:
        parent_data = views[parent]
        titles = closing_issue_titles(parent_data)
        found = resolve_trackers(parent_data, parent.repo, is_tracker=is_tracker,
                                 fetch_title=lambda n, repo: titles.get((n, repo.lower())) or fetch_title(n, repo))
        record_trackers(parent_data, titles_key, found)
        return is_followup(parent_data)

    return parent_is_followup


def annotate_followup(
    pr_data: JsonObject,
    repo: str | None,
    *,
    titles_key: str,
    is_tracker: Callable[[str], bool],
    is_followup: Callable[[JsonObject], bool],
    fetch_title: TitleFetch = _fetch_closing_issue_title,
    fetch_body: Callable[[TrackerRef], str] = fetch_issue_body,
    fetch_theme_body: Callable[[TrackerRef], str] | None = None,
) -> None:
    """Record the resolver's trackers, the CURRENT inventory, and the depth.

    The inventory is read for every verdict of a follow-up (clean PASS and section-less verdicts included); the depth
    only for a deferrable MEDIUM-only verdict. The parent is resolved by the SAME resolver, in its tracker's repository.
    A failed ``gh`` read is a loud ``SystemExit``, never a silent depth of 1; a theme tracker is read via
    *fetch_theme_body*, by default :func:`fetch_theme_tracker_body` asking each author's permission once per run.
    """
    permissions = lru_cache(maxsize=None)(repo_permission)
    theme_body = fetch_theme_body or (lambda ref: fetch_theme_tracker_body(ref, permissions=permissions))
    trackers = resolve_trackers(pr_data, repo, is_tracker=is_tracker, fetch_title=fetch_title)
    fetch, bodies = _body_reader(trackers, fetch_body, theme_body)
    record_trackers(pr_data, titles_key, trackers)
    head = str(pr_data.get("headRefOid") or "")
    publications = trusted_publications(pr_data)
    body = _latest_review_at_head(publications, head)
    if body is None or not is_followup(pr_data):
        return
    # Round 6 of #4704: EVERY verdict, so a manifest tracker linked after the review is never closed ungraded.
    record_inventory(pr_data, trackers, fetch, body)
    grades = parse_original_grades(body, pr_body=str(pr_data.get("body") or ""))
    round_no = read_review_round(publications, head).number
    if not depth_needed(grades, _review_counts(body), followup_context(pr_data), round_no):
        return
    parents = followup_parents(_pr_repo(pr_data, repo), str(pr_data.get("title") or ""), trackers, bodies)
    probe = _parent_is_followup(parents, titles_key, is_tracker, is_followup, fetch_title)
    pr_data[CHAIN_DEPTH_KEY] = chain_depth(parents, probe)
