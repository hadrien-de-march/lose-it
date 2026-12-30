"""What the drain prints and writes: a builder's prompt, the plan's table and JSON, the room post."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Final
from zoneinfo import ZoneInfo

from .batches import batch_place, density, estimate
from .config import Settings
from .decide import Queued, batch_id
from .model import AUTHOR, Batch, Key, OpenSection, Reading

COMMAND: Final = "python3 scripts/followup_drain"
PROCEDURE: Final = '`.claude/commands/own-pr.md`, "MEDIUM-Deferral Workflow"'


def local(at: datetime, zone: ZoneInfo) -> str:
    return f"{at.astimezone(zone):%Y-%m-%d %H:%M} {zone.key.rpartition('/')[2].replace('_', ' ')}"


def _pickup(section: OpenSection, repo: str) -> str:
    return (f"python3 scripts/check_deferral_duplicate.py --repo {repo} --pr {section.parent} --head "
            f"{section.source_sha} --resolving {section.tracker}")


def branch_of(batch: Batch) -> str:
    """The branch a builder pushes first: it holds the number of every tracker of the batch, so each other plan sees
    the builder of each section."""
    trackers = sorted({section.tracker for section in batch.sections})
    return f"fix/{'-'.join(map(str, trackers))}-followup-{batch_id(batch)}"


def _closing(settings: Settings) -> str:
    """How the pull request closes its trackers."""
    if not settings.whole_trackers:
        return ("For each tracker write `Fixes #N` only when it is sealed and this pull request names every open "
                "section of it, else `Refs #N` and a `Partial:` line.")
    return ("Each tracker closes only when this pull request names every open section of it: the review here ticks no "
            "section of a partial one. Read each tracker again before you open the pull request, fix and name a "
            "section posted since, seal the tracker, and write `Fixes #N` for it.")


def prompt(batch: Batch, effort: str, repo: str, settings: Settings) -> str:
    """A builder's launch prompt."""
    name, trackers = batch_id(batch), sorted({section.tracker for section in batch.sections})
    unreadable = [f"- parent #{s.parent} (tracker #{s.tracker}): {s.unreadable}"
                  for s in batch.sections if s.unreadable]
    lines = [
        f"# Follow-up batch {name}: {batch.theme} / {batch.owner} / {batch_place(batch)}", "",
        "Task class: critical", f"Effort: {effort}",
        f"Findings: {batch.findings} in {len(batch.sections)} section(s), {batch.size} bytes; estimated "
        f"{estimate(batch, settings.launch_percent):.3f} % AI.",
        "Trackers: " + ", ".join(f"#{number}" for number in trackers), "",
        "1. Take the batch, unless your launcher did; stop when somebody else has it:",
        f"   {COMMAND} take {name} --by <your session>",
        "2. In a claimed worktree, run each pickup check and stop on a refusal:",
        *(f"   {_pickup(section, repo)}" for section in batch.sections),
        f"3. Before the first edit, push the branch `{branch_of(batch)}`: until your pull request is open, its name is",
        "   what tells every other session that these sections are taken.",
        f"4. Fix every finding at its cause with a guard test, as {PROCEDURE} says.", "",
        "The pull request body carries, alone on its line:",
        "Sections: " + ", ".join(f"#{parent}" for parent in dict.fromkeys(s.parent for s in batch.sections)),
        _closing(settings),
    ]
    rule = settings.owner_rules.get(batch.owner)
    if rule:
        lines += ["", rule]
    if unreadable:
        lines += ["", "Findings the reader could not parse; read them in the tracker:", *unreadable]
    return "\n".join(lines) + "\n"


def table(batches: Sequence[Batch], percent: float, now: datetime) -> list[str]:
    lines = ["| # | batch | theme | owner | place | sections | findings | KB | est AI % | findings/AI % | oldest d |",
             "|---:|---|---|---|---|---:|---:|---:|---:|---:|---:|"]
    for rank, batch in enumerate(batches, start=1):
        age = (now - batch.oldest).total_seconds() / 86400
        lines.append(f"| {rank} | {batch_id(batch)} | {batch.theme} | {batch.owner} | {batch_place(batch)} | "
                     f"{len(batch.sections)} | {batch.findings} | {batch.size / 1000:.1f} | "
                     f"{estimate(batch, percent):.3f} | {density(batch, percent):.0f} | {age:.1f} |")
    return lines


