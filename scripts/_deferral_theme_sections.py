"""The theme deferral tracker FORMAT: one tracker per theme, one section per parent PR (theme-medium-trackers PR 1).

QTP DECIDED #18222 c7273961784 + c7273970531: deferred MEDIUMs are batched into one open tracker per
THEME instead of one issue per MEDIUM-deferred merge. ``docs/plans/theme-medium-trackers.md`` holds
the design; this module is the ONE place its shapes are written and read.

* The tracker is an issue titled ``Deferred MEDIUM findings, theme <theme>`` whose body is a header
  (``**Theme:** `<theme>```) and is never edited by a deferral.
* Each parent's section is its own issue COMMENT whose first line is ``## Parent #<pr>``, followed by
  ``owner:``, ``**Source SHA:**`` and the verdict's MEDIUM lines verbatim. Comments are append-only, so
  two concurrent deferrals can never lose each other's section the way a read-modify-write of one
  body does (GitHub has no compare-and-swap on an issue body).
* A comment whose first line is ``**Sealed by:** #<pr>`` seals the tracker: sections after the first
  seal never count, and the next deferral of the theme opens a new tracker. Only the follow-up that closes the
  tracker seals it; a partial never does (hstack#5594). A tracker takes new sections only while its OPEN sections
  stay within the 16 KB cap (OPERATOR RULING 2026-12-13, DECIDED c7666382663;
  ``_deferral_theme_cap``), so a theme may hold N open trackers; they seal oldest first
  (``_deferral_pickup_partial.successor_refusal``).
* Open trackers are found by :func:`open_titled_numbers`, a REST listing, never the lagging search index.
* Comments are open to anyone who can comment, so a section or seal counts only from an author with
  write, maintain or admin permission on the repository: every reader that trusts sections reads the
  comment rows through :func:`writer_checked_bodies`, never :func:`ordered_comment_bodies` alone.

Stdlib only: the merge gate loads this file by path, never from ``sys.path``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

#: The label every tracker is filed with (``deferral_tracker_key.create_tracker_issue``); the open listing keys on it.
TRACKER_LABEL = "deferred-medium"
THEME_TITLE_PREFIX = "Deferred MEDIUM findings, theme "
THEME_NAME_PATTERN = r"[a-z0-9][a-z0-9-]*"
THEME_TITLE_RE = re.compile(r"^Deferred MEDIUM findings, theme (" + THEME_NAME_PATTERN + r")$")
_THEME_MARKER_RE = re.compile(r"(?m)^\*\*Theme:\*\* `(" + THEME_NAME_PATTERN + r")`[ \t]*$")
SECTION_HEADING_RE = re.compile(r"^## Parent #(\d+)[ \t]*$")
SEAL_RE = re.compile(r"^\*\*Sealed by:\*\* #(\d+)[ \t]*$")
# Byte-identical to the merge gate and ``_own_pr_review_state_deferral._SOURCE_SHA_RE``.
_SOURCE_SHA_RE = re.compile(r"(?im)^\s*\*\*Source SHA:\*\*\s*`([0-9a-f]{7,40})`")
#: The start of a tracker's originals-manifest opener line (``_own_pr_review_state_manifest``). Defined here, a
#: module that imports no ``_own_pr_review_state_*`` module, so the fold-line grammar and
#: ``_theme_inventory_scope`` load without the classifier chain (hstack#5666).
ORIGINALS_OPENER_PREFIX = "<!-- hstack-deferral-originals"
#: The largest tracker body (or theme scope), in UTF-8 bytes, the review reader seals (``cap`` in
#: agent-review.sh); defined here for the same reason, and re-exported by the manifest module.
BODY_BYTE_LIMIT = 16000


class ThemeSectionError(ValueError):
    """A theme tracker shape that cannot be read or written; the message names the object."""


@dataclass(frozen=True)
class Section:
    """One parent's section: the comment's text, its parent PR, its Source SHA and its position."""

    parent: int
    source_sha: str
    body: str
    index: int


def theme_title(theme: str) -> str:
    """The exact title of ``theme``'s tracker; a malformed theme name is refused."""
    if re.fullmatch(THEME_NAME_PATTERN, theme) is None:
        raise ThemeSectionError(f"theme name {theme!r} must match {THEME_NAME_PATTERN}")
    return THEME_TITLE_PREFIX + theme


