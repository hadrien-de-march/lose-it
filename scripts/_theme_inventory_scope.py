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

import hashlib
import json
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, FrozenSet, Tuple, TypedDict  # noqa: UP035 -- aliases run at import (3.8)

from _deferral_theme_close import (
    REFS_RE,
    body_prose,
    declared_sections,
    has_sections_line,
    titled_partial_declared,
    unfenced_lines,
)
from _deferral_theme_fold_lines import FoldLine, findings_of, fold_lines, folded_sections
from _deferral_theme_sections import BODY_BYTE_LIMIT as BODY_BYTE_LIMIT  # public: the cap theme_scope binds
from _deferral_theme_sections import Section, ThemeSectionError, counted_sections, local_closes, writer_checked_bodies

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
#: A readable section's findings as the fold writer and the close check compare them, hashed (:func:`section_rows`).
_FINDINGS_ROW_RE = re.compile(r"^- findings ([1-9][0-9]*): sha256 ([0-9a-f]{64})$")
#: A graded original's identifier in a verdict: ``<owner>/<repo>#<n>.<section>.<k>``.
_GRADED_ID_RE = re.compile(r"^(.+#[0-9]+)\.([1-9][0-9]*)\.[1-9][0-9]*$")
#: ``(parent, Source SHA)`` of the sections a docs-ledger PR's fold lines move off one tracker.
Folded = FrozenSet[Tuple[int, str]]  # noqa: UP006 -- the review runner may run Python 3.8 (hstack#5520)
#: The opening of a partial theme follow-up's ``Partially addresses #N (stays open: <what remains>)``, as own-pr.md
#: writes it, or ``(tracker stays open: ...)``; without a whole remainder it declares nothing (hstack#5641, #5642).
_PARTIALLY_ADDRESSES_RE = re.compile(r"\bpartially\s+addresses\s+#(\d+)\s*\(\s*(?:tracker\s+)?stays\s+open\s*:", re.I)


def pr_body_sections(pr_body: object) -> frozenset[int] | None:
    """The parents a follow-up's PR body PROSE names on its ``Sections:`` line; ``None`` when it names none.

    ``_deferral_theme_close.declared_sections`` itself, the grammar the close check and the watchdog tick by, which
    reads the prose only (outside fences and blockquotes): the parents graded and the parents ticked are one set
    (#5647 rounds 1 and 2). A malformed line is a ``ThemeSectionError`` (a ``ValueError``), never read as absent."""
    return declared_sections(pr_body if isinstance(pr_body, str) else "")


def pr_body_folded(pr_body: object, tracker: int) -> Folded:
    """The sections of theme tracker *tracker* a docs-ledger PR body's PROSE CLAIMS to fold away (its fold lines,
    ``_deferral_theme_fold_lines``), unverified. Every canonical reader scopes by :func:`verified_folded`; this stays
    for a consumer's own originals writer, whose digest then differs on an unverified line and reads stale."""
    return folded_sections(body_prose(pr_body if isinstance(pr_body, str) else ""), tracker)


def _rounds(body: str) -> dict[tuple[int, str], list[tuple[str | None, str]]]:
    """Each counted section of a ``theme_tracker_body`` by ``(parent, Source SHA)``: the hash of its exact findings, or
    ``None`` and why it cannot be read. Two sections may share a key, so each keeps its own entry. The text hashed is
    the close check's (``findings_of``), never the manifest's originals, whose runs of whitespace are collapsed."""
    lines = body.splitlines()
    exact = {m[1]: m[2] for m in map(_FINDINGS_ROW_RE.match, lines) if m}
    found: dict[tuple[int, str], list[tuple[str | None, str]]] = {}
    for m in filter(None, map(SECTION_ROW_RE.match, lines)):
        why = m[4] or ("" if m[1] in exact else "its row carries no findings hash (not a whole-tracker read)")
        found.setdefault((int(m[2]), m[3]), []).append((None if why else exact[m[1]], why))
    return found


def _moved(line: FoldLine, source: Sequence[tuple[str | None, str]], there: Sequence[tuple[str | None, str]]) -> bool:
    """Whether every *source* section *line* names is held by its destination, whose sections at that key are *there*.

    A destination section at that key that cannot be read is no proof of absence: when one leaves a readable source
    section unproven, ``ManifestError`` names the destination, the parent, the SHA and the parse failure, so the
    inventory reads incomplete. An unreadable section the line does not name blocks nothing, and a source section
    that cannot be read stays in scope, where :func:`scoped_sections` names it."""
    if any(findings is None for findings, _why in source):
        return False
    held = {findings for findings, _why in there if findings is not None}
    unread = [why for findings, why in there if findings is None]
    lost = [findings for findings, _why in source if findings not in held]
    if lost and unread:
        from _own_pr_review_state_manifest import ManifestError  # the chain, only when refusing

        raise ManifestError(f"fold destination #{line.destination}: its section of parent #{line.parent} at Source SHA "
                            f"{line.source_sha} cannot be read, so the fold line proves nothing: {'; '.join(unread)}")
    return not lost


