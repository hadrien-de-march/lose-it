"""The ``kpi`` object of the rendered ``config.json``: how ``--kpi`` reads the board archive.

``hstack sync`` writes it from ``check_platform.kpi`` in ``.hstack.yaml`` (``hstack.check_platform_kpi``) only when a
knob differs from its default, so an absent object is every default, never a defect. A present one is validated
again here: a hand-edited render fails naming the key, never as a wrong answer. The scheduled archiver's keys
(``quota_floor_percent``, ``quiet_windows``, ``schedule_label``, ``weekly_max_age_days``) are optional, so a render
written before them still reads.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path

from check_platform.config import CONFIG_PATH, BoardConfigError

KEY = "kpi"
DEFAULT_GOAL_ROWS: tuple[tuple[str, str], ...] = (
    ("open programmes", "programmes_goal"), ("programmes in flight", "programmes_in_flight"),
    ("main quality on tip", "main_quality_on_tip"), ("main's shard proof", "main_pytest_proof_window"),
)
_NUMBERS = ("interval_minutes", "run_allowance_minutes", "readings")
#: Keys a render written before the scheduled archiver lacks; absent, each keeps its default.
_LATER = ("quota_floor_percent", "quiet_windows", "schedule_label", "weekly_max_age_days", "live_from")
_WINDOW_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)")
_CLOCK_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
#: The texts ``hstack sync`` accepts (``hstack.check_platform_kpi``; a test pins each pair equal): this reader may run
#: where the hstack package is not installed, so it carries its own copy.
_SCHEDULE_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,126}")
_ROW_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./:<>-]*")
_LABEL_RE = re.compile(r"[^\s|\x00-\x1f\x7f](?:[^|\x00-\x1f\x7f]*[^\s|\x00-\x1f\x7f])?")


@dataclass(frozen=True)
class KpiSettings:
    """The archive cadence ``--kpi`` grades staleness against, what its answer quotes, and how it is scheduled."""

    interval_minutes: int = 60
    run_allowance_minutes: int = 30
    readings: int = 4
    goal_rows: tuple[tuple[str, str], ...] = DEFAULT_GOAL_ROWS
    #: The scheduled archiver defers while a GitHub quota keeps less than this share of its hourly limit.
    quota_floor_percent: int = 25
    #: ``HH:MM-HH:MM`` windows of the board's zone in which no scheduled archive starts.
    quiet_windows: tuple[str, ...] = ()
    #: The launchd label ``--print-schedule`` writes; ``None``: derived from the repository's env-var prefix.
    schedule_label: str | None = None
    #: The ``archive_full_board_ran`` row FAILs past this age of the newest full online archive.
    weekly_max_age_days: int = 8
    #: ``HH:MM`` of the board's zone from which one scheduled run a day reads live; ``None``: none does.
    live_from: str | None = None


def _number(block: dict[str, object], key: str, path: Path) -> int:
    value = block.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise BoardConfigError(f"{path}: {KEY}.{key} must be a positive integer, got {value!r}")
    return value


def _goal_rows(block: dict[str, object], path: Path) -> tuple[tuple[str, str], ...]:
    raw = block.get("goal_rows")
    items: list[object] = list(raw) if isinstance(raw, list) else []
    rows = [(item["label"], item["row"]) for item in items if isinstance(item, dict) and set(item) == {"label", "row"}]
    valid = bool(rows) and len(rows) == len(items) and all(
        isinstance(label, str) and _LABEL_RE.fullmatch(label) and isinstance(row, str) and _ROW_RE.fullmatch(row)
        for label, row in rows)
    if not valid:
        raise BoardConfigError(f"{path}: {KEY}.goal_rows must be a non-empty list of {{label, row}} objects, the label "
                               f"printable text without `|`, the row a board row id, got {raw!r}")
    if len({row for _, row in rows}) != len(rows):
        raise BoardConfigError(f"{path}: {KEY}.goal_rows names a board row twice, got {raw!r}")
    return tuple((str(label), str(row)) for label, row in rows)


def _quiet_windows(block: dict[str, object], path: Path) -> tuple[str, ...]:
    raw = block.get("quiet_windows", [])
    items: list[object] = list(raw) if isinstance(raw, list) else []
    windows = tuple(item for item in items if isinstance(item, str))
    valid = isinstance(raw, list) and len(windows) == len(items) == len(set(windows)) and all(
        _WINDOW_RE.fullmatch(item) and item[:5] != item[6:] for item in windows)
    if not valid:
        raise BoardConfigError(f"{path}: {KEY}.quiet_windows must be a list of distinct HH:MM-HH:MM texts whose start "
                               f"and end differ, got {raw!r}")
    return windows


def _with_later_knobs(base: KpiSettings, block: dict[str, object], path: Path) -> KpiSettings:
    """The scheduled archiver's knobs, each validated when present; an absent key keeps its default."""
    floor = _number(block, "quota_floor_percent", path) if "quota_floor_percent" in block else base.quota_floor_percent
    if floor > 100:
        raise BoardConfigError(f"{path}: {KEY}.quota_floor_percent must be 1 to 100, got {floor!r}")
    days = _number(block, "weekly_max_age_days", path) if "weekly_max_age_days" in block else base.weekly_max_age_days
    label = block.get("schedule_label")
    if label is not None and (not isinstance(label, str) or not _SCHEDULE_LABEL_RE.fullmatch(label)):
        raise BoardConfigError(f"{path}: {KEY}.schedule_label must be a launchd label matching "
                               f"{_SCHEDULE_LABEL_RE.pattern!r} or null, got {label!r}")
    live_from = block.get("live_from")
    if live_from is not None and (not isinstance(live_from, str) or not _CLOCK_RE.fullmatch(live_from)):
        raise BoardConfigError(f"{path}: {KEY}.live_from must be an HH:MM text or null, got {live_from!r}")
    return replace(base, quota_floor_percent=floor, weekly_max_age_days=days,
                   live_from=live_from if isinstance(live_from, str) else None,
                   quiet_windows=_quiet_windows(block, path),
                   schedule_label=label if isinstance(label, str) else None)


def read_kpi(payload: dict[str, object], path: Path) -> KpiSettings:
    """The settings of a parsed render; an absent ``kpi`` key is every default, a present ``null`` is malformed."""
    if KEY not in payload:
        return KpiSettings()
    block = payload[KEY]
    if not isinstance(block, dict) or not {*_NUMBERS, "goal_rows"} <= set(block) <= {*_NUMBERS, "goal_rows", *_LATER}:
        raise BoardConfigError(f"{path}: {KEY} must be an object with {[*_NUMBERS, 'goal_rows']} and optionally "
                               f"{list(_LATER)}, got {block!r}")
    base = KpiSettings(interval_minutes=_number(block, "interval_minutes", path),
                       run_allowance_minutes=_number(block, "run_allowance_minutes", path),
                       readings=_number(block, "readings", path), goal_rows=_goal_rows(block, path))
    return _with_later_knobs(base, block, path)


def load(path: Path = CONFIG_PATH) -> KpiSettings:
    """The settings of the render at ``path``; an unreadable render raises :class:`BoardConfigError`."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BoardConfigError(f"{path}: cannot read the rendered board config ({exc}); re-run `hstack sync`") from exc
    if not isinstance(payload, dict):
        raise BoardConfigError(f"{path}: the rendered board config is not a JSON object")
    return read_kpi(payload, path)
