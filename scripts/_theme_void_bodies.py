"""A theme tracker's comment bodies with a partial follow-up's VOID seal read past, for the append path and the
tools that place a section on a tracker (QTP#25379 original 1.2, parent QTP#23698).

OPERATOR RULING 2026-12-01 (hstack#5572, #5594, #5669): *"a partial follow-up never seals it"*; its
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
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from _deferral_theme_sections import Section, counted_sections, parent_section, writer_checked_bodies
from _theme_inventory_scope import void_seals


def blank_void_seals(bodies: Sequence[str], void: frozenset[int]) -> list[str]:
    """*bodies* with each *void* seal comment blanked IN PLACE (every position kept, a genuine seal kept)."""
    return ["" if void and counted_sections([body])[1] in void else body for body in bodies]


def tracker_void(
    comments: Sequence[Mapping[str, object]], permission_for: Callable[[str], str], *,
    run_gh: Callable[[Sequence[str]], str], repo: str, tracker: int,
) -> frozenset[int]:
    """The void sealers of theme tracker ``repo#tracker`` (``void_seals``). The writer check runs FIRST, so a
    read-only author's section or seal is refused before any sealer PR is read, and a stream with no seal makes
    no ``gh`` call; an unreadable sealer refuses (``ThemeSectionError``), never reads as void or as a seal."""
    if counted_sections(writer_checked_bodies(comments, permission_for))[1] is None:
        return frozenset()
    return void_seals(lambda args: run_gh(args), repo=repo, tracker=tracker, comments=comments)


def void_checked_bodies(
    comments: Sequence[Mapping[str, object]], permission_for: Callable[[str], str], *,
    run_gh: Callable[[Sequence[str]], str], repo: str, tracker: int,
) -> list[str]:
    """``writer_checked_bodies`` of the comment rows read past their void seals (:func:`tracker_void`), each void
    seal blanked in place (:func:`blank_void_seals`): a section posted after it is checked and counted."""
    void = tracker_void(comments, permission_for, run_gh=run_gh, repo=repo, tracker=tracker)
    return blank_void_seals(writer_checked_bodies(comments, permission_for, void), void)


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
