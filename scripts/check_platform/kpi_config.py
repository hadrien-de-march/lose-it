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
_LATER = ("quota_floor_percent", "quiet_windows", "schedule_label", "weekly_max_age_days")
_WINDOW_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)")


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


def _number(block: dict[str, object], key: str, path: Path) -> int:
    value = block.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise BoardConfigError(f"{path}: {KEY}.{key} must be a positive integer, got {value!r}")
    return value


def _goal_rows(block: dict[str, object], path: Path) -> tuple[tuple[str, str], ...]:
    raw = block.get("goal_rows")
    items: list[object] = list(raw) if isinstance(raw, list) else []
    rows = [(item.get("label"), item.get("row")) for item in items if isinstance(item, dict)]
    valid = bool(rows) and len(rows) == len(items) and all(
        isinstance(label, str) and label and isinstance(row, str) and row for label, row in rows)
    if not valid:
        raise BoardConfigError(f"{path}: {KEY}.goal_rows must be a non-empty list of {{label, row}} texts, got {raw!r}")
    return tuple((str(label), str(row)) for label, row in rows)


def _with_later_knobs(base: KpiSettings, block: dict[str, object], path: Path) -> KpiSettings:
    """The scheduled archiver's knobs, each validated when present; an absent key keeps its default."""
    floor = _number(block, "quota_floor_percent", path) if "quota_floor_percent" in block else base.quota_floor_percent
    if floor > 100:
        raise BoardConfigError(f"{path}: {KEY}.quota_floor_percent must be 1 to 100, got {floor!r}")
    days = _number(block, "weekly_max_age_days", path) if "weekly_max_age_days" in block else base.weekly_max_age_days
    raw = block.get("quiet_windows", [])
    windows: list[object] = list(raw) if isinstance(raw, list) else []
    if not isinstance(raw, list) or not all(isinstance(item, str) and _WINDOW_RE.fullmatch(item) for item in windows):
        raise BoardConfigError(f"{path}: {KEY}.quiet_windows must be a list of HH:MM-HH:MM texts, got {raw!r}")
    label = block.get("schedule_label")
    if label is not None and (not isinstance(label, str) or not label):
        raise BoardConfigError(f"{path}: {KEY}.schedule_label must be a text or null, got {label!r}")
    return replace(base, quota_floor_percent=floor, weekly_max_age_days=days,
                   quiet_windows=tuple(str(item) for item in windows),
                   schedule_label=label if isinstance(label, str) else None)


def read_kpi(payload: dict[str, object], path: Path) -> KpiSettings:
    """The settings of a parsed render; no ``kpi`` object is every default."""
    block = payload.get(KEY)
    if block is None:
        return KpiSettings()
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
