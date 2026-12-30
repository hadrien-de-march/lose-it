"""What the drain works on: an open section, a batch of them, and one reading of every tracker."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

#: ``(tracker, parent PR, Source SHA)``: one open section.
Key = tuple[int, int, str]
#: How ``Reading.held`` names the author a section is left to; no builder shows for it yet.
AUTHOR: Final = "its author "
_FULL_SHA: Final = re.compile(r"[0-9a-fA-F]{40}")


class DrainError(RuntimeError):
    """The drain cannot answer or write; the message names the object and the cause."""


class SectionReadError(DrainError):
    """One tracker, section or builder cannot be read; the others still can."""


def tracker_name(tracker: int) -> str:
    return f"tracker #{tracker}, every section"


def section_name(tracker: int, parent: int) -> str:
    return f"tracker #{tracker}, section `## Parent #{parent}`"


@dataclass(frozen=True)
class OpenSection:
    tracker: int
    theme: str
    parent: int
    source_sha: str
    owner: str
    #: When its parent merged; the section's own post while the parent is open.
    aged_from: datetime
    parent_merged: bool
    #: The folder most of its findings sit in.
    place: str
    #: The text of each finding, in order; empty with ``unreadable`` set when they cannot be parsed.
    findings: tuple[str, ...]
    size: int
    unreadable: str = ""

    @property
    def key(self) -> Key:
        return self.tracker, self.parent, self.source_sha

    @property
    def full_sha(self) -> bool:
        """Whether a pickup claim can be keyed: it takes the whole 40-character SHA, never an abbreviation."""
        return _FULL_SHA.fullmatch(self.source_sha) is not None

    def sha_problem(self) -> str:
        return (f"{section_name(self.tracker, self.parent)}: Source SHA `{self.source_sha}` has "
                f"{len(self.source_sha)} characters, not the 40 a pickup claim needs, so its builder is unknown; read "
                f"the whole one with `git rev-parse {self.source_sha}`, then correct that comment's `**Source SHA:**` "
                "line")


@dataclass(frozen=True)
class Batch:
    """Sections of one theme and one owner that one follow-up pull request fixes."""

    theme: str
    owner: str
    sections: tuple[OpenSection, ...]

    @property
    def findings(self) -> int:
        return sum(len(section.findings) for section in self.sections)

    @property
    def size(self) -> int:
        return sum(section.size for section in self.sections)

    @property
    def oldest(self) -> datetime:
        return min(section.aged_from for section in self.sections)

    @property
    def keys(self) -> tuple[Key, ...]:
        return tuple(section.key for section in self.sections)


@dataclass(frozen=True)
class Reading:
    """Every open section that could be read, who builds each held one, and a line per tracker or section that could
    not: a count over ``sections`` is whole only while ``unread`` is empty."""

    sections: tuple[OpenSection, ...]
    held: Mapping[Key, str]
    unread: tuple[str, ...] = ()
    #: Open deferral trackers of one parent each, which this drain does not batch.
    per_parent: int = 0

    def malformed(self) -> list[OpenSection]:
        return [section for section in self.sections if not section.full_sha]

    def is_unread(self, key: Key) -> bool:
        """Whether *unread* names this section or its whole tracker: its absence then proves nothing."""
        names = (f"{tracker_name(key[0])}: ", f"{section_name(key[0], key[1])}: ")
        return any(line.startswith(names) for line in self.unread)

    def tracker_unread(self, tracker: int) -> bool:
        """Whether *unread* names *tracker* or any section of it: its open sections are then not all known."""
        return any(line.startswith(f"tracker #{tracker}, ") for line in self.unread)

    def free(self) -> list[OpenSection]:
        """The sections to plan: proven to have no builder."""
        return [section for section in self.sections if section.full_sha and section.key not in self.held]

    def left_out(self) -> list[str]:
        """What no batch holds although nobody is known to build it, with what is wrong."""
        return [*self.unread, *(section.sha_problem() for section in self.malformed() if section.key not in self.held)]