def is_theme_tracker(title: str, body: str) -> bool:
    """True for a theme tracker (by its title or its body marker); a legacy per-parent one is False."""
    return tracker_theme(title, body) is not None


def tracker_theme(title: str, body: str) -> str | None:
    """The theme a tracker belongs to, by its title, else its body's ``**Theme:**`` marker; ``None`` for a
    per-parent tracker."""
    found = THEME_TITLE_RE.match(title or "") or _THEME_MARKER_RE.search(body or "")
    return found.group(1) if found is not None else None


def open_titled_numbers(run_gh: Callable[[list[str]], str], *, repo: str, title: str) -> list[int]:
    """Every OPEN ``deferred-medium`` issue of *repo* titled exactly *title*, oldest first.

    Listed through the REST issues endpoint, every page, never the search API: its index lags, and on hstack
    2026-12-02 a deferral filed #5721 ~2.5 min after #5720 because a search hid the open #5720. An empty or
    unparseable answer is a :class:`ThemeSectionError`: "could not list" never reads as "no tracker", which files
    a duplicate."""
    where = f"the REST listing of open {TRACKER_LABEL} issues of {repo}"
    raw = run_gh(["api", f"repos/{repo}/issues?labels={TRACKER_LABEL}&state=open&per_page=100", "--paginate"])
    numbers = [_listed_number(row, title, where) for page in _json_pages(raw, where) for row in page]
    return sorted(number for number in numbers if number is not None)


def _json_pages(raw: str, where: str) -> list[list[object]]:
    """``gh api --paginate``'s answer: one JSON array per page, concatenated; nothing printed is refused."""
    text, at = raw.strip(), 0
    pages: list[list[object]] = []
    if not text:
        raise ThemeSectionError(f"{where} printed nothing (an unanswered query is not an empty listing)")
    while at < len(text):
        try:
            page, at = json.JSONDecoder().raw_decode(text, at)
        except json.JSONDecodeError as exc:
            raise ThemeSectionError(f"{where} is not JSON at offset {at}: {exc}") from exc
        if not isinstance(page, list):
            raise ThemeSectionError(f"{where} returned a page that is not a JSON array: {page!r:.160}")
        pages.append(page)
        while at < len(text) and text[at].isspace():
            at += 1
    return pages


def _listed_number(row: object, title: str, where: str) -> int | None:
    """A listed row's number when it is an OPEN issue (never a pull request) titled exactly *title*."""
    number = row.get("number") if isinstance(row, dict) else None
    if not isinstance(row, dict) or isinstance(number, bool) or not isinstance(number, int):
        raise ThemeSectionError(f"{where} returned a row with no integer number: {row!r:.160}")
    if not isinstance(row.get("title"), str) or row.get("state") != "open":
        raise ThemeSectionError(f"{where} returned #{number} with no title or not open: {row!r:.160}")
    return number if row["title"] == title and "pull_request" not in row else None


def render_header(theme: str) -> str:
    """The tracker body: the theme marker and how the tracker works. Written once, at filing."""
    theme_title(theme)
    return (
        f"**Theme:** `{theme}`\n\n"
        "Deferred MEDIUM findings of this theme, one section per parent PR. Each section is a comment "
        "whose first line is `## Parent #<pr>`, carrying `owner:`, `**Source SHA:**` and the findings "
        "verbatim. This tracker takes new sections while its open sections stay within 16,000 bytes; past "
        "that, the next deferral of this theme opens a new tracker (a section over that alone is a tracker of "
        "its own). This issue closes when the follow-up that names it with `Fixes #N` merges, and is never "
        "reopened, so a follow-up uses `Fixes #N` only when it covers every open section; only that "
        "follow-up posts `**Sealed by:** #<pr>` (sections after the first seal do not count, and the next "
        "deferral of this theme opens a new tracker). A partial fix uses `Refs #N` and a `Partial:` line, "
        "never seals, and its merge ticks only the sections it fixed.\n"
    )


