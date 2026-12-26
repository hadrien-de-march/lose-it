"""The ``push_spool`` block of ``.hstack.yaml``. Every key is optional and the block may be absent: the spool is on.

``hstack`` runs this same parser when it loads the config, so a typo stops the sync::

    push_spool:
      enabled: true             # false: `submit` refuses and `tick` starts nothing
      max_workers: 5            # pushes at once, one per branch; the push lane still caps the heavy phases
      stale_hours: 1            # the board FAILs on a request this old with no final result
      queue_p90_minutes: 15     # the board WARNs when one request in ten waits longer than this for a worker
      timezone: Europe/Paris    # what a person reads; stored times stay UTC
      notify:                   # who is told of a push that did not land; the room is the board's first room listener
        fallback_member: ops    # told when no other rule names a member (default: the member the spool posts as)
        also_to: []             # members told of every one
        sessions: {}            # a session id prefix -> member, the longest first
        branch_prefixes: {}     # a branch prefix -> member, the longest first

The repository is ``repo.github``. The spool's folder is ``~/.<repo.slug>/push-spool``, which
``$<repo.env_var_prefix>_PUSH_SPOOL_DIR`` moves. Standard library only, but for the YAML reader of :func:`load`.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

SECTION: Final = "push_spool"
CONFIG_NAME: Final = ".hstack.yaml"
KEYS: Final = frozenset({"enabled", "max_workers", "stale_hours", "queue_p90_minutes", "timezone", "notify"})
NOTIFY_KEYS: Final = frozenset({"fallback_member", "also_to", "sessions", "branch_prefixes"})
#: About 80 % of a worker's time is a wait for a CI runner (271 attempts measured in the reference consumer on
#: 2026-12-21), so five workers cost little here: the push lane caps the local work and the runners cap the rest.
DEFAULT_WORKERS: Final = 5
DEFAULT_STALE_HOURS: Final = 1.0
DEFAULT_QUEUE_P90_MINUTES: Final = 15.0
DEFAULT_TIMEZONE: Final = "Europe/Paris"
#: A room member as the hub accepts it; the operator is a person, never told by a machine that a push was refused.
_MEMBER: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
_OPERATOR: Final = "operator"
_REPO: Final = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SLUG: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_PREFIX: Final = re.compile(r"[A-Z][A-Z0-9_]*")


class SpoolConfigError(ValueError):
    """`.hstack.yaml` cannot give the spool its settings; the message names the file and the key."""


@dataclass(frozen=True)
class Notify:
    fallback_member: str | None = None
    also_to: tuple[str, ...] = ()
    sessions: tuple[tuple[str, str], ...] = ()
    branch_prefixes: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    max_workers: int = DEFAULT_WORKERS
    stale_hours: float = DEFAULT_STALE_HOURS
    queue_p90_minutes: float = DEFAULT_QUEUE_P90_MINUTES
    timezone: str = DEFAULT_TIMEZONE
    notify: Notify = Notify()


@dataclass(frozen=True)
class Repo:
    github: str
    slug: str
    prefix: str

    @property
    def folder_variable(self) -> str:
        return f"{self.prefix}_PUSH_SPOOL_DIR"

    def folder(self, home: Path, env: Mapping[str, str] | None = None) -> Path:
        moved = (os.environ if env is None else env).get(self.folder_variable, "").strip()
        return Path(moved) if moved else home / f".{self.slug}" / "push-spool"


def _mapping(where: str, raw: object, allowed: frozenset[str]) -> Mapping[object, object]:
    if not isinstance(raw, dict):
        raise SpoolConfigError(f"{where} must be a mapping, got {raw!r}")
    unknown = sorted(str(key) for key in raw if key not in allowed)
    if unknown:
        raise SpoolConfigError(f"{where} has unknown keys {unknown}; allowed: {sorted(allowed)}")
    return raw


def _member(where: str, raw: object) -> str:
    if not isinstance(raw, str) or not _MEMBER.fullmatch(raw) or raw == _OPERATOR:
        raise SpoolConfigError(f"{where} must name a room member other than `{_OPERATOR}`, got {raw!r}")
    return raw


def _prefixes(where: str, raw: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, dict) or not all(isinstance(key, str) and key for key in raw):
        raise SpoolConfigError(f"{where} must map non-empty prefixes to room members, got {raw!r}")
    pairs = [(str(key), _member(f"{where}.{key}", value)) for key, value in raw.items()]
    return tuple(sorted(pairs, key=lambda pair: (-len(pair[0]), pair[0])))


def _notify(where: str, raw: object) -> Notify:
    block = _mapping(where, raw, NOTIFY_KEYS)
    also = block.get("also_to", [])
    if not isinstance(also, list):
        raise SpoolConfigError(f"{where}.also_to must be a list of room members, got {also!r}")
    fallback = block.get("fallback_member")
    return Notify(None if fallback is None else _member(f"{where}.fallback_member", fallback),
                  tuple(_member(f"{where}.also_to[{index}]", item) for index, item in enumerate(also)),
                  _prefixes(f"{where}.sessions", block.get("sessions", {})),
                  _prefixes(f"{where}.branch_prefixes", block.get("branch_prefixes", {})))


def _positive(where: str, raw: object) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 0 < raw < float("inf"):
        raise SpoolConfigError(f"{where} must be a number above 0, got {raw!r}")
    return float(raw)


def _zone(where: str, raw: object) -> str:
    refusal = f"{where} must be a time zone such as {DEFAULT_TIMEZONE}, got {raw!r}"
    if not isinstance(raw, str) or not raw:
        raise SpoolConfigError(refusal)
    try:
        ZoneInfo(raw)
    except (ValueError, OSError, KeyError) as exc:  # ZoneInfoNotFoundError is a KeyError
        raise SpoolConfigError(refusal) from exc
    return raw


def parse(where: str, config: Mapping[object, object]) -> Settings:
    """The settings of a parsed ``.hstack.yaml``; ``where`` names the file in every error."""
    raw = config.get(SECTION)
    head = f"{where}: {SECTION}"
    block = _mapping(head, {} if raw is None else raw, KEYS)
    enabled, workers = block.get("enabled", True), block.get("max_workers", DEFAULT_WORKERS)
    if not isinstance(enabled, bool):
        raise SpoolConfigError(f"{head}.enabled must be true or false, got {enabled!r}")
    if not isinstance(workers, int) or isinstance(workers, bool) or workers < 1:
        raise SpoolConfigError(f"{head}.max_workers must be a whole number >= 1, got {workers!r}")
    return Settings(enabled, workers, _positive(f"{head}.stale_hours", block.get("stale_hours", DEFAULT_STALE_HOURS)),
                    _positive(f"{head}.queue_p90_minutes", block.get("queue_p90_minutes", DEFAULT_QUEUE_P90_MINUTES)),
                    _zone(f"{head}.timezone", block.get("timezone", DEFAULT_TIMEZONE)),
                    _notify(f"{head}.notify", block.get("notify", {})))


def repo_of(where: str, config: Mapping[object, object]) -> Repo:
    block = config.get("repo")
    values = block if isinstance(block, dict) else {}
    found: list[str] = []
    for key, shape in (("github", _REPO), ("slug", _SLUG), ("env_var_prefix", _PREFIX)):
        value = values.get(key)
        if not isinstance(value, str) or not shape.fullmatch(value):
            raise SpoolConfigError(f"{where}: repo.{key} must match {shape.pattern!r}, got {value!r}")
        found.append(value)
    return Repo(*found)


def find(start: Path) -> Path:
    """The nearest ``.hstack.yaml`` at or above ``start``."""
    for folder in (start, *start.parents):
        if (folder / CONFIG_NAME).is_file():
            return folder / CONFIG_NAME
    raise SpoolConfigError(f"no {CONFIG_NAME} at or above {start}: pass --config")


def load(path: Path) -> tuple[Settings, Repo]:
    try:
        import yaml

        config: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # PyYAML missing, the file missing or bad YAML: one answer, its cause named
        raise SpoolConfigError(f"{path}: cannot be read: {type(exc).__name__}: {exc}") from exc
    if not isinstance(config, dict):
        raise SpoolConfigError(f"{path}: is not a mapping")
    return parse(str(path), config), repo_of(str(path), config)
