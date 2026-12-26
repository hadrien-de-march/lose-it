"""Whether a theme pickup's follow-up may SEAL its tracker: only the follow-up that closes it (hstack#5594).

OPERATOR RULING 2026-12-01 (DECIDED on hadrien-de-march/QuantTradingPoule#18222, comment 7301654304): a theme
tracker closes when its follow-up merges, and a new one opens only when a deferral needs it and none is open. A
seal stops the tracker taking sections, so a one-section PARTIAL that sealed sent the theme's next deferral to a
NEW tracker: 13 open trackers for 6 themes in one consumer on 2026-12-01. So ``deferral_pickup --seal-pr`` seals
only for a follow-up whose ``Sections:`` line names every open section of the tracker (it closes the tracker with
``Fixes #N``); a partial is answered workable and NOT sealed, and its done tick covers only the sections it names,
posted before it (``_deferral_theme_close.covered_sections``).

A theme's trackers seal and close in ANY order (founders' decision, 2026-12-22, hstack#5728 comment 7970965156, which
replaced the oldest-first order of hstack#5572): whether an older or a newer tracker of the theme is sealed never holds
this one, so each follow-up lands on its own.

A FOLD ledger PR (``deferral_theme_fold.py``, hstack#5740) closes its source with ``Closes #<src>`` and carries one
fold line per moved section instead of a ``Sections:`` line. Its pickup seals the source exactly like a closer:
each open section the ``Sections:`` line does not name must have a fold line that verifies on its destination
(``_deferral_theme_fold_lines.fold_problems``, the close check's own test). A fold that left a section unmoved, or
one the destination does not count, or a ledger PR that does not close its source or also closes the destination,
is a partial: NOT sealed, each problem named on stderr; an unreadable or CLOSED destination, or an unreadable
closing list, fails the pickup (exit 1). The destination of a verified fold line holds the same
``(parent, Source SHA)`` by construction, so it is no competing sibling tracker for that pickup
(:func:`fold_destinations`). Before hstack#5740 the pickup read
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
)
from _followup_closing import superseded_by
from _theme_inventory_scope import partial_tracker_numbers
from deferral_pickup_payload import PickupCheckError, _decode_gh_json
from deferral_tracker_match import shas_match

#: The rows ``gh pr view --json closingIssuesReferences`` asks GraphQL for: one page, with no word of a next one.
_CLOSING_PAGE = 100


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
    open section today: it keeps the tracker open (hstack#5679). So is one whose body says that its own PR is
    superseded. A malformed ``Sections:`` line refuses."""
    body = fetch_pr_body(repo, follow_up)
    try:
        declared = declared_sections(body) or frozenset()
        explicit = state.tracker in partial_tracker_numbers(body)
    except ThemeSectionError as exc:
        raise PickupCheckError(f"PR #{follow_up}: {exc}") from exc
    absorbed = superseded_by(body)
    if absorbed is not None:  # only a tracker's first seal counts: this one would shut out the surviving PR
        return f" (PR #{follow_up} says that it is superseded by #{absorbed}: it closes no tracker)"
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
    ``ThemeSectionError`` (``fold_problems`` names it, as the close check's ``counted_reader`` does); an unreadable or
    CLOSED one is a ``PickupCheckError`` (exit 1): neither a failed read nor a fold whose destination nobody works any
    more passes as a partial fold, whose exit 0 a script running the printed seal command takes for success."""

    @cache
    def read(tracker: int) -> Sequence[Section]:
        try:
            state = listing.theme_state(repo, tracker)
        except listing.DuplicateCheckError as exc:
            raise PickupCheckError(f"cannot verify fold destination {repo}#{tracker}: {exc}") from exc
        if state.sealed_by is not None:
            raise ThemeSectionError(f"theme tracker #{tracker} is sealed by #{state.sealed_by}, so it takes no "
                                    "section; fold into an open tracker of the theme instead")
        if not _is_open(repo, tracker):  # closed by hand it carries no seal, and nobody works its sections
            raise PickupCheckError(f"theme tracker #{tracker} is closed, so the sections moved there would be "
                                   "dropped; fold into an open tracker of the theme instead")
        return state.counted

    return read


def _is_open(repo: str, tracker: int) -> bool:
    """Whether fold destination ``repo#tracker`` is OPEN; any answer but OPEN or CLOSED is a PickupCheckError."""
    raw = listing.run_gh(["issue", "view", str(tracker), "--repo", repo, "--json", "state"])
    parsed = _decode_gh_json(raw, f"`gh issue view {tracker} --json state` (repo {repo})")
    state: object = parsed.get("state") if isinstance(parsed, dict) else None
    if state not in ("OPEN", "CLOSED"):
        raise PickupCheckError(f"cannot verify fold destination {repo}#{tracker}: gh gave state {state!r}")
    return state == "OPEN"


def fetch_closing(repo: str, pr: int) -> frozenset[int]:
    """The issues of ``repo`` PR ``repo#pr`` closes on merge (GitHub's ``closingIssuesReferences``, the close check's
    own source); an unreadable or incomplete answer is a PickupCheckError, never "closes nothing"."""
    raw = listing.run_gh(["pr", "view", str(pr), "--repo", repo, "--json", "closingIssuesReferences"])
    parsed = _decode_gh_json(raw, f"`gh pr view {pr} --json closingIssuesReferences` (repo {repo})")
    refs = parsed.get("closingIssuesReferences") if isinstance(parsed, dict) else None
    if not isinstance(refs, list):
        raise PickupCheckError(f"gh pr view {repo}#{pr} gave no closingIssuesReferences list: {raw[:160]!r}")
    if len(refs) >= _CLOSING_PAGE:
        raise PickupCheckError(f"gh pr view {repo}#{pr} gave {len(refs)} closing issues, a full page of "
                               f"{_CLOSING_PAGE}: it may be cut, so what the PR closes is unknown; split the ledger PR")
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
    it is no competing sibling tracker. Any other tracker citing the section still stands the pickup down. A stamp may
    be shorter than ``head`` (7 to 40 digits), as the pickup accepts; a line verifies by its section's exact stamp."""
    mine = [s for s in state.open_sections if s.parent == parent and shas_match(s.source_sha, head)]
    reader = destination_reader(repo)
    found: set[int] = set()
    for line in fold_lines(body_prose(fetch_pr_body(repo, follow_up))):
        exact = [s for s in mine if s.source_sha == line.source_sha]
        if (line.source, line.parent) == (state.tracker, parent) and exact:
            if not fold_problems(state.tracker, exact, [line], reader, closing=frozenset()):
                found.add(line.destination)
    return frozenset(found)


def report_unsealed(where: str, partial: str | None) -> int:
    """Exit 0, NOT sealed: no follow-up named yet, or a partial (hstack#5594: a partial never seals)."""
    print(f"deferral_pickup: OK — {where} is yours to work, NOT SEALED{partial or ''}. Name the parents you fix "
          "on a `Sections: #<parent>, ...` line of your PR body. A partial (`Refs #<tracker>` and a `Partial:` "
          "line) never seals: its done tick covers only the sections it names, and the next deferral of the theme "
          "keeps landing on this tracker. Only the follow-up whose `Sections:` names every open section runs "
          "--seal-pr <its number> (it closes the tracker with `Fixes #<tracker>`).")
    return 0