def render_section(*, parent: int, owner: str, source_sha: str, medium_lines: Sequence[str]) -> str:
    """One parent's section comment; refuses any input that would make it unreadable or ambiguous."""
    if parent <= 0:
        raise ThemeSectionError(f"parent PR number must be positive, got {parent}")
    if not owner.strip() or "\n" in owner:
        raise ThemeSectionError(f"section for parent #{parent}: owner must be one non-empty line, got {owner!r}")
    if re.fullmatch(r"[0-9a-f]{7,40}", source_sha) is None:
        raise ThemeSectionError(f"section for parent #{parent}: Source SHA {source_sha!r} is not 7-40 lowercase hex")
    if not medium_lines:
        raise ThemeSectionError(f"section for parent #{parent}: no MEDIUM finding lines to record")
    for line in medium_lines:
        if SECTION_HEADING_RE.match(line.strip()) or SEAL_RE.match(line.strip()):
            raise ThemeSectionError(
                f"section for parent #{parent}: finding line {line!r} would read as a section heading or seal"
            )
    findings = "\n".join(medium_lines)
    return f"## Parent #{parent}\n\nowner: {owner}\n**Source SHA:** `{source_sha}`\n\n{findings}\n"


def _first_line(text: str) -> str:
    return (text or "").lstrip("\n").split("\n", 1)[0].strip()


def counted_sections(comment_bodies: Sequence[str], void: Iterable[int] = ()) -> tuple[list[Section], int | None]:
    """The sections before the first seal, oldest first, and the sealing PR (``None`` when unsealed).

    ``comment_bodies`` is the tracker's comment stream in posting order. A comment whose first line is
    a section heading but carries no parseable Source SHA is refused: a section the gate cannot match
    must never be read as absent. A seal by a PR in *void* (a partial's, ``_theme_inventory_scope.void_seals``,
    hstack#5756) is no seal: it is skipped and the stream reads on.
    """
    sections: list[Section] = []
    voided = frozenset(void)
    for index, text in enumerate(comment_bodies):
        first = _first_line(text)
        seal = SEAL_RE.match(first)
        if seal is not None and int(seal.group(1)) not in voided:
            return sections, int(seal.group(1))
        if seal is not None:
            continue
        heading = SECTION_HEADING_RE.match(first)
        if heading is None:
            continue
        sha = _SOURCE_SHA_RE.search(text)
        if sha is None:
            raise ThemeSectionError(
                f"section comment {index} for parent #{heading.group(1)} carries no **Source SHA:** line"
            )
        sections.append(Section(int(heading.group(1)), sha.group(1).lower(), text, index))
    return sections, None


def ordered_comment_bodies(comments: Sequence[Mapping[str, object]]) -> list[str]:
    """``gh issue view --json comments`` rows in posting order (``createdAt``, stable), as bodies."""
    for position, row in enumerate(comments):
        if not isinstance(row, Mapping):
            raise ThemeSectionError(f"comment {position} is {type(row).__name__}, not a comment object")
    rows = sorted(enumerate(comments), key=lambda pair: (str(pair[1].get("createdAt") or ""), pair[0]))
    return [str(row.get("body") or "") for _position, row in rows]


#: The repository permissions (GitHub's collaborator ``permission``) that may write a section or a seal.
WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write"})
#: How the GitHub Actions app signs what a workflow's ``GITHUB_TOKEN`` posts (GraphQL, REST, ``gh pr list``). The
#: collaborators API answers 404 "not a user" for it, yet only a repository writer can make a workflow run with
#: ``issues: write`` (a fork's token is read-only), so :func:`repo_permission` answers it ``write``. The Medium
#: Defer Watchdog posts recovered sections and its done ticks under it.
ACTIONS_BOT_LOGINS = frozenset({"github-actions", "github-actions[bot]", "app/github-actions"})
#: A GitHub login, or an enterprise managed user's ``<name>_<shortcode>`` (hstack#5483): the lookup, never the
#: name, decides the permission.
_LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*(?:_[A-Za-z0-9]+)?")


def repo_permission(repo: str) -> Callable[[str], str]:
    """THE one permission lookup: *repo*'s reader ``login`` -> GitHub's collaborator ``permission``, each asked once.

    The Actions bot (:data:`ACTIONS_BOT_LOGINS`) is ``write`` without a call. Any other login that is not one, or a
    failed ``gh api`` read, is a :class:`ThemeSectionError` naming the author and the repository: never read as
    "no permission", which would hide a broken lookup behind a refusal.
    """
    seen: dict[str, str] = {login: "write" for login in ACTIONS_BOT_LOGINS}

    def permission(login: str) -> str:
        if login not in seen:
            if _LOGIN_RE.fullmatch(login) is None:
                raise ThemeSectionError(
                    f"author {login!r} is not a GitHub login, so its permission on {repo} is unknown"
                )
            cmd = ["gh", "api", f"repos/{repo}/collaborators/{login}/permission", "--jq", ".permission"]
            try:
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ThemeSectionError(f"cannot read {login!r}'s permission on {repo}: {exc}") from exc
            if result.returncode != 0:
                raise ThemeSectionError(f"cannot read {login!r}'s permission on {repo} (rc={result.returncode}): "
                                        f"{result.stderr.strip()}")
            seen[login] = result.stdout.strip()
        return seen[login]

    return permission


