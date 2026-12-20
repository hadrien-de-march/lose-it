"""The theme lock, the resolution and the checks of the theme tracker append path (moved out of
``deferral_theme_tracker``, unchanged).

``deferral_theme_tracker`` re-exports each: ``LOCK_ROOT``, ``ThemeResolution``, ``theme_lock`` and ``changed_files``
under their names, the checks under their former private names (``_counted``, ``_has_room``, ``_prove_readable``,
``_prove_parent_scope``), which ``_deferral_theme_fold_place`` calls. The move keeps that module under its 400-line
cap while hstack#6659 adds the bounded pick.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from _deferral_theme_cap import rows_take_sections
from _deferral_theme_sections import ThemeSectionError, counted_sections, parent_section
from _own_pr_review_state_manifest import ManifestError, theme_tracker_body
from _theme_inventory_scope import theme_scope

from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError

GhRunner = Callable[[Sequence[str]], str]
LOCK_ROOT = Path.home() / ".hstack" / "deferral-claims"


@dataclass(frozen=True)
class ThemeResolution:
    """The tracker holding the parent's counted section, and what this call did."""

    number: int
    created: bool
    theme: str
    posted: bool


@contextlib.contextmanager
def theme_lock(repo: str, theme: str, *, root: Path = LOCK_ROOT) -> Iterator[None]:
    """An exclusive local lock on (repo, theme), released on exit even when the body raises."""
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{repo.lower()}|{theme}".encode()).hexdigest()[:24]
    with open(root / f"theme-{digest}.lock", "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def changed_files(run_gh: GhRunner, *, repo: str, parent: int) -> list[str]:
    """Every path the parent PR changes; an empty list is refused (no theme can be read from it)."""
    raw = run_gh(["api", f"repos/{repo}/pulls/{parent}/files", "--paginate", "--jq", ".[].filename"])
    paths = [line.strip() for line in raw.splitlines() if line.strip()]
    if not paths:
        raise OrchestrateDeferError(f"PR #{parent} in {repo} lists no changed files; cannot choose its theme")
    return paths


def has_room(row: Mapping[str, object], number: int, section: str) -> bool:
    """Whether tracker *number* takes *section* under the cap (``_deferral_theme_cap.rows_take_sections``)."""
    comments = row.get("comments")
    try:
        return rows_take_sections(comments if isinstance(comments, list) else [], tracker=number, texts=[section])
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(str(exc)) from exc


def prove_readable(bodies: Sequence[str], *, where: str, limit: int | None = None) -> None:
    """Refuse, naming *where*, *bodies* a follow-up could not read as one manifest (QTP #23009 MEDIUM 1): with *limit*
    ONE section alone, strictly; a whole tracker (hstack#5669) leniently, as follow-ups read it (QTP #24125)."""
    try:
        theme_tracker_body(bodies, limit=limit, lenient=limit is None)
    except ManifestError as exc:
        raise OrchestrateDeferError(f"{where} would not read as one originals manifest: {exc}") from exc


def prove_parent_scope(bodies: Sequence[str], *, parent: int, where: str) -> None:
    """Refuse a post after which parent #``parent``'s sections, the smallest scope a follow-up's ``Sections:`` line
    can name, would exceed the review limit (``theme_scope``): an earlier round of the same parent plus this one
    could otherwise never be reviewed (hstack#5679)."""
    try:
        theme_scope(theme_tracker_body(bodies, limit=None, lenient=True), frozenset({parent}))
    except ManifestError as exc:
        raise OrchestrateDeferError(f"cannot defer parent #{parent} to theme tracker {where}: its sections there "
                                    f"could not be read by one follow-up review; fix this round in the parent ({exc})"
                                    ) from exc


def findings_of(section_text: str) -> str:
    """A section's findings: what follows its ``owner:`` / ``**Source SHA:**`` block (``render_section``'s shape)."""
    return section_text.split("\n\n", 2)[-1].strip()


def counted_round(bodies: Sequence[str], *, parent: int, source_sha: str, tracker: int, expected: str) -> bool:
    """True when *bodies* count this parent's section at *source_sha* recording *expected*'s findings.

    A counted section with OTHER findings (a re-review of the same head that changed them) is refused naming the
    tracker, the parent and the SHA, never taken as this round's record (QTP #23009 MEDIUM 3, #23018 MEDIUM 3).
    """
    try:
        existing = parent_section(bodies, parent=parent, source_sha=source_sha, tracker=tracker)
    except ThemeSectionError:
        return False
    if findings_of(existing.body) != findings_of(expected):
        raise OrchestrateDeferError(
            f"theme tracker #{tracker} already records DIFFERENT findings for parent #{parent} at Source SHA "
            f"{source_sha[:12]} (a re-review of the same head changed them); a section is never rewritten, so "
            "the new findings need a new head or the operator"
        )
    return True


def is_sealed(row: Mapping[str, object], bodies: Sequence[str]) -> bool:
    """Sealed: closed, a ``**Sealed by:**`` comment that is not void (the bodies come from
    ``deferral_theme_tracker._comment_bodies``, which blanks a partial's void seal), or any PR GitHub links as
    closing it."""
    _sections, sealed_by = counted_sections(bodies)
    return row.get("state") != "OPEN" or sealed_by is not None or bool(row.get("closedByPullRequestsReferences"))
