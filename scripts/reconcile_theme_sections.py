"""The reconciler on THEME trackers: judge each open SECTION, never the tracker body.

theme-medium-trackers PR 3 (QTP DECIDED #18222 c7273961784 + c7273970531). A theme tracker's body is a
header; its deferrals are section comments, one per parent PR (``_deferral_theme_sections``), and a
merged follow-up ticks its sections done (``_deferral_theme_close``). So ``reconcile_deferred_trackers``
reads a theme tracker's comments here and judges the findings of every counted section still OPEN,
each against ITS parent. A section a tick covers is not judged again, even when its parent has another
unticked round. An OPEN tracker whose every section is done is reported once, because a follow-up that
closes it (``Fixes #N``, a one-shot close: OPERATOR RULING
2026-12-01, DECIDED on hadrien-de-march/QuantTradingPoule#18222, hstack#5572) should have closed it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence

from _deferral_theme_close import section_state
from _deferral_theme_sections import ThemeSectionError, is_theme_tracker, repo_permission
from _theme_void_bodies import void_trusted_bodies
from reconcile_tracker_classify import parse_tracker_findings

#: ``(gh args, what) -> parsed JSON``; raises the reconciler's own refusal.
GhJson = Callable[[list[str], str], object]
#: The key under which a theme tracker row carries its comment bodies, posting order.
COMMENTS_KEY = "theme_comment_bodies"


def attach_theme_comments(repo: str, rows: list[dict[str, object]], gh_json: GhJson) -> list[dict[str, object]]:
    """Each THEME tracker row with its TRUSTED comment bodies (sections and seals by writers, the watchdog's
    ticks only), read past a partial's void seal like every other reader (``void_trusted_bodies``: before, a section
    after one was never judged); a per-parent row unchanged (no ``gh`` call)."""
    permission_for = repo_permission(repo)  # each author asked once per run
    for row in rows:
        if not is_theme_tracker(str(row.get("title") or ""), str(row.get("body") or "")):
            continue
        what = f"comments of theme tracker {repo}#{row.get('number')}"
        raw = gh_json(["issue", "view", str(row.get("number")), "--repo", repo, "--json", "comments"], what)
        comments = raw.get("comments") if isinstance(raw, dict) else None
        if not isinstance(comments, list):
            raise ValueError(f"{what}: `gh issue view` returned no comment list ({raw!r:.120})")

        def sealer(args: Sequence[str], what: str = what) -> str:
            return json.dumps(gh_json(list(args), what))

        try:
            row[COMMENTS_KEY] = void_trusted_bodies(comments, permission_for, run_gh=sealer, repo=repo,
                                                    tracker=int(str(row.get("number"))))
        except ThemeSectionError as exc:
            raise ValueError(f"{what}: {exc}") from exc
    return rows


def open_section_findings(tracker: dict[str, object]) -> list[tuple[int, list[tuple[str, str]], str | None]] | None:
    """``[(parent, findings, blocking_reason)]`` per OPEN counted section; ``None`` for a per-parent tracker.

    A theme tracker whose comments were not attached, or whose section cannot be read, raises: reading it
    by its body would report a header as "no finding".
    """
    if not is_theme_tracker(str(tracker.get("title") or ""), str(tracker.get("body") or "")):
        return None
    number = int(str(tracker.get("number")))
    bodies = tracker.get(COMMENTS_KEY)
    if not isinstance(bodies, list):
        raise ValueError(f"theme tracker #{number}: its section comments were not read")
    try:
        state = section_state([str(body) for body in bodies], tracker=number)
    except ThemeSectionError as exc:
        raise ValueError(str(exc)) from exc
    if not state.counted:
        return [(0, [], f"theme tracker #{number} holds no counted section (its first section post may have "
                        "failed): re-file the parent's deferral, never record it as resolved")]
    if not state.open_parents:
        return [(0, [], f"every section of theme tracker #{number} is ticked done ({len(state.parents)} section(s)): "
                        "a follow-up naming it with `Fixes` should have closed it; record the close")]
    found: list[tuple[int, list[tuple[str, str]], str | None]] = []
    for section in state.open_sections:  # a half-ticked parent keeps only its unticked rounds (hstack#6151)
        findings = parse_tracker_findings(section.body)
        blocked = None if findings else (f"the section of parent #{section.parent} lists no `- [file:line] …` "
                                         "finding to test — read it by hand")
        found.append((section.parent, findings, blocked))
    return found