def _check_writer(position: int, row: Mapping[str, object], permission_for: Callable[[str], str]) -> None:
    """Refuse comment *position*, a section or a seal, unless its author may write to the tracker's repository."""
    author = row.get("author")
    login = author.get("login") if isinstance(author, Mapping) else None
    try:
        permission = permission_for(login) if isinstance(login, str) and login else "no author login"
    except (OSError, subprocess.TimeoutExpired) as exc:
        # A lookup that cannot answer refuses NAMING the comment and author (hstack#5487), never a traceback and
        # never a permission value.
        raise ThemeSectionError(f"comment {position}, a section or seal by {login!r}: its permission lookup "
                                f"failed: {exc}") from exc
    if permission not in WRITE_PERMISSIONS:
        raise ThemeSectionError(f"comment {position}, a section or seal by {login!r}, has permission {permission!r}")


def writer_checked_bodies(
    comments: Sequence[Mapping[str, object]], permission_for: Callable[[str], str], void: Iterable[int] = ()
) -> list[str]:
    """``gh issue view --json comments`` rows in posting order, as bodies, once every section and seal up to the
    first seal is by an author *permission_for* reads as a writer (write, maintain or admin on the repository).

    THE one writer check of a theme tracker: the merge gate, the append path and both follow-up readers read
    sections and seals only through it, so a comment anyone can post or edit never adds, replaces or drops a
    section. A row with no string body or no ``createdAt`` is refused (its text or order is unknown); what
    follows the first verified seal never counts, so it is never judged. A *void* seal (:func:`counted_sections`)
    is read past, never as the first seal.
    """
    for position, row in enumerate(comments):
        if not isinstance(row, Mapping) or not isinstance(row.get("body"), str) or not row.get("createdAt"):
            raise ThemeSectionError(
                f"comment {position} has no string body or no createdAt: its text or order is unknown"
            )
    ordered = sorted(enumerate(comments), key=lambda pair: (str(pair[1]["createdAt"]), pair[0]))
    for position, row in ordered:
        sections, seal = counted_sections([str(row["body"])], void)
        if sections or seal is not None:
            _check_writer(position, row, permission_for)
        if seal is not None:
            break
    return [str(row["body"]) for _position, row in ordered]


def _sha_matches(a: str, b: str) -> bool:
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


def parent_section(comment_bodies: Sequence[str], *, parent: int, source_sha: str, tracker: int) -> Section:
    """The parent's OWN counted section whose Source SHA is ``source_sha``; refuses naming what it found."""
    sections, sealed_by = counted_sections(comment_bodies)
    own = [section for section in sections if section.parent == parent]
    matching = [section for section in own if _sha_matches(section.source_sha, source_sha.lower())]
    if matching:
        return matching[-1]
    found = ", ".join(f"#{s.parent}@{s.source_sha[:8]}" for s in sections) or "none"
    sealed = f"; sealed by #{sealed_by}, later sections do not count" if sealed_by is not None else ""
    own_shas = ", ".join(s.source_sha[:8] for s in own) or "none"
    raise ThemeSectionError(
        f"theme tracker #{tracker} has no counted section for parent #{parent} with Source SHA "
        f"{source_sha[:12] or 'MISSING'} (this parent's sections: {own_shas}; all counted sections: {found}{sealed})"
    )


# The seal order (OPERATOR RULING 2026-12-01, hstack#5572; N open trackers per theme since the 16 KB cap, OPERATOR
# RULING 2026-12-13, DECIDED c7666382663), read by the pickup's seal, the close check
# and the append path alike.


def closing_prs(row: Mapping[str, object], where: str) -> frozenset[int]:
    """The PRs GitHub links as closing an issue (``closedByPullRequestsReferences``); unreadable is refused."""
    refs = row.get("closedByPullRequestsReferences")
    if not isinstance(refs, list):
        raise ThemeSectionError(f"{where}: closedByPullRequestsReferences is {refs!r:.160}, not a list")
    numbers = [ref.get("number") if isinstance(ref, Mapping) else None for ref in refs]
    if not all(isinstance(n, int) and not isinstance(n, bool) for n in numbers):
        raise ThemeSectionError(f"{where}: unreadable closedByPullRequestsReferences {refs!r:.160}")
    return frozenset(n for n in numbers if isinstance(n, int))