def verified_folded(pr_body: object, tracker: int, body: str, destination_body: Callable[[int], str]) -> Folded:
    """The sections of theme tracker *tracker* (*body*, its ``theme_tracker_body``) that a docs-ledger PR's fold lines
    move off it AND their destination holds: the only ones the grader, the classifier and the done tick leave out of
    that tracker's scope.

    A line whose destination lacks any section it names (same parent, Source SHA and findings, all exact) moves nothing:
    its originals stay in scope, graded on the ledger PR (hstack#5692; before, the line alone hid them).
    *destination_body* answers another tracker of the same repository as the same ``theme_tracker_body``, and is
    called only for a line that names a section of *body*; what it raises on an unreadable destination propagates, and
    an unreadable section it holds for a line raises (:func:`_moved`): an incomplete inventory, never proof. A
    destination sealed since still holds what it counted before the seal, so the digest does not move with it (the
    close check refuses such a ledger itself)."""
    prose = body_prose(pr_body if isinstance(pr_body, str) else "")
    lines = [line for line in fold_lines(prose) if line.source == tracker != line.destination]
    source = _rounds(body) if lines else {}
    lines = [line for line in lines if (line.parent, line.source_sha) in source]
    held = {number: _rounds(destination_body(number)) for number in sorted({line.destination for line in lines})}
    keys = [((line.parent, line.source_sha), line) for line in lines]
    return frozenset(key for key, line in keys if _moved(line, source[key], held[line.destination].get(key, [])))


def _declared_partials(prose: str) -> set[int]:
    """Each ``Partially addresses #N ([tracker] stays open: <remainder>)`` of *prose* whose parenthesis CLOSES, counted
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
    """The trackers a body's PROSE declares partial with ``Partially addresses #N (stays open: <remainder>)``.

    That form carries its own remainder, so the close gate (``check_followup_closes_tracker``) takes it as a
    declared partial, like ``Refs #N`` plus a ``Partial:`` line (QTP #23443, 2026-12-02)."""
    return sorted(_declared_partials(body_prose(pr_body if isinstance(pr_body, str) else "")))


