"""The ``scheduled_jobs`` block of `.hstack.yaml`: what the ``scheduled_job/<label>`` rows cannot read from a plist.

Every key is optional, and without the block every scheduled job of the repository is graded by its own plist::

    scheduled_jobs:
      required: [com.example.nightly]            # FAILs when it is not installed on this host
      ok_exits: {com.example.weekly: [0, 1]}     # the exit codes that say the job did its work (default: 0)
      period_hours: {com.example.weekly: 168}    # launchd starts it more often than its own calendar runs it

Anything malformed raises :class:`MeasureError` naming the file and the key, never a silent default.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Final

from check_platform.rows import MeasureError

SECTION: Final = "scheduled_jobs"
KEYS: Final = frozenset({"required", "ok_exits", "period_hours"})
MAX_HOURS: Final = 366 * 24


@dataclass(frozen=True)
class Settings:
    required: tuple[str, ...] = ()
    ok_exits: Mapping[str, frozenset[int]] = field(default_factory=dict)
    period: Mapping[str, timedelta] = field(default_factory=dict)


def _refuse(path: Path, why: str) -> MeasureError:
    return MeasureError(f"read {path}", f"{SECTION}{why}")


def _mapping(path: Path, key: str, raw: object) -> Mapping[str, object]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not all(isinstance(label, str) and label for label in raw):
        raise _refuse(path, f".{key} must map a job label to its value, got {raw!r}")
    return raw


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def parse(path: Path, raw: object) -> Settings:
    """The settings of the block ``raw``; ``path`` names the file in every refusal."""
    if raw is None:
        return Settings()
    if not isinstance(raw, dict) or set(raw) - KEYS:
        raise _refuse(path, f" must be a mapping with only the keys {sorted(KEYS)}, got {raw!r}")
    required = [] if raw.get("required") is None else raw["required"]
    if not isinstance(required, list) or not all(isinstance(label, str) and label for label in required):
        raise _refuse(path, f".required must be a list of job labels, got {required!r}")
    if len(set(required)) != len(required):
        raise _refuse(path, f".required names a job twice: {required!r}")
    exits, periods = {}, {}
    for label, codes in _mapping(path, "ok_exits", raw.get("ok_exits")).items():
        if not isinstance(codes, list) or not codes or not all(type(code) is int for code in codes):
            raise _refuse(path, f".ok_exits.{label} must be a non-empty list of exit codes, got {codes!r}")
        exits[label] = frozenset(codes)
    for label, hours in _mapping(path, "period_hours", raw.get("period_hours")).items():
        if not _is_number(hours) or not 0 < float(str(hours)) <= MAX_HOURS:
            raise _refuse(path, f".period_hours.{label} must be a number of hours from 0 to a year, got {hours!r}")
        periods[label] = timedelta(hours=float(str(hours)))
    return Settings(tuple(required), exits, periods)


def load(path: Path) -> Settings:
    """The settings of the `.hstack.yaml` at ``path``."""
    try:
        import yaml  # noqa: PLC0415 - only the rows that read the block need PyYAML

        config: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # PyYAML missing, the file missing or bad YAML: one answer, with the cause named
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(config, dict):
        raise MeasureError(f"read {path}", "it is not a mapping")
    return parse(path, config.get(SECTION))
