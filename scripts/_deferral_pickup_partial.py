"""Whether a theme pickup's follow-up may SEAL its tracker: only the follow-up that closes it (hstack#5594).

OPERATOR RULING 2026-12-01 (DECIDED on hadrien-de-march/lose-it#18222, comment 7301654304): a theme
tracker closes when its follow-up merges, and a new one opens only when a deferral needs it and none is open. A
seal stops the tracker taking sections, so a one-section PARTIAL that sealed sent the theme's next deferral to a
NEW tracker: 13 open trackers for 6 themes in one consumer on 2026-12-01. So ``deferral_pickup --seal-pr`` seals
only for a follow-up whose ``Sections:`` line names every open section of the tracker (it closes the tracker with
``Fixes #N``); a partial is answered workable and NOT sealed, and its done tick covers only the sections it names,
posted before it (``_deferral_theme_close.covered_sections``).

A theme's trackers seal oldest first (OPERATOR RULING 2026-12-01, hstack#5572; DECIDED on hstack#5728, option 1).
Since the 16 KB cap of open sections (OPERATOR RULING 2026-12-13, DECIDED on lose-it#18222, c7666382663)
a theme may hold N open trackers, each new deferral joining the newest one with room; the seal order is unchanged.
So ``--seal-pr`` refuses (:func:`successor_refusal`) while an OLDER tracker of the theme is open and sealed (a
``**Sealed by:**`` comment or a linked closing PR), even by the same PR: that follow-up waits for the older one to
close, or goes partial (``Refs #N`` plus a ``Partial:`` line, which never seals).

A FOLD ledger PR (``deferral_theme_fold.py``, hstack#5740) closes its source with ``Closes #<src>`` and carries one
fold line per moved section instead of a ``Sections:`` line. Its pickup seals the source exactly like a closer:
each open section the ``Sections:`` line does not name must have a fold line that verifies on its destination
(``_deferral_theme_fold_lines.fold_problems``, the close check's own test). A fold that left a section unmoved, or
one the destination does not count, or a ledger PR that does not close its source or also closes the destination,
is a partial: NOT sealed, each problem named on stderr; an unreadable destination or closing list fails the pickup
(exit 1). The destination of a verified fold line holds the same ``(parent, Source SHA)`` by construction, so it
is not a competing sibling tracker for that pickup (:func:`fold_destinations`). Before hstack#5740 the pickup read
only the ``Sections:`` line, so every fold ledger PR needed a hand seal to pass the close check.

Stdlib only, like its siblings: ``deferral_pickup`` loads it from ``scripts/``.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from functools import cache

import deferral_tracker_listing as listing
from _deferral_theme_close import SectionState, body_prose, declared_sections
from _deferral_theme_fold_lines import CountedFor, fold_lines, fold_problems, unclosed
from _deferral_theme_sections import (
    Section,
    ThemeSectionError,
    older_sealed,
    repo_permission,
    successor_holders,
    theme_title,
    tracker_theme,
)
from _theme_inventory_scope import partial_tracker_numbers, void_reader
from deferral_pickup_payload import PickupCheckError, _decode_gh_json


def fetch_pr_body(repo: str, pr: int) -> str:
    """PR ``repo#pr``'s body ("" when null); an unreadable answer is a PickupCheckError, never "no sections"."""
    raw = listing.run_gh(["pr", "view", str(pr), "--repo", repo, "--json", "body"])
    parsed = _decode_gh_json(raw, f"`gh pr view {pr}` (repo {repo})")
    if not isinstance(parsed, dict):
        raise PickupCheckError(f"gh pr view {repo}#{pr} returned no JSON object: {raw[:160]!r}")
    if "body" not in parsed:  # an answer without the requested field never reads as an empty declaration
        raise PickupCheckError(f"gh pr view {repo}#{pr} omitted the requested body field: {raw[:160]!r}")
    body = parsed["body"]
    if body is not None and not isinstance(body, str):
        raise PickupCheckError(f"gh pr view {repo}#{pr}: body is {body!r:.80}, not a string")
    return body or ""


