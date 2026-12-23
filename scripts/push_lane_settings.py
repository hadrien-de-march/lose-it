#!/usr/bin/env python3
"""What the push lane reads from `.hstack.yaml`: its env names, state directory and `pr_push.lane*` knobs.

Split out of ``push_lane.py`` (400-line cap, hstack#6309). The names come from `repo.env_var_prefix` and `repo.slug`, so
ONE asset serves every consumer: `<PREFIX>_PUSH_LANE_MEMBER` / `_DIR` / `_SLOTS` and `~/.<slug>/push-lane/` (hstack
itself: `HSTACK_*`, `~/.hstack/push-lane/`). It imports no other canonical script, so a consumer that excludes
`pr_push_config.py` (hstack#6309) still works.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

#: lane_max, lane_max_wait_seconds, lane_stale_admitted_seconds: the policy defaults.
DEFAULTS = (3, 1200, 900)
MODES = ("canonical", "off")
_PREFIX_SHAPE = re.compile(r"[A-Z][A-Z0-9_]*")
_SLUG_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class ConfigUnavailableError(Exception):
    """`.hstack.yaml` exists but the lane settings cannot be read from it; the message names the file and the cause."""

    #: True when the file was read and one of its `pr_push` values is wrong: no override accepts that.
    invalid_value = False


class InvalidSettingError(ConfigUnavailableError):
    """`.hstack.yaml` was read, but a `pr_push` lane or guard value is refused; the message names the key."""

    invalid_value = True


@dataclass(frozen=True)
class Names:
    """The env names and the state directory of one repository: from `repo.env_var_prefix` and `repo.slug`."""

    prefix: str = "HSTACK"
    slug: str = "hstack"

    @property
    def member_env(self) -> str:
        return f"{self.prefix}_PUSH_LANE_MEMBER"

    @property
    def dir_env(self) -> str:
        return f"{self.prefix}_PUSH_LANE_DIR"

    @property
    def slots_env(self) -> str:
        return f"{self.prefix}_PUSH_LANE_SLOTS"

    @property
    def prepush_env(self) -> str:
        return f"{self.prefix}_PREPUSH_GUARDS"

    @property
    def home(self) -> Path:
        return Path.home() / f".{self.slug}" / "push-lane"


def find_root(start: Path | None = None) -> Path:
    """The directory holding `.hstack.yaml`, found by walking up from `start` (default: this script)."""
    here = (start or Path(__file__)).resolve()
    for candidate in (here, *here.parents):
        if (candidate / ".hstack.yaml").is_file():
            return candidate
    return here.parent


def parse_yaml_text(text: str, label: str) -> dict[str, object]:
    """The mapping `text` holds (`label` names it in errors: a path, or `<ref>:.hstack.yaml`)."""
    try:
        import yaml

        data = yaml.safe_load(text)
    except Exception as exc:  # PyYAML missing or bad YAML: all one answer, with the cause named
        raise ConfigUnavailableError(f"cannot read {label}: {type(exc).__name__}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigUnavailableError(f"{label} is not a mapping")
    return data


def _load_yaml(path: Path) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigUnavailableError(f"cannot read {path}: {type(exc).__name__}: {exc}") from exc
    return parse_yaml_text(text, str(path))


def _names(path: Path | str, data: dict[str, object]) -> Names:
    repo = data.get("repo")
    block = repo if isinstance(repo, dict) else {}
    slug, prefix = str(block.get("slug") or ""), str(block.get("env_var_prefix") or "")
    prefix = prefix or slug.upper().replace("-", "_").replace(".", "_")
    if not (_SLUG_SHAPE.fullmatch(slug) and _PREFIX_SHAPE.fullmatch(prefix)):
        raise ConfigUnavailableError(f"{path}: repo.slug {slug!r} and repo.env_var_prefix {prefix!r} must name the "
                                     "push lane's directory and env variables (e.g. `demo`, `DEMO`)")
    return Names(prefix=prefix, slug=slug)


def _pr_push(path: Path, data: dict[str, object]) -> dict[object, object]:
    """The `pr_push` block; absent (or left empty in the YAML) means the defaults, any other non-mapping is refused."""
    block = data.get("pr_push")
    if block is None:
        return {}
    if not isinstance(block, dict):
        raise InvalidSettingError(f"{path}: `pr_push` must be a mapping; got {block!r}")
    return block


def _mode(block: dict[object, object], key: str) -> object:
    """The mode value of `key`: a bare YAML `off` is the boolean False, which means the mode "off"."""
    value = block.get(key, "canonical")
    return "off" if value is False else value


def _knob(path: Path, block: dict[object, object], key: str, default: int) -> int:
    value = block.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise InvalidSettingError(f"{path}: `pr_push.{key}` must be a positive integer; got {value!r}")
    return value


def read_settings(root: Path) -> tuple[Names, str, tuple[int, int, int]]:
    """The names, `pr_push.lane` mode and (lane_max, wait, stale) of `root`'s config; defaults without one."""
    path = root / ".hstack.yaml"
    if not path.is_file():
        return Names(), "canonical", DEFAULTS
    data = _load_yaml(path)
    block = _pr_push(path, data)
    mode = _mode(block, "lane")
    if mode not in MODES:
        raise InvalidSettingError(f"{path}: `pr_push.lane` must be one of {', '.join(MODES)}; got {mode!r}")
    knobs = ("lane_max", "lane_max_wait_seconds", "lane_stale_admitted_seconds")
    slots, max_wait, stale = (_knob(path, block, key, default) for key, default in zip(knobs, DEFAULTS, strict=True))
    return _names(path, data), str(mode), (slots, max_wait, stale)


def read_guards_settings(root: Path) -> tuple[Names, str]:
    """The names and the `pr_push.prepush_guards_mode` (`canonical` or `off`) of `root`'s config."""
    path = root / ".hstack.yaml"
    if not path.is_file():
        return Names(), "canonical"
    data = _load_yaml(path)
    mode = _mode(_pr_push(path, data), "prepush_guards_mode")
    if mode not in MODES:
        raise InvalidSettingError(
            f"{path}: `pr_push.prepush_guards_mode` must be one of {', '.join(MODES)}; got {mode!r}")
    return _names(path, data), str(mode)