def tracker_sealers(
    run_gh: Callable[[list[str]], str], *, repo: str, number: int, permission_for: Callable[[str], str],
    void_of: Callable[[int, Sequence[Mapping[str, object]]], frozenset[int]],  # _theme_inventory_scope.void_reader
) -> frozenset[int]:
    """The PRs sealing tracker ``repo#number``: its writer-checked ``**Sealed by:**``, else its closing PRs. A
    partial's seal is void (hstack#5756), so it holds no successor (``older_sealed``, ``link_seals``)."""
    where = f"theme tracker {repo}#{number}"
    row = _json_object(run_gh(["issue", "view", str(number), "--repo", repo, "--json", "comments"]), where)
    comments = row.get("comments")
    if not isinstance(comments, list):
        raise ThemeSectionError(f"{where}: `gh issue view` returned no comment list: {str(row)[:160]!r}")
    sealed_by = counted_sections(writer_checked_bodies(comments, permission_for))[1]
    if sealed_by is not None:
        void = void_of(number, comments)
        sealed_by = counted_sections(writer_checked_bodies(comments, permission_for, void), void)[1]
    return frozenset({sealed_by}) if sealed_by is not None else _closing_links(run_gh, repo=repo, number=number)


def _closing_links(run_gh: Callable[[list[str]], str], *, repo: str, number: int) -> frozenset[int]:
    """Issue ``repo#number``'s closing PRs, read through GraphQL (``gh issue view --json`` on the CI runners' gh
    does not know the field, hstack#5728, hstack#6193); unreadable or truncated is refused."""
    scripts_dir = os.path.dirname(os.path.abspath(__file__))  # the merge gate loads this file by path
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from _closing_refs_graphql import ClosingRefsError, closing_refs

    try:
        refs = closing_refs(run_gh, repo=repo, number=number)
    except ClosingRefsError as exc:
        raise ThemeSectionError(str(exc)) from exc
    return closing_prs({"closedByPullRequestsReferences": refs}, f"the closing links of {repo}#{number}")


def _json_object(raw: str, where: str) -> dict[str, object]:
    """``gh``'s JSON object answer; anything else is refused naming *where*."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ThemeSectionError(f"{where}: unreadable `gh` answer: {raw[:160]!r}") from exc
    if not isinstance(parsed, dict):
        raise ThemeSectionError(f"{where}: `gh` answered no JSON object: {raw[:160]!r}")
    return parsed


def older_sealed(
    run_gh: Callable[[list[str]], str], *, repo: str, title: str, tracker: int, permission_for: Callable[[str], str],
    void_of: Callable[[int, Sequence[Mapping[str, object]]], frozenset[int]],  # _theme_inventory_scope.void_reader
) -> dict[int, frozenset[int]]:
    """The OPEN trackers titled *title* older than *tracker* (REST listing), each with the PRs sealing it."""
    older = [n for n in open_titled_numbers(run_gh, repo=repo, title=title) if n < tracker]
    sealers = {n: tracker_sealers(run_gh, repo=repo, number=n, permission_for=permission_for, void_of=void_of)
               for n in older}
    return {n: prs for n, prs in sealers.items() if prs}


def successor_holders(older: Mapping[int, frozenset[int]]) -> dict[int, frozenset[int]]:
    """THE rule: the older sealed trackers (:func:`older_sealed`) every seal or closing link on the newer tracker must
    wait for, whichever PR asks, a PR sealing the older tracker too included (DECIDED on hstack#5728, option 1,
    comment 7360652028), so seals and closes land oldest first. The 16 KB cap lets a theme hold N open trackers
    (OPERATOR RULING 2026-12-13, DECIDED c7666382663); only this order stays."""
    return {n: prs for n, prs in older.items() if prs}


def link_seals(older: Mapping[int, frozenset[int]], links: frozenset[int]) -> bool:
    """Whether a tracker's closing links seal it: only where the rule holds nothing; a held link the close check
    refuses, so the tracker keeps taking sections while it has room under the 16 KB cap."""
    return bool(links) and not successor_holders(older)