def partial_tracker_numbers(pr_body: object) -> list[int]:
    """THE grammar of a theme PARTIAL (hstack#5641): the trackers its body's PROSE names without closing them.

    The prose (outside fences and blockquotes) must carry a ``Sections: #<parent>, ...`` line; then each
    ``Refs #<n>`` and each ``Partially addresses #<n> ([tracker] stays open: ...)`` counts, in the PR's own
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
                 "number:$number){body closingIssuesReferences(first:100){totalCount nodes{number "
                 "repository{nameWithOwner}}}}}}")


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
    run_gh: Callable[[list[str]], str], *, repo: str, tracker: int, comments: Sequence[Mapping[str, object]],
    permission_for: Callable[[str], str],
) -> frozenset[int]:
    """The sealer PRs of theme tracker ``repo#tracker`` whose seal is void (:func:`seal_is_void`), resolved one seal at
    a time in posting order up to the first genuine one, which ends the count: nothing after it is read.

    Each step runs the writer check past the seals already found void: a read-only author's seal before the cutoff is
    refused before its PR is looked up, and one after it changes nothing (before, anyone could refuse a whole tracker
    by naming an unreadable PR after its genuine seal: #6978). No seal makes no ``gh`` call; an unreadable sealer
    refuses (``ThemeSectionError``), never read as void or as a seal."""
    void: frozenset[int] = frozenset()
    while True:
        try:
            sealer = counted_sections(writer_checked_bodies(comments, permission_for, void), void)[1]
        except ThemeSectionError as exc:
            raise ThemeSectionError(f"theme tracker {repo}#{tracker}: {exc}") from exc
        if sealer is None or not _sealer_void(run_gh, repo=repo, tracker=tracker, sealer=sealer):
            return void
        void |= {sealer}


def void_reader(
    run_gh: Callable[[list[str]], str], repo: str, permission_for: Callable[[str], str]
) -> Callable[[int, Sequence[Mapping[str, object]]], frozenset[int]]:
    """:func:`void_seals` over *repo*, as ``(tracker, comments) -> void sealers``, for a consumer's board reader."""
    return lambda tracker, comments: void_seals(run_gh, repo=repo, tracker=tracker, comments=comments,
                                                permission_for=permission_for)


def _sealer_void(run_gh: Callable[[list[str]], str], *, repo: str, tracker: int, sealer: int) -> bool:
    """:func:`seal_is_void` of PR ``repo#sealer``, read through :data:`_SEALER_QUERY`. Whatever *run_gh* raises (each
    caller's runner has its own error type) becomes a ``ThemeSectionError`` naming the PR, its cause kept."""
    where, (owner, name) = f"sealer PR {repo}#{sealer} of theme tracker #{tracker}", repo.split("/", 1)
    try:
        raw = run_gh(["api", "graphql", "-f", f"query={_SEALER_QUERY}", "-F", f"owner={owner}", "-F", f"name={name}",
                      "-F", f"number={sealer}"])
    except Exception as exc:
        raise ThemeSectionError(f"{where}: {exc}") from exc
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
    try:
        return seal_is_void(body, local_closes(nodes, repo), tracker)
    except ThemeSectionError as exc:
        raise ThemeSectionError(f"{where}: {exc}") from exc


def tracker_material(body: str, *, theme: bool, parents: frozenset[int] | None, upto: int | None = None,
                     folded: Folded = frozenset()) -> str:
    """THE text a follow-up's grading binds for one manifest tracker: the one function every digest writer and
    reader calls (``agent-review.sh``, ``_own_pr_review_state_chain``, and a consumer's own writer).

    *body* is the tracker as ``_own_pr_review_state_chain`` reads it: a per-parent tracker's issue body (returned
    whole), or a theme tracker's ``void_checked_theme_body``, whose comment rule is explicit: only ``## Parent #<pr>``
    section comments count, each by an author with write, maintain or admin permission, up to the first
    ``**Sealed by:**`` comment that is not void (:func:`seal_is_void`); cross-links, ``**Sections done by:**`` ticks, discussion and anything after the
    first seal never count. Of those, :func:`theme_scope` keeps the sections *parents* names (else ``1..upto``),
    less the sections a docs-ledger PR folds away (*folded*, :func:`verified_folded`)."""
    return theme_scope(body, parents, upto, folded) if theme else body


def section_rows(
    sections: Sequence[Section], read: Callable[[Section, int], list[Original]], *, lenient: bool
) -> tuple[list[str], list[Original]]:
    """The rows and originals of a theme tracker body (``theme_tracker_body``), each section read by *read*.

    Strict (the writer proving the one section it posts): a section *read* refuses raises. *lenient* (every reader
    of a whole tracker): each readable section's row is followed by the hash of its exact findings, which a fold line
    is verified by (:func:`_rounds`), left out of the writer's proof so its byte limit measures what it did before;
    an unreadable one is kept as a row marked :data:`UNREADABLE_MARK` with its reason and no originals, so it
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
        if lenient and UNREADABLE_MARK not in row:
            rows.append(f"- findings {n}: sha256 {hashlib.sha256(findings_of(section.body).encode()).hexdigest()}")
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


def scope_material(body: str, parents: frozenset[int] | None, upto: int | None = None,
                   folded: Folded = frozenset()) -> tuple[str, list[ScopedSection]]:
    """:func:`theme_scope`'s text and its sections, whatever its size: the deferral writer weighs it before a post."""
    sections = scoped_sections(body, parents, upto, folded)
    scope: dict[str, object] = {"parents": sorted(parents) if parents is not None else None, "sections": sections}
    if folded:  # only then: an unfolded scope keeps the digest every earlier verdict was bound to
        scope["folded"] = sorted([parent, sha] for parent, sha in folded)
    return SCOPE_MARKER + "\n" + json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(",", ":")), sections


def theme_scope(body: str, parents: frozenset[int] | None, upto: int | None = None,
                folded: Folded = frozenset()) -> str:
    """The digest material of a theme tracker *body*: the declaration that chose the scope (the sorted named
    parents, or ``null`` for the implicit scope, so editing or removing the ``Sections:`` line invalidates the
    verdict: hstack#5644) and :func:`scoped_sections`, as canonical JSON.
    The review size limit binds THIS material, never the whole tracker (hstack#5669): a follow-up naming one small
    section of a 58 KB tracker reviews normally, and one whose own sections exceed :data:`BODY_BYTE_LIMIT` is a
    :class:`ManifestError` naming them (the classifier and the reviewer's render both call this)."""
    from _own_pr_review_state_manifest import ManifestError  # the chain, only when hashing
    material, sections = scope_material(body, parents, upto, folded)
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
