"""The ``conflict_notify`` section of `.hstack.yaml`: who hears about a conflicting PR, and after how long.

Read from the checkout the notifier runs in (the merge janitor's clone of the base branch), never from a PR head.
Every key is optional; the section absent means the defaults below, and anything malformed raises
:class:`NotifyConfigError` naming the file and the key, never a silent default::

    conflict_notify:
      enabled: true                 # default true; false makes the notifier print "off" and do nothing
      min_age_minutes: 15           # a conflict younger than this is not reported yet
      fallback_member: platform     # the room member told when no owner is provable (default: the sender)
      worktree_roots:               # a worktree path COMPONENT -> room member, checked first
        CodexWorktrees: codex
      worktree_prefixes:            # a worktree directory-name prefix -> room member, longest first
        platform-: platform

The janitor's GitHub account is ``repo.github_login`` (else the owner part of ``repo.github``), the time zone of the
text is ``merge_janitor.timezone`` (default ``Europe/Paris``), and the shared checkout whose writer leases and
worktrees name the owner is ``$<repo.env_var_prefix>_REPO``. When neither names one, the session that pushed the
conflicting head does, and ``push_spool.notify`` names its member.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

SECTION: Final = "conflict_notify"
KEYS: Final = frozenset({"enabled", "min_age_minutes", "fallback_member", "worktree_roots", "worktree_prefixes"})
DEFAULT_MIN_AGE_MINUTES: Final = 15
DEFAULT_TIMEZONE: Final = "Europe/Paris"


class NotifyConfigError(ValueError):
    """`.hstack.yaml` cannot give the notifier its settings; the message names the file and the key."""


@dataclass(frozen=True)
class Settings:
    enabled: bool
    min_age_minutes: int
    fallback_member: str | None
    roots: tuple[tuple[str, str], ...]
    prefixes: tuple[tuple[str, str], ...]
    janitor_login: str
    timezone: str
    env_var_prefix: str
    github: str


def _names(path: Path, key: str, raw: object, component: bool) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    good = isinstance(raw, dict) and all(
        isinstance(k, str) and k and isinstance(v, str) and v and not (component and "/" in k) for k, v in raw.items())
    if not good or not isinstance(raw, dict):
        shape = "one path component (no `/`)" if component else "a non-empty directory-name prefix"
        raise NotifyConfigError(f"{path}: {SECTION}.{key} must map {shape} to a room member name, got {raw!r}")
    pairs = tuple((str(k), str(v)) for k, v in raw.items())
    return pairs if component else tuple(sorted(pairs, key=lambda kv: -len(kv[0])))


def _section(path: Path, config: Mapping[object, object]) -> Mapping[object, object]:
    section = config.get(SECTION) or {}
    if not isinstance(section, dict):
        raise NotifyConfigError(f"{path}: {SECTION} must be a mapping, got {section!r}")
    unknown = sorted(str(key) for key in section if key not in KEYS)
    if unknown:
        raise NotifyConfigError(f"{path}: {SECTION} has unknown keys {unknown}; allowed: {sorted(KEYS)}")
    return section


def _scalars(path: Path, section: Mapping[object, object]) -> tuple[bool, int, str | None]:
    enabled, age = section.get("enabled", True), section.get("min_age_minutes", DEFAULT_MIN_AGE_MINUTES)
    fallback = section.get("fallback_member")
    if not isinstance(enabled, bool):
        raise NotifyConfigError(f"{path}: {SECTION}.enabled must be true or false, got {enabled!r}")
    if not isinstance(age, int) or isinstance(age, bool) or age < 0:
        raise NotifyConfigError(f"{path}: {SECTION}.min_age_minutes must be a whole number >= 0, got {age!r}")
    if fallback is not None and not (isinstance(fallback, str) and fallback):
        raise NotifyConfigError(f"{path}: {SECTION}.fallback_member must name a room member, got {fallback!r}")
    return enabled, age, fallback


def _repo_facts(path: Path, config: Mapping[object, object]) -> tuple[str, str, str, str]:
    """(janitor login, time zone, env-var prefix, ``owner/name``) from ``repo`` and ``merge_janitor``."""
    repo, janitor = config.get("repo") or {}, config.get("merge_janitor") or {}
    if not isinstance(repo, dict) or not isinstance(janitor, dict):
        raise NotifyConfigError(f"{path}: `repo` and `merge_janitor` must be mappings")
    github, login = repo.get("github"), repo.get("github_login")
    if not (isinstance(github, str) and github.count("/") == 1 and all(github.split("/"))):
        raise NotifyConfigError(f"{path}: repo.github must be `owner/name`, got {github!r}")
    login = login or github.split("/", 1)[0]
    prefix, tz = repo.get("env_var_prefix"), janitor.get("timezone", DEFAULT_TIMEZONE)
    if not (isinstance(login, str) and isinstance(prefix, str) and prefix and isinstance(tz, str) and tz):
        raise NotifyConfigError(f"{path}: needs a string repo.github_login, repo.env_var_prefix and "
                                f"merge_janitor.timezone; got login={login!r} prefix={prefix!r} tz={tz!r}")
    return login, tz, prefix, github


def parse(path: Path, config: Mapping[object, object]) -> Settings:
    """The settings a parsed `.hstack.yaml` declares; ``path`` names it in every error."""
    section = _section(path, config)
    enabled, age, fallback = _scalars(path, section)
    roots = _names(path, "worktree_roots", section.get("worktree_roots"), component=True)
    prefixes = _names(path, "worktree_prefixes", section.get("worktree_prefixes"), component=False)
    return Settings(enabled, age, fallback, roots, prefixes, *_repo_facts(path, config))


def read(path: Path) -> Mapping[object, object]:
    """The parsed `.hstack.yaml` at ``path``; a missing or unreadable file raises, naming it."""
    try:
        import yaml

        config: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # PyYAML missing, the file missing or bad YAML: one answer, with the cause named
        raise NotifyConfigError(f"{path}: cannot be read: {type(exc).__name__}: {exc}") from exc
    if not isinstance(config, dict):
        raise NotifyConfigError(f"{path}: is not a mapping")
    return config


def load(path: Path) -> Settings:
    """The settings of the `.hstack.yaml` at ``path``. The board's ``merge_flow_dirty`` row reads them through this name
    (``check_platform/merge_conflicts.py``, a dynamic import)."""
    return parse(path, read(path))
