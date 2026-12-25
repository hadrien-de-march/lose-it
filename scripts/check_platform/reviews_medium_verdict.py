"""What one Agent Review verdict body says about its MEDIUMs: their classes, and how many it only re-posts."""

from __future__ import annotations

import re

from check_platform.rows import MeasureError

#: The class of a MEDIUM the reviewer gave none, as the verdict prints it; a verdict without the line counts here too.
UNLABELLED = "unlabelled"
_NONE = "_none_"
#: The runner prints the line right above ``### DESIGN_CONFLICT (n)``, below its own notes and diagnostics sections.
_CLASSES = re.compile(r"^\*\*MEDIUM classes:\*\*(?P<ids>[^\n]*)\n\s*### DESIGN_CONFLICT \(\d+\)", re.MULTILINE)
_HEADING = re.compile(r"^### ", re.MULTILINE)
_MEDIUM = re.compile(r"MEDIUM \(\d+\)")
#: A previous round's MEDIUM the delta review re-posts (``reposted`` of ``agent-review.sh``), as a finding line prints
#: it. A line that only starts like one stays the reviewer's own.
_CARRIED = re.compile(r"^- \[[^\]]+\] `* ?Previous-round MEDIUM \d+ \(verdict on [0-9a-f]{12}.*?\) is unresolved on "
                      r"this head \(", re.MULTILINE)


def classes_of(body: str) -> list[str] | None:
    """The class of each MEDIUM, in order; ``None`` for a verdict without the class line. A list, as a kept record
    holds it: :func:`from_record` reads a fresh record and a kept one the same way.

    Only the line right above the first findings section counts: a note or a finding that quotes one is never read."""
    line = _CLASSES.search(body)
    if line is None:
        return None
    ids = [part.strip() for part in line["ids"].split(",")]
    return [] if ids == [_NONE] else ids


def carried_of(body: str) -> int:
    """How many MEDIUMs of the verdict a previous round already counted."""
    return sum(len(_CARRIED.findall(section)) for section in _HEADING.split(body)[1:] if _MEDIUM.match(section))


def from_record(row: dict[str, object], where: str) -> tuple[tuple[str, ...] | None, int]:
    """Both readings from a kept review record; a malformed one is a named failure."""
    classes, carried = row.get("classes", False), row.get("carried")
    listed = isinstance(classes, list) and all(isinstance(item, str) for item in classes)
    if not (classes is None or listed) or isinstance(carried, bool) or not isinstance(carried, int) or carried < 0:
        raise MeasureError("read a kept review record", f"{where} has classes {classes!r} and carried {carried!r}, "
                           "not a list of class ids (or null) and a count")
    return (tuple(str(item) for item in classes) if isinstance(classes, list) else None), carried
