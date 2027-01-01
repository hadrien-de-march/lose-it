"""The ``github_growth`` block of `.hstack.yaml`: the knobs of the ``github`` board section.

Programme qtp-reference-2026-12, row n16. Read from the checkout the board runs in, as ``merge_flow_config`` reads
``merge_flow``. Every key is optional and the block absent means the defaults below; anything malformed raises
:class:`GithubGrowthConfigError` naming the file and the key, which makes the section ONE UNKNOWN row, never a silent
default::

    github_growth:
      enabled: true                # false: the section is one NA row and reads nothing
      artifact_storage_mb: 500     # the account's artifact storage, 500 on GitHub's Free plan
      dead_branches_warn: 500      # github_branches WARNs at this many branches no work hangs on
      watched_thread: 1234         # an issue or PR whose comments are paced to GitHub's cap; absent: none
      kept_branches: [release/*]   # branches ``scripts/dead_branches.py`` never deletes: names or shell patterns
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

KEY: Final = "github_growth"
KEYS: Final = frozenset({"enabled", "artifact_storage_mb", "dead_branches_warn", "watched_thread", "kept_branches"})


class GithubGrowthConfigError(ValueError):
    """`.hstack.yaml` cannot give the ``github`` section its settings; the message names the file and the key."""


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    #: The Free plan's 500 MB. It is shared by every repository of the account; the section reads one of them.
    artifact_storage_mb: int = 500
    #: UNVALIDATED: a board choice, no ruling.
    dead_branches_warn: int = 500
    watched_thread: int | None = None
    kept_branches: tuple[str, ...] = ()


def _positive(path: Path, block: Mapping[object, object], key: str, default: int | None) -> int | None:
    if key not in block:  # a key left empty is malformed, not absent: it would switch its check off unseen
        return default
    value = block[key]
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise GithubGrowthConfigError(f"{path}: {KEY}.{key} must be a whole number >= 1, got {value!r}")
    return value


def _names(path: Path, block: Mapping[object, object], key: str) -> tuple[str, ...]:
    value = block.get(key, [])
    if not isinstance(value, list) or not all(isinstance(name, str) and name.strip() for name in value):
        raise GithubGrowthConfigError(f"{path}: {KEY}.{key} must be a list of branch names, got {value!r}")
    return tuple(value)


def parse(path: Path, config: Mapping[object, object]) -> Settings:
    """The settings a parsed `.hstack.yaml` declares; ``path`` names it in every error."""
    block = config.get(KEY, {})
    if not isinstance(block, dict):
        raise GithubGrowthConfigError(f"{path}: {KEY} must be a mapping, got {block!r}")
    unknown = sorted(str(key) for key in block if key not in KEYS)
    if unknown:
        raise GithubGrowthConfigError(f"{path}: {KEY} has unknown keys {unknown}; allowed: {sorted(KEYS)}")
    enabled = block.get("enabled", True)
    if not isinstance(enabled, bool):
        raise GithubGrowthConfigError(f"{path}: {KEY}.enabled must be true or false, got {enabled!r}")
    storage = _positive(path, block, "artifact_storage_mb", Settings.artifact_storage_mb)
    dead = _positive(path, block, "dead_branches_warn", Settings.dead_branches_warn)
    assert storage is not None and dead is not None  # their defaults are numbers
    return Settings(enabled, storage, dead, _positive(path, block, "watched_thread", None),
                    _names(path, block, "kept_branches"))


def load(path: Path) -> Settings:
    """The settings of the `.hstack.yaml` at ``path``; a missing or unreadable file raises, naming it."""
    try:
        import yaml

        config: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # PyYAML missing, the file missing or bad YAML: one answer, with the cause named
        raise GithubGrowthConfigError(f"{path}: cannot be read: {type(exc).__name__}: {exc}") from exc
    if not isinstance(config, dict):
        raise GithubGrowthConfigError(f"{path}: is not a mapping")
    return parse(path, config)
