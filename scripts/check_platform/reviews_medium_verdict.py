"""What one Agent Review verdict body says of its MEDIUMs' classes, and how many findings it only re-posts."""

from __future__ import annotations

import re

from check_platform.rows import MeasureError

#: The class of a MEDIUM whose reviewer was asked for one and gave none of the list, as the verdict prints it.
UNLABELLED = "unlabelled"
#: What a MEDIUM of a verdict without the class line counts as: a reviewer that asks for classes always prints it.
NOT_ASKED = "not asked"
_NONE = "_none_"
#: The runner prints the line right above ``### DESIGN_CONFLICT (n)``, below its own notes and diagnostics sections.
_CLASSES = re.compile(r"^\*\*MEDIUM classes:\*\*(?P<ids>[^\n]*)\n\s*### DESIGN_CONFLICT \(\d+\)", re.MULTILINE)
_HEADING = re.compile(r"^### ", re.MULTILINE)
#: A previous round's finding the delta review re-posts (``reposted`` of ``agent-review.sh``), as a finding line prints
#: it. A line that only starts like one stays the reviewer's own.
_CARRIED = re.compile(r"^- \[[^\]]+\] `* ?Previous-round (HIGH|MEDIUM) \d+ \(verdict on [0-9a-f]{12}.*?\) is "
                      r"unresolved on this head \(", re.MULTILINE)


def classes_of(body: str) -> list[str] | None:
    """The class of each MEDIUM, in order; ``None`` for a verdict without the class line. A list, as a kept record
    holds it: :func:`from_record` reads a fresh record and a kept one the same way.

    Only the line right above the first findings section counts: a note or a finding that quotes one is never read."""
    line = _CLASSES.search(body)
    if line is None:
        return None
    ids = [part.strip() for part in line["ids"].split(",")]
    return [] if ids == [_NONE] else ids


def carried_of(body: str, severity: str) -> int:
    """How many findings of the verdict's ``severity`` section (``HIGH``, ``MEDIUM``) a previous round already
    counted at that severity."""
    sections = (part for part in _HEADING.split(body)[1:] if re.match(rf"{severity} \(\d+\)", part))
    return sum(_CARRIED.findall(section).count(severity) for section in sections)


def _carried(row: dict[str, object], key: str, total: str, where: str, *, bounded: bool) -> int:
    """A kept record's count of re-posted findings. ``bounded``: never more than the findings of its severity. The
    MEDIUM rows refuse their own excess, so that one verdict costs those two rows and not the whole section."""
    carried, found = row.get(key), row.get(total)
    if type(carried) is not int or type(found) is not int or carried < 0 or (bounded and carried > found):
        raise MeasureError("read a kept review record", f"{where} has {key} {carried!r} and {total} {found!r}, not "
                           "a count of re-posted findings within the findings of that severity")
    return carried


def from_record(row: dict[str, object], where: str) -> tuple[tuple[str, ...] | None, int, int]:
    """The classes, the re-posted MEDIUMs and the re-posted HIGHs of a kept review record; a malformed one is a
    named failure."""
    classes = row.get("classes", False)
    listed = isinstance(classes, list) and all(isinstance(item, str) for item in classes)
    if not (classes is None or listed):
        raise MeasureError("read a kept review record", f"{where} has classes {classes!r}, not a list of class ids "
                           "(or null)")
    return (tuple(str(item) for item in classes) if isinstance(classes, list) else None,
            _carried(row, "carried", "medium", where, bounded=False),
            _carried(row, "carried_high", "high", where, bounded=True))