def summary(reading: Reading, batches: Sequence[Batch], queued: int, waits: Sequence[str]) -> str:
    planned = sum(len(batch.sections) for batch in batches)
    tail = f"; {len(waits)} tracker(s) with free sections that wait" if waits else ""
    tail += f"; {reading.per_parent} open tracker(s) of one parent each are not batched" if reading.per_parent else ""
    authors = sum(holder.startswith(AUTHOR) for holder in reading.held.values())
    left = f"{authors} left to their authors, " if authors else ""
    return (f"{len(reading.sections)} open section(s): {len(reading.held) - authors} with a builder, {left}"
            f"{queued} in a queued batch, "
            f"{planned} in {len(batches)} batch(es) to queue{tail}")


def held_lines(reading: Reading) -> list[str]:
    return [f"- tracker #{tracker}, parent #{parent}: {holder}"
            for (tracker, parent, _sha), holder in sorted(reading.held.items())]


def plan_json(reading: Reading, batches: Sequence[Batch], queued: Mapping[Key, str], waits: Sequence[str],
              percent: float, now: datetime, authors: Sequence[str] = ()) -> str:
    """The plan as JSON; *queued* is the batch each section waits in, or was left out of by a partial pickup, and
    *authors* what is said of the sections left to their authors."""
    held = [{"tracker": t, "parent": p, "source_sha": sha, "holder": who} for (t, p, sha), who
            in sorted(reading.held.items())]
    kept = [{"tracker": t, "parent": p, "source_sha": sha, "batch_id": name} for (t, p, sha), name
            in sorted(queued.items())]
    rows = [{"rank": rank, "batch_id": batch_id(b), "theme": b.theme, "owner": b.owner, "place": batch_place(b),
             "findings": b.findings, "bytes": b.size, "estimated_percent": estimate(b, percent),
             "sections": [{"tracker": s.tracker, "parent": s.parent, "source_sha": s.source_sha} for s in b.sections]}
            for rank, b in enumerate(batches, start=1)]
    return json.dumps({"generated_at": now.isoformat(), "launch_percent": percent,
                       "open_sections": len(reading.sections), "held": held, "queued": kept,
                       "left_out": reading.left_out(), "waiting": list(waits), "authors": list(authors),
                       "per_parent_trackers": reading.per_parent, "batches": rows}, indent=1)


def room_text(new: Sequence[tuple[Queued, Batch]], now: datetime, zone: ZoneInfo) -> str:
    """A headline, one paragraph per batch, the time."""
    items = []
    for entry, batch in new:
        parents = ", ".join(f"#{section.parent}" for section in batch.sections)
        items.append(f"🟢 {batch.theme} / {batch_place(batch)}, owner {batch.owner}: {len(batch.sections)} section(s), "
                     f"{batch.findings} finding(s), parents {parents}\n{entry.effort} effort, "
                     f"`{COMMAND} take {entry.batch_id} --by <your session>`")
    return "\n\n".join([f"📥 {len(new)} follow-up batch(es) ready for a builder", *items, f"⏱ {local(now, zone)}"])


def author_text(sections: Sequence[OpenSection], repo: str, author_hours: int, now: datetime, zone: ZoneInfo) -> str:
    """The one line to an author: a headline, one paragraph per section with its pickup command, the time."""
    items = [f"🟡 #{one.parent} merged with {len(one.findings) or 'unparsed'} finding(s) open on tracker #{one.tracker}"
             f"; no repair shows yet.\nYours until {local(one.aged_from + timedelta(hours=author_hours), zone)}, then "
             f"anybody's.\n`{_pickup(one, repo)}`" for one in sections]
    return "\n\n".join([f"📎 {len(items)} list(s) of postponed findings from your own pull requests", *items,
                        f"⏱ {local(now, zone)}"])
