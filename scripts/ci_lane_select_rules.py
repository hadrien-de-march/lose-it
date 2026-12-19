#!/usr/bin/env python3
"""The lane declarations the lane-selection engine decides over, and the decision.

``scripts/ci_lane_select.py`` is the CLI; this module owns WHAT a lane is at run
time and WHICH lanes a set of changed paths selects. It carries no repository's
layout: every lane name and path rule comes from ``.hstack.yaml: ci_lanes``,
which ``hstack sync`` validates (``hstack.ci_lanes``) and renders into the
workflow as JSON. The engine re-validates that JSON because a workflow is a file
a PR can edit; a malformed declaration is refused naming the file and the entry,
never read as "no lane".

THE DECISION, per lane (the ``hstack.ci_lanes`` dialect, via
``main_ci_policy.selects``): a lane is selected when AT LEAST ONE changed path is
selected by its ``paths`` — last matching pattern wins, a leading ``!`` negates,
a path matched by no pattern does not select it. Two changed-path kinds override
the patterns and select EVERY lane:

* a GATE FILE — the workflow that runs this selector, the config it was rendered
  from, the engine's own files. A PR must not narrow its own gate by editing it.
* a FULL-RUN request — no diff could be resolved (``workflow_dispatch``, a failed
  files API). The caller names the reason; it is printed, never guessed.

Donor: lose-it ``scripts/ci_lane_select.py`` (the Python port of its
``lane_select`` bash step). Only its generic decision survives here — the
ordered path rules, the empty-diff refusal and the full-run event ladder. Its
264 ``backend/`` rules are QTP's ``ci_lanes`` VALUES, not engine code.

Guard test: tests/test_ci_lane_select.py
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from main_ci_policy import selects  # noqa: E402

#: Equal to ``hstack.ci_lanes._LANE_NAME_RE`` (pinned by the guard test): a name
#: becomes a GitHub Actions job id and an output name.
LANE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
#: Equal to ``hstack.ci_lanes._MARKER_EXPR_RE``.
MARKER_EXPR_RE = re.compile(r"[A-Za-z0-9_ ()]*")
#: Equal to ``hstack.ci_lanes.LANE_PATH_RE``.
LANE_PATH_RE = re.compile(r"[A-Za-z0-9_./*!?\[\]{}@+,-]+")
LANE_KEYS = frozenset(
    {"name", "paths", "pytest_marker_expr", "shard_count", "timeout_floor_minutes", "runner_labels", "impact"}
)


class LaneSpecError(Exception):
    """The lane declarations could not be read; the message names file and entry."""


@dataclass(frozen=True)
class LaneRule:
    """One declared lane, as ``hstack.ci_lanes.LaneDeclaration`` renders it."""

    name: str
    paths: tuple[str, ...]
    pytest_marker_expr: str = ""
    shard_count: int = 1
    timeout_floor_minutes: int | None = None
    runner_labels: tuple[str, ...] | None = None
    #: Publish ``lane_<lane>_tests`` from the reverse-import closure (ci_test_impact.py).
    impact: bool = False


@dataclass(frozen=True)
class LaneDecision:
    """Whether one lane runs, and the first changed path (or reason) that decided it."""

    lane: LaneRule
    selected: bool
    why: str


def load_lanes(path: Path) -> tuple[LaneRule, ...]:
    """Read and validate the rendered ``ci_lanes`` JSON at ``path``."""

    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LaneSpecError(f"{path}: cannot read the lane declarations: {exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise LaneSpecError(f"{path}: must be a non-empty JSON list of lanes; got {raw!r}.")
    lanes = tuple(_lane(path, index, entry) for index, entry in enumerate(raw))
    names = [lane.name for lane in lanes]
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        raise LaneSpecError(f"{path}: lane names must be unique; duplicated: {', '.join(duplicated)}.")
    return lanes


def _lane(path: Path, index: int, entry: object) -> LaneRule:
    where = f"{path}: lane [{index}]"
    if not isinstance(entry, dict):
        raise LaneSpecError(f"{where} must be a JSON object; got {entry!r}.")
    unknown = sorted(str(key) for key in entry if key not in LANE_KEYS)
    if unknown:
        raise LaneSpecError(f"{where} has unknown keys {unknown}; known: {sorted(LANE_KEYS)}.")
    name = entry.get("name")
    if not isinstance(name, str) or not LANE_NAME_RE.fullmatch(name):
        raise LaneSpecError(f"{where}: `name` must match {LANE_NAME_RE.pattern}; got {name!r}.")
    marker = entry.get("pytest_marker_expr", "")
    if not isinstance(marker, str) or not MARKER_EXPR_RE.fullmatch(marker):
        raise LaneSpecError(f"{where} ({name}): `pytest_marker_expr` is not a marker expression: {marker!r}.")
    return LaneRule(
        name=name,
        paths=_paths(where, name, entry.get("paths")),
        pytest_marker_expr=marker,
        shard_count=_positive_int(where, name, "shard_count", entry.get("shard_count", 1)),
        timeout_floor_minutes=_optional_int(where, name, "timeout_floor_minutes", entry),
        runner_labels=_labels(where, name, entry.get("runner_labels")),
        impact=_bool(where, name, "impact", entry.get("impact", False)),
    )


def _bool(where: str, name: str, key: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise LaneSpecError(f"{where} ({name}): `{key}` must be true or false; got {value!r}.")
    return value


def _paths(where: str, name: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise LaneSpecError(f"{where} ({name}): `paths` must be a non-empty list of patterns; got {value!r}.")
    bad = [item for item in value if not isinstance(item, str) or not LANE_PATH_RE.fullmatch(item)]
    if bad:
        raise LaneSpecError(f"{where} ({name}): `paths` entries outside the ci_lanes dialect: {bad!r}.")
    patterns = tuple(str(item) for item in value)
    for pattern in patterns:
        try:
            selects((pattern,), "")
        except re.error as exc:
            raise LaneSpecError(f"{where} ({name}): pattern {pattern!r} is not a valid glob: {exc}.") from exc
    return patterns


def _positive_int(where: str, name: str, key: str, value: object) -> int:
    # ``bool`` is an ``int`` subclass; ``true`` shards is a typo, not a count.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise LaneSpecError(f"{where} ({name}): `{key}` must be an integer >= 1; got {value!r}.")
    return value


def _optional_int(where: str, name: str, key: str, entry: dict[object, object]) -> int | None:
    value = entry.get(key)
    return None if value is None else _positive_int(where, name, key, value)


def _labels(where: str, name: str, value: object) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
        raise LaneSpecError(f"{where} ({name}): `runner_labels` must be a non-empty list of labels; got {value!r}.")
    return tuple(str(item) for item in value)


def decide(
    lanes: Sequence[LaneRule],
    changed: Sequence[str],
    *,
    gate_files: frozenset[str] = frozenset(),
    full_run_reason: str = "",
) -> tuple[LaneDecision, ...]:
    """One :class:`LaneDecision` per lane, in declaration order.

    ``full_run_reason`` (non-empty) selects every lane without reading
    ``changed``. Otherwise an empty ``changed`` is refused: an empty diff must
    never silently select zero lanes (donor spec H11).
    """

    if full_run_reason:
        return tuple(LaneDecision(lane, True, f"full run: {full_run_reason}") for lane in lanes)
    if not changed:
        raise LaneSpecError(
            "the changed-file list is empty; refusing to silently skip every CI lane. Pass --full-run "
            "with the reason when no diff can be resolved."
        )
    gate_hit = next((path for path in changed if path in gate_files), "")
    if gate_hit:
        reason = f"{gate_hit} is part of the lane gate itself; a PR must not narrow its own gate"
        return tuple(LaneDecision(lane, True, reason) for lane in lanes)
    return tuple(_decide_one(lane, changed) for lane in lanes)


def _decide_one(lane: LaneRule, changed: Sequence[str]) -> LaneDecision:
    hit = next((path for path in changed if selects(lane.paths, path)), None)
    if hit is None:
        return LaneDecision(lane, False, f"none of the {len(changed)} changed path(s) matches its paths")
    return LaneDecision(lane, True, f"{hit} matches its paths")
