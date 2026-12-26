"""The ``merge_flow`` block of `.hstack.yaml`: the knobs of the ``merge_flow`` board section's rows.

Programme loseit-reference-2026-12, row a35. Read from the checkout the board runs in, the way the conflict notifier
reads ``conflict_notify`` (``conflict_notify_config``). Every key is optional and the block absent means the
defaults below; anything malformed raises :class:`MergeFlowConfigError` naming the file and the key, which the
guarded row turns into UNKNOWN, never a silent default::

    merge_flow:
      open_pr_bound: 10               # merge_flow_open_prs FAILs at this many open PRs or more (drafts count)
      green_to_merge_minutes: 10      # merge_flow_green_to_merge_latency FAILs when its p90 is above this
      dispatch_target_per_day: 3      # main_deploy_candidate_dispatches WARNs above this many not-success a day
      dispatch_classes:               # label -> ref (exact) or ref prefix (ending in `-` or `/`), in report order
        refresher tags: proof-refresh-
      post_merge:                     # absent: main_post_merge_shards is NA (no post-merge refresher declared)
        workflow: deploy-proof-refresher.yml
        job: "refresh main's shard proofs"
        needle: "deploy-proof-refresher: "
        max_age_hours: 18

The deploy branch (``branch`` of the deploy-evidence config) is always the first dispatch class.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

SECTION: Final = "merge_flow"
KEYS: Final = frozenset({"open_pr_bound", "green_to_merge_minutes", "dispatch_target_per_day", "dispatch_classes",
                         "post_merge"})
POST_MERGE_KEYS: Final = frozenset({"workflow", "job", "needle", "max_age_hours"})
#: The reference consumer's standing goal, "Merges flow: < 10 open PRs".
DEFAULT_OPEN_PR_BOUND: Final = 10
#: The reference's bound on the p90 from a verdict to its merge (its goal is 3 minutes).
DEFAULT_GREEN_TO_MERGE: Final = 10
#: The reference consumer's retro target: at most 3 not-success deploy-candidate dispatches a day.
DEFAULT_DISPATCH_TARGET: Final = 3
#: Three missed fires of a 6-hourly refresher.
DEFAULT_MAX_AGE_HOURS: Final = 18


class MergeFlowConfigError(ValueError):
    """`.hstack.yaml` cannot give the ``merge_flow`` rows their settings; the message names the file and the key."""


@dataclass(frozen=True)
class PostMerge:
    """The refresher whose newest graded job's verdict line ``main_post_merge_shards`` reads."""

    workflow: str
    job: str
    needle: str
    max_age_hours: int


@dataclass(frozen=True)
class Settings:
    open_pr_bound: int = DEFAULT_OPEN_PR_BOUND
    dispatch_target_per_day: int = DEFAULT_DISPATCH_TARGET
    dispatch_classes: tuple[tuple[str, str], ...] = ()
    post_merge: PostMerge | None = None
    green_to_merge_minutes: int = DEFAULT_GREEN_TO_MERGE


def _count(path: Path, where: str, raw: object, minimum: int) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < minimum:
        raise MergeFlowConfigError(f"{path}: {where} must be a whole number >= {minimum}, got {raw!r}")
    return raw


def _mapping(path: Path, where: str, raw: object, keys: frozenset[str]) -> Mapping[object, object]:
    if not isinstance(raw, dict):
        raise MergeFlowConfigError(f"{path}: {where} must be a mapping, got {raw!r}")
    unknown = sorted(str(key) for key in raw if key not in keys)
    if unknown:
        raise MergeFlowConfigError(f"{path}: {where} has unknown keys {unknown}; allowed: {sorted(keys)}")
    return raw


def _classes(path: Path, raw: object) -> tuple[tuple[str, str], ...]:
    where = f"{SECTION}.dispatch_classes"
    if raw is None:
        return ()
    if not isinstance(raw, dict) or not all(isinstance(k, str) and k and isinstance(v, str) and v
                                            for k, v in raw.items()):
        raise MergeFlowConfigError(f"{path}: {where} must map a label to a ref or ref prefix, got {raw!r}")
    return tuple((str(k), str(v)) for k, v in raw.items())


def _post_merge(path: Path, raw: object) -> PostMerge | None:
    if raw is None:
        return None
    where = f"{SECTION}.post_merge"
    block = _mapping(path, where, raw, POST_MERGE_KEYS)
    text = {key: block.get(key) for key in ("workflow", "job", "needle")}
    bad = sorted(key for key, value in text.items() if not (isinstance(value, str) and value.strip()))
    if bad:
        raise MergeFlowConfigError(f"{path}: {where} needs non-empty text for {bad}")
    age = _count(path, f"{where}.max_age_hours", block.get("max_age_hours", DEFAULT_MAX_AGE_HOURS), 1)
    return PostMerge(str(text["workflow"]), str(text["job"]), str(text["needle"]), age)


def parse(path: Path, config: Mapping[object, object]) -> Settings:
    """The settings a parsed `.hstack.yaml` declares; ``path`` names it in every error."""
    block = _mapping(path, SECTION, config.get(SECTION, {}), KEYS)
    return Settings(
        _count(path, f"{SECTION}.open_pr_bound", block.get("open_pr_bound", DEFAULT_OPEN_PR_BOUND), 1),
        _count(path, f"{SECTION}.dispatch_target_per_day",
               block.get("dispatch_target_per_day", DEFAULT_DISPATCH_TARGET), 0),
        _classes(path, block.get("dispatch_classes")), _post_merge(path, block.get("post_merge")),
        _count(path, f"{SECTION}.green_to_merge_minutes",
               block.get("green_to_merge_minutes", DEFAULT_GREEN_TO_MERGE), 1))


def _read(path: Path) -> dict[object, object]:
    """The `.hstack.yaml` at ``path``; a missing or unreadable file raises, naming it."""
    try:
        import yaml

        config: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # PyYAML missing, the file missing or bad YAML: one answer, with the cause named
        raise MergeFlowConfigError(f"{path}: cannot be read: {type(exc).__name__}: {exc}") from exc
    if not isinstance(config, dict):
        raise MergeFlowConfigError(f"{path}: is not a mapping")
    return config


def load(path: Path) -> Settings:
    """The settings of the `.hstack.yaml` at ``path``."""
    return parse(path, _read(path))


def declares_producer(path: Path) -> bool:
    """Whether the `.hstack.yaml` at ``path`` names its own ``deploy_evidence.producer_workflow``; without the key the
    rendered deploy-evidence config carries hstack's default name."""
    block = _read(path).get("deploy_evidence")
    return isinstance(block, dict) and "producer_workflow" in block
