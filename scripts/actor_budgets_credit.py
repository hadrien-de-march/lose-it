"""What the releases and reaps since a measure freed, for ``actor_budgets.py check`` (actor-budgets-2026-12, row 4).

The check credits the held-disk reading of a measure with the private bytes each release and reap of the actor
freed after it (the worktree event log, ``worktree_events.py``), so a reap shows at once. Only trees the measure
counted are credited: a tree claimed after the measure, or a GC tombstone that may hold one, frees nothing it
counted (hstack#5630).
"""
from __future__ import annotations

import datetime
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath

import actor_budgets_history as history
from actor_resources_config import Layout, repo_named


def layout_name(layout: Layout, name: str) -> str | None:
    """The layout's name of the repo called ``name`` or any alias of it, else None; an alias two repos share raises
    ConfigError naming both (``actor_resources_config.repo_named``), which leaves a check UNKNOWN."""
    return repo_named(layout, name)


def freed_since(events: Sequence[Mapping[str, object]], layout: Layout, actor: tuple[str, str],
                since: datetime.datetime) -> tuple[int, int]:
    """(private bytes, events): what the actor's releases and reaps after ``since`` freed, per the event log.

    A tree claimed NEW after ``since`` was not in the measure, so its release or reap frees nothing the measure
    counted and is not credited (hstack#5630); a claim that re-entered its own slot (``reused``) was measured. A
    reap logged under a GC tombstone path (the slot was claimed again during the delete) is credited only when at
    most one new claim followed the measure at its slot: the tombstone then holds the measured tree; with two or
    more it may hold a tree created after the measure, so the credit is withheld. Stamps have one-second
    precision, so a new claim stamped in the measure's own second counts as after it (it may be), while a release
    or reap in that second is not credited (hstack#5640)."""
    freed = count = 0
    created: set[str] = set()
    new_claims: dict[str, int] = {}
    claims_from = since.replace(microsecond=0)  # a measure may carry a fraction; event stamps are whole seconds
    for event in events:
        size, when = event.get("private_bytes"), history.parse_time(event.get("ts"))
        if when is None or when < claims_from:
            continue
        if when <= since and event.get("event") != "claim":
            continue  # a claim in the measure's second may follow it; a release or reap there is not credited
        if not of_actor(event, layout, actor):
            continue
        path = str(event.get("path") or "")
        if event.get("event") == "claim" and not event.get("reused"):
            created.add(path)
            new_claims[path] = new_claims.get(path, 0) + 1
        if event.get("event") not in ("release", "reap") or not _credited(path, created, new_claims):
            continue
        if isinstance(size, int) and not isinstance(size, bool):
            freed, count = freed + size, count + 1
    return freed, count


#: The directory the GC sweep detaches a worktree into before deleting it (gc_worktree_tombstone.sh).
REAPING_DIR = ".gc-worktree-reaping"


def tombstone_origin(path: str) -> str | None:
    """The slot a GC tombstone ``<parent>/.gc-worktree-reaping/<name>.<pid>.<epoch>`` was detached from, else None.
    Only an ASCII-digit ``.<pid>.<epoch>`` suffix names an origin, as in the sweep itself (hstack#5605)."""
    tomb = PurePosixPath(path)
    parts = tomb.name.rsplit(".", 2)
    if tomb.parent.name != REAPING_DIR or len(parts) != 3 or not parts[0]:
        return None
    if not all(part and part.isascii() and part.isdigit() for part in parts[1:]):
        return None
    return str(tomb.parent.parent / parts[0])


def _credited(path: str, created: set[str], new_claims: Mapping[str, int]) -> bool:
    """Whether a release or reap of ``path`` frees a tree the measure counted (see :func:`freed_since`)."""
    origin = tombstone_origin(path)
    if origin is not None:
        return new_claims.get(origin, 0) <= 1
    if path in created:
        created.discard(path)
        return False
    return True


def of_actor(event: Mapping[str, object], layout: Layout, actor: tuple[str, str]) -> bool:
    """Whether ``event`` is the actor's: its runtime, and its repo by the layout's name of any alias."""
    if str(event.get("runtime")) != actor[1]:
        return False
    return (layout_name(layout, str(event.get("repo") or "")) or event.get("repo")) == actor[0]
