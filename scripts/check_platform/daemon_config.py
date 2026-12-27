"""The rendered ``daemons`` entries of ``config.json`` (``check_platform.daemons``)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

#: What a ``daemons`` entry grades (hstack#4408): the merge janitor's ticks, or another unit's exit and result.
DAEMON_KINDS = ("merge-janitor", "unit")


@dataclass(frozen=True)
class Daemon:
    """One launchd unit the ``daemons`` section grades (``check_platform.daemons``)."""

    label: str
    kind: str
    #: The log the unit writes: an absolute or ``~/`` path.
    log: str
    #: ``merge-janitor``: its ``StartInterval``; a finished tick older than 3 of them FAILs. ``None`` for a unit.
    interval_seconds: int | None = None
    #: ``unit``: the regular expression its result lines match. ``None`` for the merge janitor.
    result_pattern: str | None = None
    #: ``unit``, optional: the line that names what a FAIL is about (``daemons.detail_since_success``).
    detail_pattern: str | None = None


def _daemon(item: dict[object, object], path: Path, error: type[Exception]) -> Daemon:
    """One entry of the RENDERED ``daemons`` list, never the ``.hstack.yaml`` knob itself.

    ``hstack sync`` resolved the knob's defaults (``kind: unit``, the default ``result_pattern``) and checked
    the pattern when it wrote this file (``hstack.check_platform_daemons``), so every field is explicit here
    and a missing one is a defect of the file. The pattern is compiled again (#4437): a hand-edited render then
    fails at load, naming its entry, instead of turning into an UNKNOWN row at grading time.
    """
    label, kind, log = item.get("label"), item.get("kind"), item.get("log")
    interval, pattern = item.get("interval_seconds"), item.get("result_pattern")
    valid = (isinstance(label, str) and bool(label) and kind in DAEMON_KINDS and isinstance(log, str) and bool(log)
             and (interval is None or (isinstance(interval, int) and not isinstance(interval, bool) and interval > 0))
             and (pattern is None or isinstance(pattern, str)))
    janitor = kind == "merge-janitor"
    if not valid or janitor != (interval is not None) or janitor == (pattern is not None):
        raise error(f"{path}: a 'daemons' entry needs a text 'label' and 'log', a 'kind' of "
                    f"{list(DAEMON_KINDS)}, an 'interval_seconds' for a merge-janitor only and a "
                    f"'result_pattern' for a unit only; got {item!r}")
    if isinstance(pattern, str):
        try:
            re.compile(pattern)
        except re.error as exc:
            raise error(f"{path}: the 'daemons' entry {label!r} has a 'result_pattern' {pattern!r} "
                        f"that is not a regular expression ({exc})") from exc
    return Daemon(str(label), str(kind), str(log), interval if isinstance(interval, int) else None,
                  pattern if isinstance(pattern, str) else None, _detail_pattern(item, path, error))


def _detail_pattern(item: dict[object, object], path: Path, error: type[Exception]) -> str | None:
    """A unit's optional ``detail_pattern``; absent (a render older than it, or none declared) is none."""
    detail = item.get("detail_pattern")
    if detail is None:
        return None
    if not isinstance(detail, str) or not detail or item.get("kind") != "unit":
        raise error(f"{path}: the 'daemons' entry {item.get('label')!r} has a 'detail_pattern' "
                    f"{detail!r}: it must be a non-empty regular expression of a 'unit' entry")
    try:
        re.compile(detail)
    except re.error as exc:
        raise error(f"{path}: the 'daemons' entry {item.get('label')!r} has a 'detail_pattern' "
                    f"{detail!r} that is not a regular expression ({exc})") from exc
    return detail


def read_daemons(payload: dict[str, object], path: Path, error: type[Exception]) -> tuple[Daemon, ...]:
    """``daemons``: a list of unit objects; absent (a render older than hstack#4408) is none."""
    raw = payload.get("daemons", [])
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise error(f"{path}: 'daemons' must be a list of objects, got {raw!r}")
    return tuple(_daemon(item, path, error) for item in raw)
