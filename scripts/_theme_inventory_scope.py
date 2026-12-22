"""What of a THEME tracker a follow-up's originals grading is bound to.

Safeguard 1 (hstack#4702) binds a follow-up's ``### Deferred originals`` grades to the digest of the
trackers they graded (``_own_pr_review_state_followup.inventory_digest``). A per-parent tracker is
hashed whole: it holds one parent's findings. A THEME tracker (``Deferred MEDIUM findings, theme
<theme>``) collects one section per parent, appended by every builder that defers into the theme, so
hashing it whole made every in-flight follow-up of the theme read ``originals_stale`` the moment ANOTHER
parent deferred into it (QTP #23399 and #23402, 2026-12-01: each needed a manual rerun of its review).

So a theme tracker's digest material is :func:`theme_scope`: the tracker's counted sections the
follow-up's grading depends on, in one deterministic encoding, never the whole tracker:

* the sections of the parents its PR body's ``Sections: #<parent>, ...`` line names
  (``_deferral_theme_close.declared_sections``, the one grammar the merge gate reads), wherever they sit;
* with no ``Sections:`` line, the sections that existed when the review sealed: the reviewer hashes every
  counted section it sealed, and the classifier reads that count back from the verdict's own graded
  identifiers (``<tracker>.<section>.<k>``; every counted section holds at least one original).

What still goes stale: an edit to a scoped section's originals or Source SHA, a new section for a NAMED
parent, a seal posted before a scoped section (it stops counting), and an edit to the ``Sections:`` line.
``agent-review.sh`` (its render step, imported from its trusted script directory) and
``_own_pr_review_state_chain.record_inventory`` both call :func:`theme_scope`, so the two digests agree.

Importing this module loads no ``_own_pr_review_state_*`` module (hstack#5666): a consumer's originals writer that
needs only the grammar (``pr_body_sections``, ``partial_tracker_numbers``) does not pull the classifier chain in.
The functions that parse a tracker's manifest or scan a verdict import it when they run.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, FrozenSet, Tuple, TypedDict  # noqa: UP035 -- Folded is evaluated at import (3.8)

from _deferral_theme_close import (
    REFS_RE,
    body_prose,
    declared_sections,
    has_sections_line,
    titled_partial_declared,
    unfenced_lines,
)
from _deferral_theme_fold_lines import folded_sections
from _deferral_theme_sections import BODY_BYTE_LIMIT as BODY_BYTE_LIMIT  # public: the cap theme_scope binds
from _deferral_theme_sections import Section, ThemeSectionError, counted_sections

if TYPE_CHECKING:
    from _own_pr_review_state_manifest import Original

#: The first line of every scoped encoding, so a scope never hashes like a whole tracker body.
SCOPE_MARKER = "hstack-theme-inventory-scope v2"
#: One counted-section row of ``_own_pr_review_state_manifest.theme_tracker_body`` (the same shape as its
#: ``_THEME_ROW_RE``; ``tests/test_theme_followup_digest_scope.py`` pins them equal). A section whose originals
#: cannot be read carries :data:`UNREADABLE_MARK` and the reason (:func:`section_rows`), group 4.
SECTION_ROW_RE = re.compile(
    r"^- section ([1-9][0-9]*): parent #([1-9][0-9]*), Source SHA `([0-9a-f]{7,40})`(?: UNREADABLE: (\S.*))?$")
#: What follows an unreadable section's row (:func:`section_rows`), then its reason on the same line.
UNREADABLE_MARK = " UNREADABLE: "
#: A graded original's identifier in a verdict: ``<owner>/<repo>#<n>.<section>.<k>``.
_GRADED_ID_RE = re.compile(r"^(.+#[0-9]+)\.([1-9][0-9]*)\.[1-9][0-9]*$")
#: ``(parent, Source SHA)`` of the sections a docs-ledger PR's fold lines move off one tracker.
Folded = FrozenSet[Tuple[int, str]]  # noqa: UP006 -- the review runner may run Python 3.8 (hstack#5520)
#: The opening of a partial theme follow-up's declaration, ``Partially addresses #N (tracker stays open: <what
#: remains>)``: the remainder is part of the form, so a bare ``Partially addresses #N`` declares nothing
#: (hstack#5641), and so does an unfinished one (:func:`_declared_partials`, hstack#5642).
_PARTIALLY_ADDRESSES_RE = re.compile(r"\bpartially\s+addresses\s+#(\d+)\s*\(\s*tracker\s+stays\s+open\s*:", re.I)


def pr_body_sections(pr_body: object) -> frozenset[int] | None:
    """The parents a follow-up's PR body PROSE names on its ``Sections:`` line; ``None`` when it names none.

    ``_deferral_theme_close.declared_sections`` itself, the grammar the close check and the watchdog tick by, which
    reads the prose only (outside fences and blockquotes): the parents graded and the parents ticked are one set
    (#5647 rounds 1 and 2). A malformed line is a ``ThemeSectionError`` (a ``ValueError``), never read as absent."""
    return declared_sections(pr_body if isinstance(pr_body, str) else "")


def pr_body_folded(pr_body: object, tracker: int) -> Folded:
    """The sections of theme tracker *tracker* a docs-ledger PR body's PROSE folds away (its fold lines,
    ``_deferral_theme_fold_lines``): the grader and the classifier both leave them out of that tracker's scope."""
    return folded_sections(body_prose(pr_body if isinstance(pr_body, str) else ""), tracker)


def _declared_partials(prose: str) -> set[int]:
    """Each ``Partially addresses #N (tracker stays open: <remainder>)`` of *prose* whose parenthesis CLOSES, counted
    with its nesting (an inner ``(CI)`` closes nothing), around a non-blank remainder (hstack#5642, #5647 round 1)."""
    found: set[int] = set()
    for match in _PARTIALLY_ADDRESSES_RE.finditer(prose):
        depth, end = 1, match.end()
        while depth and end < len(prose):
            depth += {"(": 1, ")": -1}.get(prose[end], 0)
            end += 1
        if depth == 0 and prose[match.end(): end - 1].strip():
            found.add(int(match.group(1)))
    return found


def declared_partials(pr_body: object) -> list[int]:
    """The trackers a body's PROSE declares partial with ``Partially addresses #N (tracker stays open: <remainder>)``.

    That form carries its own remainder, so the close gate (``check_followup_closes_tracker``) takes it as a
    declared partial, like ``Refs #N`` plus a ``Partial:`` line (QTP #23443, 2026-12-02)."""
    return sorted(_declared_partials(body_prose(pr_body if isinstance(pr_body, str) else "")))


def partial_tracker_numbers(pr_body: object) -> list[int]:
    """THE grammar of a theme PARTIAL (hstack#5641): the trackers its body's PROSE names without closing them.

    The prose (outside fences and blockquotes) must carry a ``Sections: #<parent>, ...`` line; then each
    ``Refs #<n>`` and each ``Partially addresses #<n> (tracker stays open: ...)`` counts, in the PR's own
    repository. Without a ``Sections:`` line nothing counts. The classifier
    (``_own_pr_review_state_chain.partial_theme_candidates``) and the reviewer (``agent-review.sh``
    ``followup_tracker_refs``) both call this one function, so they never read different trackers (QTP #23402,
    2026-12-02: the classifier hashed none while the review graded one). Each side keeps one only when its title
    is a THEME tracker's."""
    prose = body_prose(pr_body if isinstance(pr_body, str) else "")
    if not has_sections_line(prose):
        return []
    return sorted({int(n) for n in REFS_RE.findall(prose)} | _declared_partials(prose))


#: A sealer PR's body and the issues GitHub links it as closing, in one GraphQL read (``gh pr view --json`` on the
#: CI runners' gh does not know every field, as for ``_deferral_theme_sections._CLOSING_QUERY``).
_SEALER_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest("
                 "number:$number){body closingIssuesReferences(first:100){totalCount nodes{number}}}}}")


def seal_is_void(sealer_body: object, closes: Iterable[int], tracker: int) -> bool:
    """Is a ``**Sealed by:** #<pr>`` on theme tracker *tracker* VOID? OPERATOR RULING 2026-12-01 (hstack#5572,
    #5594, #5669: "a partial follow-up never seals it"), applied to the seals posted before that rule (hstack#5756).

    Void when the sealer's body declares *tracker* a partial by the close check's own grammar, prose only (fences
    and blockquotes excluded): :func:`partial_tracker_numbers`, or ``Refs #<tracker>`` plus a ``Partial:`` line
    (``_deferral_theme_close.titled_partial_declared``); and GitHub does not link the sealer as closing *tracker*
    (*closes*): a closer that also writes ``Refs`` still seals."""
    body = sealer_body if isinstance(sealer_body, str) else ""
    partial = tracker in partial_tracker_numbers(body) or titled_partial_declared(tracker, body)
    return partial and tracker not in set(closes)


def void_seals(
    run_gh: Callable[[list[str]], str], *, repo: str, tracker: int, comments: Sequence[object]
) -> frozenset[int]:
    """The sealer PRs of theme tracker ``repo#tracker`` whose seal is void (:func:`seal_is_void`), read from every
    ``**Sealed by:**`` comment of its comment rows; no seal comment makes no ``gh`` call. An unreadable sealer is
    refused (``ThemeSectionError``), never read as void or as a seal. Callers run the writer check first and call
    this only once it found a seal, so a read-only author's seal is refused before any sealer is read."""
    sealers = {seal for row in comments if isinstance(row, Mapping)
               for seal in [counted_sections([str(row.get("body") or "")])[1]] if seal is not None}
    return frozenset(n for n in sorted(sealers) if _sealer_void(run_gh, repo=repo, tracker=tracker, sealer=n))


def void_reader(run_gh: Callable[[list[str]], str], repo: str) -> Callable[[int, Sequence[object]], frozenset[int]]:
    """:func:`void_seals` over *repo*, as ``_deferral_theme_sections.older_sealed`` takes it (``void_of``)."""
    return lambda tracker, comments: void_seals(run_gh, repo=repo, tracker=tracker, comments=comments)


def _sealer_void(run_gh: Callable[[list[str]], str], *, repo: str, tracker: int, sealer: int) -> bool:
    """:func:`seal_is_void` of PR ``repo#sealer``, read through :data:`_SEALER_QUERY`."""
    where, (owner, name) = f"sealer PR {repo}#{sealer} of theme tracker #{tracker}", repo.split("/", 1)
    raw = run_gh(["api", "graphql", "-f", f"query={_SEALER_QUERY}", "-F", f"owner={owner}", "-F", f"name={name}",
                  "-F", f"number={sealer}"])
    try:
        node: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ThemeSectionError(f"{where}: unreadable `gh` answer {raw[:160]!r}") from exc
    for key in ("data", "repository", "pullRequest"):
        node = node.get(key) if isinstance(node, dict) else None
    refs = node.get("closingIssuesReferences") if isinstance(node, dict) else None
    nodes = refs.get("nodes") if isinstance(refs, dict) else None
    body = node.get("body") if isinstance(node, dict) else None
    if not isinstance(body, str) or not isinstance(nodes, list) or refs.get("totalCount") != len(nodes):
        raise ThemeSectionError(f"{where}: no PR body or an unreadable or truncated closing list {raw[:160]!r}")
    closes = [n.get("number") for n in nodes if isinstance(n, dict)]
    if len(closes) != len(nodes) or not all(isinstance(n, int) for n in closes):
        raise ThemeSectionError(f"{where}: unreadable closingIssuesReferences {raw[:160]!r}")
    return seal_is_void(body, [n for n in closes if isinstance(n, int)], tracker)


def tracker_material(body: str, *, theme: bool, parents: frozenset[int] | None, upto: int | None = None,
                     folded: Folded = frozenset()) -> str:
    """THE text a follow-up's grading binds for one manifest tracker: the one function every digest writer and
    reader calls (``agent-review.sh``, ``_own_pr_review_state_chain``, and a consumer's own writer).

    *body* is the tracker as ``_own_pr_review_state_chain`` reads it: a per-parent tracker's issue body (returned
    whole), or a theme tracker's ``void_checked_theme_body``, whose comment rule is explicit: only ``## Parent #<pr>``
    section comments count, each by an author with write, maintain or admin permission, up to the first
    ``**Sealed by:**`` comment that is not void (:func:`seal_is_void`); cross-links, ``**Sections done by:**`` ticks, discussion and anything after the
    first seal never count. Of those, :func:`theme_scope` keeps the sections *parents* names (else ``1..upto``),
    less the sections a docs-ledger PR folds away (*folded*, ``_deferral_theme_fold_lines.folded_sections``).
    """
    return theme_scope(body, parents, upto, folded) if theme else body


def section_rows(
    sections: Sequence[Section], read: Callable[[Section, int], list[Original]], *, lenient: bool
) -> tuple[list[str], list[Original]]:
    """The rows and originals of a theme tracker body (``theme_tracker_body``), each section read by *read*.

    Strict (the writer proving the one section it posts): a section *read* refuses raises. *lenient* (every reader
    of a whole tracker): it is kept as a row marked :data:`UNREADABLE_MARK` with its reason and no originals, so it
    blocks only a follow-up whose scope holds it (:func:`scoped_sections`), never one that leaves its parent off its
    ``Sections:`` line (QTP #24125: section 3 of #23136 blocked a partial that did not name it). When no section
    reads at all, the first refusal is raised: a tracker with no original to grade is never read as empty."""
    rows: list[str] = []
    originals: list[Original] = []
    refused: list[ValueError] = []
    for n, section in enumerate(sections, 1):
        row = f"- section {n}: parent #{section.parent}, Source SHA `{section.source_sha}`"
        try:
            originals.extend(read(section, n))
        except ValueError as exc:  # ManifestError is one
            if not lenient:
                raise
            refused.append(exc)
            row += UNREADABLE_MARK + " ".join(str(exc).split())
            print(f"theme tracker: section {n} (parent #{section.parent}, Source SHA {section.source_sha[:12]}) "
                  f"cannot be read and contributes no originals: {exc}", file=sys.stderr)
        rows.append(row)
    if refused and not originals:
        raise refused[0]
    return rows, originals


class ScopedSection(TypedDict):
    """One counted section a theme scope keeps: its tracker-wide ordinal, parent, Source SHA and originals."""

    section: int
    parent: int
    source_sha: str
    originals: list[Original]


def scoped_sections(
    body: str, parents: frozenset[int] | None, upto: int | None = None, folded: Folded = frozenset()
) -> list[ScopedSection]:
    """The counted sections of a theme tracker *body* (``theme_tracker_body``) a follow-up's grading covers.

    *parents* set: the sections of those parents. ``None``: the sections ``1..upto`` (every counted section when
    *upto* is ``None``). Ordinals stay tracker-wide, so an original keeps its ``<section>.<k>`` identifier. A section
    *folded* names by ``(parent, exact Source SHA)`` was moved to another theme tracker by the PR's fold lines and
    is left out: it is graded there, never on the ledger PR (hstack#5594). An altered SHA leaves it in scope. A kept
    section marked unreadable (:func:`section_rows`) is a ``ManifestError`` naming it; one left out blocks nothing."""
    from _own_pr_review_state_manifest import THEME_BODY_HEADING, ManifestError, parse_manifest  # the chain

    if not body.startswith(THEME_BODY_HEADING):
        raise ValueError(f"not a theme tracker body (no {THEME_BODY_HEADING!r} heading): {body[:80]!r}")
    rows = [(int(m[1]), int(m[2]), m[3], m[4]) for m in map(SECTION_ROW_RE.match, body.splitlines()) if m]
    originals = parse_manifest(body) or []
    kept = [row for row in rows if (row[1] in parents if parents is not None else upto is None or row[0] <= upto)
            and (row[1], row[2]) not in folded]
    for n, parent, _sha, why in kept:
        if why:
            how = "names on its `Sections:` line" if parents is not None else "covers (it has no `Sections:` line)"
            raise ManifestError(f"section {n} (parent #{parent}), which this follow-up {how}, cannot be read: {why}")
    return [
        ScopedSection(section=n, parent=parent, source_sha=sha,
                      originals=[o for o in originals if o["id"].split(".", 1)[0] == str(n)])
        for n, parent, sha, _why in kept
    ]


def scoped_originals(
    body: str, parents: frozenset[int] | None, upto: int | None = None, folded: Folded = frozenset()
) -> list[Original]:
    """The originals the reviewer numbers and grades for a theme tracker: exactly those of :func:`scoped_sections`
    (hstack#5644: grading another parent's section would hand this follow-up that parent's UNRESOLVED HIGH)."""
    return [o for section in scoped_sections(body, parents, upto, folded) for o in section["originals"]]


def theme_scope(
    body: str, parents: frozenset[int] | None, upto: int | None = None, folded: Folded = frozenset()
) -> str:
    """The digest material of a theme tracker *body*: the declaration that chose the scope (the sorted named
    parents, or ``null`` for the implicit scope, so editing or removing the ``Sections:`` line invalidates the
    verdict: hstack#5644) and :func:`scoped_sections`, as canonical JSON.

    The review size limit binds THIS material, never the whole tracker (hstack#5669): a tracker filed before the
    16 KB cap (2026-12-13) may be past the limit, so a follow-up naming one small section of a 58 KB tracker reviews
    normally, and one whose own
    sections exceed :data:`BODY_BYTE_LIMIT` is a :class:`ManifestError` naming them (the classifier and the
    reviewer's render both call this)."""
    from _own_pr_review_state_manifest import ManifestError  # the chain, only when hashing

    sections = scoped_sections(body, parents, upto, folded)
    scope: dict[str, object] = {"parents": sorted(parents) if parents is not None else None, "sections": sections}
    if folded:  # only then: an unfolded scope keeps the digest every earlier verdict was bound to
        scope["folded"] = sorted([parent, sha] for parent, sha in folded)
    material = SCOPE_MARKER + "\n" + json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    size = len(material.encode("utf-8"))
    if size > BODY_BYTE_LIMIT:
        named = ", ".join(f"#{s['parent']}" for s in sections) or "none"
        how = "names" if parents is not None else "covers (no `Sections:` line, so every counted section)"
        raise ManifestError(f"the theme sections this follow-up {how}, {named}, are {size} bytes, over the "
                            f"{BODY_BYTE_LIMIT}-byte review limit; name fewer sections on its `Sections:` line")
    return material


def verdict_sealed_counts(verdict: str) -> dict[str, int]:
    """:func:`sealed_section_counts` of the identifiers a verdict's ``### Deferred originals`` section grades,
    read by the one verdict scanner (``_own_pr_review_state_followup._SectionScan``): the classifier and the
    reviewer's verdict-reuse probe both bound an implicit scope by it (hstack#5644)."""
    from _own_pr_review_state_followup import _SectionScan  # the classifier's scanner, only when scanning

    scan = _SectionScan()
    for line in unfenced_lines(verdict):
        scan.feed(line)
    return sealed_section_counts(scan.ids)


def sealed_section_counts(graded_ids: Iterable[str]) -> dict[str, int]:
    """Per tracker identity, the highest section ordinal a verdict graded: the sections the review sealed."""
    counts: dict[str, int] = {}
    for ident in graded_ids:
        found = _GRADED_ID_RE.match(ident)
        if found is not None:
            counts[found.group(1)] = max(counts.get(found.group(1), 0), int(found.group(2)))
    return counts
