"""A theme tracker's comment bodies with a partial follow-up's VOID seal read past, for the append path and the
tools that place a section on a tracker (QTP#25379 original 1.2, parent QTP#23698).

OPERATOR RULING 2026-12-01 (hstack#5572, #5594, #5669): a partial follow-up never seals a tracker; its
``**Sealed by:**`` comment is void (``_theme_inventory_scope.seal_is_void``, hstack#5756). BEFORE: the fold reader
and the pickup read past a void seal, but ``codex_own_pr.deferral_theme_tracker._comment_bodies`` (the append
path's pick, count and read-back, the merge gate's held-section check, the split and fold placement) read it as a
seal, so the append path skipped that open tracker and filed another while the fold reader called it unsealed.
NOW that reader goes through :func:`void_checked_bodies`: a void seal is BLANKED in place, never removed, so every
section keeps its ordinal; a genuine seal (a sealer GitHub links as closing the tracker, or one declaring no
partial) is untouched and still seals.

The merge gate reads a parent's section through :func:`counted_parent_section`, the same reading. BEFORE it read
the comments through ``writer_checked_bodies`` alone (QTP #26756, 2026-12-21: the poster counted its section after
the partial #26708's void seal on tracker #26625, the gate read that seal as real and refused the merge).

Every reader of a tracker's section STATE goes through :func:`void_checked_section_state`, the same reading: the
watchdog's initial state, read-back and close re-read, the fixed-on-main ledger runner and its digest check, and
the supersede, split, fold and listing readers. A follow-up's MATERIAL is read the same way (hstack#6785): the
classifier's and the reviewer's through :func:`void_checked_theme_body`, the tick's digest rebuild
(``_deferral_theme_tick_bound.graded_material``) through :func:`void_checked_bodies`, so the three hash one text, and
the close check through :func:`void_trusted_bodies`. BEFORE the watchdog, the ledger readers, the supersede and the
split stopped at a void seal (QuantTradingPoule#26798 MEDIUM, 2026-12-21: once the sections before it were ticked,
the watchdog could close a tracker whose section after the void seal was still open).
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence

from _deferral_theme_close import SectionState, checked_section_state, trusted_comment_bodies
from _deferral_theme_sections import (
    Section,
    ThemeSectionError,
    counted_sections,
    parent_section,
    writer_checked_bodies,
)
from _theme_inventory_scope import void_seals


def gh_cli(args: Sequence[str]) -> str:
    """``gh <args>``'s output, the sealer reader of a caller that has no ``gh`` runner of its own (the fixed-on-main
    ledger runner). A ``gh`` that cannot run, times out or exits non-zero refuses (``ThemeSectionError`` naming the
    command), so an unreadable sealer is never read as void or as a seal."""
    command = " ".join(list(args)[:2])
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ThemeSectionError(f"`gh {command}` did not run: {exc}") from exc
    if proc.returncode != 0:
        raise ThemeSectionError(f"`gh {command}` exited {proc.returncode}: {proc.stderr.strip()[:300]}")
    return proc.stdout


def blank_void_seals(bodies: Sequence[str], void: frozenset[int]) -> list[str]:
    """*bodies* with each *void* seal comment blanked IN PLACE (every position kept, a genuine seal kept)."""
    return ["" if void and counted_sections([body])[1] in void else body for body in bodies]


def tracker_void(
    comments: Sequence[Mapping[str, object]], permission_for: Callable[[str], str], *,
    run_gh: Callable[[Sequence[str]], str], repo: str, tracker: int,
) -> frozenset[int]:
    """The void sealers of theme tracker ``repo#tracker`` before its first genuine seal (``void_seals``): a read-only
    author's section or seal there is refused before its PR is read, nothing after the genuine seal is looked up, and
    a stream with no seal makes no ``gh`` call; an unreadable sealer refuses (``ThemeSectionError``)."""
    return void_seals(lambda args: run_gh(args), repo=repo, tracker=tracker, comments=comments,
                      permission_for=permission_for)


def void_checked_bodies(
    comments: Sequence[Mapping[str, object]], permission_for: Callable[[str], str], *,
    run_gh: Callable[[Sequence[str]], str], repo: str, tracker: int,
) -> list[str]:
    """``writer_checked_bodies`` of the comment rows read past their void seals (:func:`tracker_void`), each void
    seal blanked in place (:func:`blank_void_seals`): a section posted after it is checked and counted."""
    void = tracker_void(comments, permission_for, run_gh=run_gh, repo=repo, tracker=tracker)
    return blank_void_seals(writer_checked_bodies(comments, permission_for, void), void)


def void_checked_theme_body(
    comments: Sequence[Mapping[str, object]], permission_for: Callable[[str], str], *,
    run_gh: Callable[[Sequence[str]], str], repo: str, tracker: int,
) -> str:
    """THE body of theme tracker ``repo#tracker`` a follow-up is graded and hashed by (``theme_comments_body``), read
    past its void seals: the one reading of the review-state classifier (``fetch_theme_tracker_body``) and of the
    reviewer's render step (``agent-review.sh``). BEFORE both stopped at a partial's void seal (QTP #26793,
    2026-12-21: 6 of tracker #26625's 17 sections read, so the review found no original of the section it graded).
    An unreadable sealer refuses (``ThemeSectionError``, naming the PR), never read as void or as a seal."""
    from _own_pr_review_state_manifest import theme_comments_body  # noqa: PLC0415 -- the chain, only when read

    void = tracker_void(comments, permission_for, run_gh=run_gh, repo=repo, tracker=tracker)
    return theme_comments_body(comments, permission_for, void)


def theme_body_reader(
    repo: str, permission_for: Callable[[str], str], run_gh: Callable[[Sequence[str]], str]
) -> Callable[[int], str]:
    """``number`` -> theme tracker ``repo#number``'s :func:`void_checked_theme_body`, read live: how the reviewer's
    render step reads a fold line's destination (``_theme_inventory_scope.verified_folded``). A failed read, another
    issue's answer or a comment list that is not one is a ``ThemeSectionError`` naming the destination."""

    def read(number: int) -> str:
        where = f"fold destination {repo}#{number}"
        try:
            raw = run_gh(["issue", "view", str(number), "--repo", repo, "--json", "number,url,comments"])
        except ThemeSectionError as exc:
            raise ThemeSectionError(f"{where}: {exc}") from exc
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ThemeSectionError(f"{where}: unreadable `gh` answer {raw[:160]!r}") from exc
        url = str(row.get("url") or "") if isinstance(row, dict) else ""
        if not url.lower().endswith(f"/{repo.lower()}/issues/{number}") or row.get("number") != number:
            raise ThemeSectionError(f"{where}: `gh` answered another issue {raw[:160]!r}")
        comments = row.get("comments")
        if not isinstance(comments, list):
            raise ThemeSectionError(f"{where}: gh returned {type(comments).__name__} for comments, not a list")
        try:
            return void_checked_theme_body(comments, permission_for, run_gh=run_gh, repo=repo, tracker=number)
        except ValueError as exc:  # ThemeSectionError and ManifestError are both one
            raise ThemeSectionError(f"{where}: {exc}") from exc

    return read


def void_trusted_bodies(
    comments: Sequence[Mapping[str, object]], permission_for: Callable[[str], str], *,
    run_gh: Callable[[Sequence[str]], str], repo: str, tracker: int,
) -> list[str]:
    """``trusted_comment_bodies`` (a done tick not by the watchdog blanked) read past the void seals like
    :func:`void_checked_bodies`: what a seal-by-split proof reads of the old tracker, so a section after a partial's
    void seal must be found on the named trackers too; and what the close check reads of a tracker (hstack#6785)."""
    void = tracker_void(comments, permission_for, run_gh=run_gh, repo=repo, tracker=tracker)
    return blank_void_seals(trusted_comment_bodies(comments, permission_for, void), void)


def counted_parent_section(
    comments: Sequence[Mapping[str, object]], permission_for: Callable[[str], str], *,
    run_gh: Callable[[Sequence[str]], str], repo: str, tracker: int, parent: int, source_sha: str,
) -> Section:
    """THIS parent's counted section at *source_sha* (``parent_section``) of theme tracker ``repo#tracker``, read
    through :func:`void_checked_bodies`: the ONE reading the merge gate and the deferral poster share, so a section
    the poster placed after a partial's void seal is the section the gate counts, and one after a genuine seal
    counts in neither. Refuses (``ThemeSectionError``) naming what the tracker holds."""
    bodies = void_checked_bodies(comments, permission_for, run_gh=run_gh, repo=repo, tracker=tracker)
    return parent_section(bodies, parent=parent, source_sha=source_sha, tracker=tracker)


def void_checked_section_state(
    comments: Sequence[Mapping[str, object]], permission_for: Callable[[str], str], *,
    run_gh: Callable[[list[str]], str], repo: str, tracker: int,
) -> SectionState:
    """``checked_section_state`` of theme tracker ``repo#tracker``'s comment rows, read past its void seals. The
    writer check runs FIRST (its refusal names the tracker) and a stream with no seal makes no ``gh`` call; only a
    seal makes :func:`void_seals` read its sealer. A section after a partial's void seal counts, one after a genuine
    seal never does, and an unreadable sealer refuses (``ThemeSectionError``), never read as void or as a seal."""
    state = checked_section_state(comments, permission_for, tracker=tracker)
    if state.sealed_by is None:
        return state
    void = void_seals(run_gh, repo=repo, tracker=tracker, comments=comments, permission_for=permission_for)
    return checked_section_state(comments, permission_for, tracker=tracker, void=void)
