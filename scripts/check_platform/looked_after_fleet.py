"""Row ``fleet_looked_after``: does every repository of the fleet have somebody looking after it?

Only on a board that lists the fleet (``check_platform.consumers``). For each listed repository:

* with ``looked_after_by: owner/name``, that repository's own ``check_platform.responsible_for`` must name it back:
  this board's own list, or the ``.hstack.yaml`` at ``origin/main`` of the other one's local checkout;
* without it, a Claude session must have worked in its checkout within :data:`SESSION_DAYS` days: the newest
  ``*.jsonl`` modification time in ``~/.claude/projects/<the checkout path, every character outside [A-Za-z0-9] as ->``.
  Only the times are read, never a transcript;
* and a repository this board's own ``responsible_for`` names must say so in its ``looked_after_by``.

WARN names each repository nobody looks after and each pair of declarations that disagree. UNKNOWN when a checkout or
a declaration could not be read; UNMEASURED on a host with no ``~/.claude/projects`` (a CI box). No GitHub call.
Sessions on another machine are not seen: a repository worked on only there needs a ``looked_after_by``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from check_platform import consumer_census as census
from check_platform.consumer_config import Consumer
from check_platform.consumers import checkout_path
from check_platform.context import Context
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

ROW: Final = "fleet_looked_after"
SESSION_DAYS: Final = 7
TARGET: Final = (f"every listed repository had its own session within {SESSION_DAYS} days, or is looked after by one "
                 "that names it back")
ACTION: Final = ("for each repository named, set `looked_after_by` on its check_platform.consumers entry and name "
                 "it in check_platform.responsible_for of the repository that looks after it")


@dataclass
class Census:
    """What the fleet pass found, one line per repository in each list."""

    own: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)


def newest_session(projects: Path, checkout: Path) -> float | None:
    """The newest transcript's modification time for sessions started in ``checkout``; ``None``: there is none."""
    times = [path.stat().st_mtime for root in {checkout, checkout.resolve()}
             for path in (projects / re.sub(r"[^A-Za-z0-9]", "-", str(root))).glob("*.jsonl")]
    return max(times, default=None)


def declared_by(text: str, what: str) -> frozenset[str]:
    """The repositories ``check_platform.responsible_for`` of a ``.hstack.yaml`` text names."""
    import yaml  # noqa: PLC0415 - only the board that lists the fleet reads another repository's YAML

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise MeasureError(f"read {what}", f"not readable YAML ({type(exc).__name__})") from None
    block = doc.get("check_platform") if isinstance(doc, dict) else None
    entries = (block.get("responsible_for") if isinstance(block, dict) else None) or []
    if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        raise MeasureError(f"read {what}", f"check_platform.responsible_for is not a list of mappings: {entries!r}")
    return frozenset(str(item.get("repo")) for item in entries)


def names_of(ctx: Context, keeper: str) -> frozenset[str]:
    """What ``keeper`` declares it looks after; a keeper this board does not list declares nothing readable."""
    if keeper == ctx.repo:
        return frozenset(entry.repo for entry in ctx.board.responsible_for)
    listed = next((consumer for consumer in ctx.board.consumers if consumer.repo == keeper), None)
    if listed is None:
        raise MeasureError(f"find {keeper} in check_platform.consumers", f"{keeper} is not a listed repository")
    root = checkout_path(listed, ctx.home)
    ref = f"origin/main:{census.HSTACK_YAML}"
    return declared_by(census.git_text(root, "show", ref), f"{root} {ref}")


def _grade(ctx: Context, projects: Path, consumer: Consumer, found: Census) -> None:
    """Put ``consumer`` in one list of ``found``."""
    keeper = consumer.looked_after_by
    if keeper is not None:
        if consumer.repo in names_of(ctx, keeper):
            found.kept.append(f"{consumer.repo} by {keeper}")
        else:
            found.problems.append(f"{consumer.repo}: {keeper.rsplit('/', 1)[-1]} does not name it back")
        return
    if any(entry.repo == consumer.repo for entry in ctx.board.responsible_for):
        found.problems.append(f"{consumer.repo}: named in {ctx.repo}'s responsible_for, but its entry has no "
                              "looked_after_by")
        return
    newest = newest_session(projects, checkout_path(consumer, ctx.home))
    days = None if newest is None else (ctx.now.timestamp() - newest) / 86400
    if days is not None and days <= SESSION_DAYS:
        found.own.append(consumer.repo)
    else:
        last = "no session on this host" if days is None else f"last session {days:.0f} days ago"
        found.problems.append(f"{consumer.repo}: nobody looks after it ({last})")


def build(ctx: Context, section: str) -> Row:
    projects = ctx.home / ".claude" / "projects"
    if not projects.is_dir():
        return Row(ROW, section, Status.UNMEASURED, f"{projects} does not exist: no session runs on this host", TARGET,
                   (), "read this row on the host where the sessions run")
    found = Census()
    for consumer in ctx.board.consumers:
        try:
            _grade(ctx, projects, consumer, found)
        except (MeasureError, census.NotMeasurable, OSError) as exc:
            found.unread.append(f"{consumer.repo}: not read: {exc}"[:300])
    value = f"{len(found.own)} with their own session, {len(found.kept)} looked after by another"
    lines = (*found.problems, *found.unread)
    if not lines:
        return Row(ROW, section, Status.PASS, value, TARGET)
    return Row(ROW, section, Status.UNKNOWN if found.unread else Status.WARN,
               f"{value}; {'; '.join(lines)}"[:VALUE_CHARS], TARGET, lines,
               f"{ACTION}{'; fix each read that failed' if found.unread else ''}")
