"""The ``scheduled_jobs`` block of `.hstack.yaml`: what the ``scheduled_job/<label>`` rows and the row
``host_launchd_background`` cannot read from a plist.

Every key is optional, and without the block every scheduled job of the repository is graded by its own plist::

    scheduled_jobs:
      required: [com.example.nightly]            # FAILs when it is not installed on this host
      ok_exits: {com.example.weekly: [0, 1]}     # the exit codes that say the job did its work (default: 0)
      period_hours: {com.example.weekly: 168}    # launchd starts it more often than its own calendar runs it
      label_prefix: com.example.                 # every job named so is this repository's, wherever its program lies
      background_by_design: [com.example.sampler]  # it must yield to all other work: launchd's Background class

Anything malformed raises :class:`MeasureError` naming the file and the key, never a silent default.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Final

from check_platform.rows import MeasureError

SECTION: Final = "scheduled_jobs"
KEYS: Final = frozenset({"required", "ok_exits", "period_hours", "label_prefix", "background_by_design"})
#: Two names at least, and the dot that ends the last: `com.` alone would read every job of the machine.
LABEL_PREFIX: Final = re.compile(r"[\w-]+(\.[\w-]+)+\.")
MAX_HOURS: Final = 366 * 24


@dataclass(frozen=True)
class Settings:
    required: tuple[str, ...] = ()
    ok_exits: Mapping[str, frozenset[int]] = field(default_factory=dict)
    period: Mapping[str, timedelta] = field(default_factory=dict)
    background_by_design: tuple[str, ...] = ()
    label_prefix: str | None = None


def _refuse(path: Path, why: str) -> MeasureError:
    return MeasureError(f"read {path}", f"{SECTION}{why}")


def _mapping(path: Path, key: str, raw: object) -> Mapping[str, object]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not all(isinstance(label, str) and label for label in raw):
        raise _refuse(path, f".{key} must map a job label to its value, got {raw!r}")
    return raw


def _labels(path: Path, key: str, raw: object) -> tuple[str, ...]:
    labels = [] if raw is None else raw
    if not isinstance(labels, list) or not all(isinstance(label, str) and label for label in labels):
        raise _refuse(path, f".{key} must be a list of job labels, got {labels!r}")
    if len(set(labels)) != len(labels):
        raise _refuse(path, f".{key} names a job twice: {labels!r}")
    return tuple(labels)


def _label_prefix(path: Path, raw: object) -> str | None:
    if raw is not None and not (isinstance(raw, str) and LABEL_PREFIX.fullmatch(raw)):
        raise _refuse(path, f".label_prefix must be like `com.example.`, got {raw!r}")
    return raw


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def parse(path: Path, raw: object) -> Settings:
    """The settings of the block ``raw``; ``path`` names the file in every refusal."""
    if raw is None:
        return Settings()
    if not isinstance(raw, dict) or set(raw) - KEYS:
        raise _refuse(path, f" must be a mapping with only the keys {sorted(KEYS)}, got {raw!r}")
    exits, periods = {}, {}
    for label, codes in _mapping(path, "ok_exits", raw.get("ok_exits")).items():
        if not isinstance(codes, list) or not codes or not all(type(code) is int for code in codes):
            raise _refuse(path, f".ok_exits.{label} must be a non-empty list of exit codes, got {codes!r}")
        exits[label] = frozenset(codes)
    for label, hours in _mapping(path, "period_hours", raw.get("period_hours")).items():
        if not _is_number(hours) or not 0 < float(str(hours)) <= MAX_HOURS:
            raise _refuse(path, f".period_hours.{label} must be a number of hours from 0 to a year, got {hours!r}")
        periods[label] = timedelta(hours=float(str(hours)))
    return Settings(_labels(path, "required", raw.get("required")), exits, periods,
                    _labels(path, "background_by_design", raw.get("background_by_design")),
                    _label_prefix(path, raw.get("label_prefix")))


def load(path: Path) -> Settings:
    """The settings of the `.hstack.yaml` at ``path``."""
    try:
        import yaml  # only the rows that read the block need PyYAML

        config: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # PyYAML missing, the file missing or bad YAML: one answer, with the cause named
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(config, dict):
        raise MeasureError(f"read {path}", "it is not a mapping")
    return parse(path, config.get(SECTION))