def partial_follow_up(repo: str, state: SectionState, follow_up: int) -> str | None:
    """Why follow-up ``follow_up`` must NOT seal theme tracker ``state``: its ``Sections:`` line leaves an open
    section out, so it is a partial; ``None`` when it names every open section (it closes the tracker, which a seal
    guards). A body that declares the tracker partial (``Refs #N`` or ``Partially addresses #N (...)`` beside its
    ``Sections:`` line, ``_theme_inventory_scope.partial_tracker_numbers``) is a partial even when it names every
    open section today: it keeps the tracker open (hstack#5679). A malformed ``Sections:`` line refuses."""
    body = fetch_pr_body(repo, follow_up)
    try:
        declared = declared_sections(body) or frozenset()
        explicit = state.tracker in partial_tracker_numbers(body)
    except ThemeSectionError as exc:
        raise PickupCheckError(f"PR #{follow_up}: {exc}") from exc
    if explicit:
        return f" (PR #{follow_up} declares tracker #{state.tracker} partial: it keeps it open)"
    moved, unmoved = folded_parents(repo, state, body, declared, follow_up)
    if unmoved:
        print(f"deferral_pickup: PR #{follow_up} folds tracker #{state.tracker} only in part, so it does NOT seal "
              "it:\n  " + "\n  ".join(unmoved), file=sys.stderr)
        return f" (PR #{follow_up}'s fold of #{state.tracker} is partial: {'; '.join(unmoved)})"
    left = sorted({s.parent for s in state.open_sections} - declared - moved)
    if not left:
        return None
    return (f" (PR #{follow_up}'s `Sections:` leaves {', '.join(f'#{p}' for p in left)} open on #{state.tracker}, "
            "so it is a partial)")


def destination_reader(repo: str) -> CountedFor:
    """The counted sections of a fold destination, read once per tracker. A sealed destination is a
    ``ThemeSectionError`` (``fold_problems`` names it, as the close check's ``counted_reader`` does); an unreadable
    one is a ``PickupCheckError`` (exit 1): a failed read never passes as a partial fold."""

    @cache
    def read(tracker: int) -> Sequence[Section]:
        try:
            state = listing.theme_state(repo, tracker)
        except listing.DuplicateCheckError as exc:
            raise PickupCheckError(f"cannot verify fold destination {repo}#{tracker}: {exc}") from exc
        if state.sealed_by is not None:
            raise ThemeSectionError(f"theme tracker #{tracker} is sealed by #{state.sealed_by}, so it takes no "
                                    "section; fold into an open tracker of the theme instead")
        return state.counted

    return read


def fetch_closing(repo: str, pr: int) -> frozenset[int]:
    """The issues of ``repo`` PR ``repo#pr`` closes on merge (GitHub's ``closingIssuesReferences``, the close check's
    own source); an unreadable or incomplete answer is a PickupCheckError, never "closes nothing"."""
    raw = listing.run_gh(["pr", "view", str(pr), "--repo", repo, "--json", "closingIssuesReferences"])
    parsed = _decode_gh_json(raw, f"`gh pr view {pr} --json closingIssuesReferences` (repo {repo})")
    refs = parsed.get("closingIssuesReferences") if isinstance(parsed, dict) else None
    if not isinstance(refs, list):
        raise PickupCheckError(f"gh pr view {repo}#{pr} gave no closingIssuesReferences list: {raw[:160]!r}")
    return frozenset(_closing_number(ref, repo, pr) for ref in refs) - {0}


def _closing_number(ref: object, repo: str, pr: int) -> int:
    """One closing reference: its issue number in ``repo``, 0 for another repository's issue; malformed refuses."""
    row = ref if isinstance(ref, dict) else {}
    where = row.get("repository") if isinstance(row.get("repository"), dict) else {}
    owner = where.get("owner") if isinstance(where.get("owner"), dict) else {}
    number, name, login = row.get("number"), where.get("name"), owner.get("login")
    if type(number) is not int or number <= 0 or not isinstance(name, str) or not isinstance(login, str):
        raise PickupCheckError(f"gh pr view {repo}#{pr}: unreadable closing reference {ref!r:.160}")
    return number if f"{login}/{name}".lower() == repo.lower() else 0


def folded_parents(repo: str, state: SectionState, body: str, declared: frozenset[int], follow_up: int
                   ) -> tuple[frozenset[int], list[str]]:
    """``(parents the PR's fold lines move off tracker state, why the fold does not cover the rest)``: no fold line
    naming this tracker reads ``(empty, [])``, a plain follow-up; else the PR must close the tracker, and every open
    section ``declared`` leaves out needs a fold line verified on a destination it does not close (hstack#5740)."""
    lines = [line for line in fold_lines(body_prose(body)) if line.source == state.tracker]
    if not lines:
        return frozenset(), []
    closing = fetch_closing(repo, follow_up)
    unfixed = [s for s in state.open_sections if s.parent not in declared]
    problems = unclosed(lines, closing) + fold_problems(state.tracker, unfixed, lines, destination_reader(repo),
                                                        closing=closing)
    return frozenset(line.parent for line in lines), problems


