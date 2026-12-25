"""One reading of the drain: every open section, and who builds each one."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from . import branches, owners, trackers
from .config import Settings
from .model import Key, OpenSection, Reading, SectionReadError, section_name

#: ``(the trackers read, the parents of their open sections) -> who builds``.
WhoBuilds = Callable[[frozenset[int], frozenset[int]], owners.Builders]


def builders(access: trackers.Access, settings: Settings, root: Path, now: datetime, theme_trackers: frozenset[int],
             parents: frozenset[int]) -> owners.Builders:
    """Who works now: the open pull requests, the branches, and this host's leases and claims."""
    live = branches.live(access.repo, access.graphql, branches.pushed_names(root), branches.worktree_branches(root),
                         theme_trackers | parents, now, timedelta(hours=settings.branch_idle_hours))
    return owners.Builders(access.repo, owners.open_pulls(access.repo, access.graphql), live,
                           owners.lease_reader(root), owners.claim_reader(access.repo), theme_trackers)


def measure(access: trackers.Access, settings: Settings, who_builds: WhoBuilds | None = None) -> Reading:
    """The whole reading; a section whose parent or builder cannot be read becomes a named line of ``unread``. Without
    ``who_builds`` nobody is asked who builds, and ``held`` is empty: enough to count, not to plan."""
    listed, unread, per_parent = trackers.read_trackers(access)
    merged = trackers.merge_dates(access, listed)
    parents = frozenset(section.parent for tracker in listed for section in tracker.state.open_sections)
    who = who_builds(frozenset(tracker.number for tracker in listed), parents) if who_builds and parents else None
    sections: list[OpenSection] = []
    held: dict[Key, str] = {}
    for tracker in listed:
        for ordinal, section in enumerate(tracker.state.open_sections, start=1):
            try:
                one = trackers.open_section(tracker, ordinal, section, merged, settings)
                holder = who.holder(one.tracker, one.parent, one.source_sha) if who else None
            except SectionReadError as exc:
                unread.append(f"{section_name(tracker.number, section.parent)}: {exc}")
                continue
            sections.append(one)
            if holder is not None:
                held[one.key] = holder
    return Reading(tuple(sections), held, tuple(unread), per_parent)