def fold_destinations(repo: str, state: SectionState, follow_up: int, parent: int, head: str) -> frozenset[int]:
    """The destinations of PR ``follow_up``'s fold lines that move this pickup's section ``(parent, head)`` off
    tracker ``state`` and verify there: each holds that ``(parent, Source SHA)`` because the fold put it there, so
    it is no competing sibling tracker. Any other tracker citing the section still stands the pickup down."""
    sha = head.lower()
    mine = [s for s in state.open_sections if s.parent == parent and s.source_sha == sha]
    lines = [line for line in fold_lines(body_prose(fetch_pr_body(repo, follow_up)))
             if (line.source, line.parent, line.source_sha) == (state.tracker, parent, sha)]
    reader = destination_reader(repo)
    return frozenset(line.destination for line in lines
                     if mine and not fold_problems(state.tracker, mine, [line], reader, closing=frozenset()))


def report_unsealed(where: str, partial: str | None) -> int:
    """Exit 0, NOT sealed: no follow-up named yet, or a partial (hstack#5594: a partial never seals)."""
    print(f"deferral_pickup: OK — {where} is yours to work, NOT SEALED{partial or ''}. Name the parents you fix "
          "on a `Sections: #<parent>, ...` line of your PR body. A partial (`Refs #<tracker>` and a `Partial:` "
          "line) never seals: its done tick covers only the sections it names, and the next deferral of the theme "
          "keeps landing on this tracker. Only the follow-up whose `Sections:` names every open section runs "
          "--seal-pr <its number> (it closes the tracker with `Fixes #<tracker>`).")
    return 0


def _tracker_theme(repo: str, tracker: int) -> str:
    """Theme tracker ``repo#tracker``'s theme, read from its live title and body; unreadable is a refusal."""
    row = _decode_gh_json(listing.run_gh(["issue", "view", str(tracker), "--repo", repo, "--json", "title,body"]),
                          f"`gh issue view {tracker}` (repo {repo})")
    title, body = (row.get("title"), row.get("body")) if isinstance(row, dict) else (None, None)
    theme = tracker_theme(title, body) if isinstance(title, str) and isinstance(body, str) else None
    if theme is None:
        raise PickupCheckError(f"{repo}#{tracker} names no theme in its title or body: {row!r:.120}")
    return theme


def successor_refusal(repo: str, tracker: int, follow_up: int) -> str | None:
    """Why follow-up ``follow_up`` must NOT seal theme tracker ``tracker`` yet: an OLDER open tracker of the same
    theme is sealed (by any PR, this one included): trackers seal and close oldest first. ``None`` only when no
    older tracker is open and sealed (DECIDED on hstack#5728, option 1).
    The open trackers come from the REST listing; an unreadable one refuses, never reads as "none older"."""
    title = theme_title(_tracker_theme(repo, tracker))
    try:
        older = older_sealed(listing.run_gh, repo=repo, title=title, tracker=tracker,
                             permission_for=repo_permission(repo), void_of=void_reader(listing.run_gh, repo))
    except ThemeSectionError as exc:
        raise PickupCheckError(f"cannot read the open '{title}' trackers of {repo}: {exc}") from exc
    held = successor_holders(older)
    if not held:
        return None
    named = "; ".join(f"#{n} (sealed for {', '.join(f'#{p}' for p in sorted(s))})" for n, s in held.items())
    return (f"an older tracker of the theme is still open and sealed: {named}. Trackers seal oldest first: #{tracker} "
            f"keeps taking deferrals (while it has room under the 16 KB cap) until {', '.join(f'#{n}' for n in held)} "
            f"closes. PR #{follow_up} "
            f"waits for that, or goes partial (`Refs #{tracker}` plus a `Partial:` line), which never seals; until "
            f"then its body names #{tracker} with `Refs`, never `Fixes` (the close check refuses that closing link)")


def report_successor_held(where: str, refusal: str) -> int:
    """Exit 2, NOT sealed: the seal order holds this seal (OPERATOR RULING 2026-12-01, hstack#5572)."""
    print(f"deferral_pickup: NOT SEALED — {where}: {refusal}.", file=sys.stderr)
    return 2
