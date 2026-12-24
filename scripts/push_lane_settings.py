#!/usr/bin/env python3
"""What the push lane reads from `.hstack.yaml`: its env names, state directory and `pr_push.lane*` knobs.

Split out of ``push_lane.py`` (400-line cap, hstack#6309). The names come from `repo.env_var_prefix` and `repo.slug`, so
ONE asset serves every consumer: `<PREFIX>_PUSH_LANE_MEMBER` / `_DIR` / `_SLOTS` and `~/.<slug>/push-lane/` (hstack
itself: `HSTACK_*`, `~/.hstack/push-lane/`). It imports no other canonical script, so a consumer that excludes
`pr_push_config.py` (hstack#6309) still works.

A repository that has no `.hstack.yaml` at all uses the defaults under hstack's names. A file that HEAD tracks and the
checkout lacks is NOT that case: it reads as unavailable, like an unparsable one, so a push never leaves its own
repository's queue for hstack's in silence. Under the caller's waiver, `settings_or_fallback` finds the queue again.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

#: lane_max, lane_max_wait_seconds, lane_stale_admitted_seconds: the policy defaults.
DEFAULTS = (3, 1200, 900)
MODES = ("canonical", "off")
#: Every `pr_push` key hstack knows (a test pins it to the policy's own list). Without the hstack package a key outside
#: it may be a misspelled `prepush_guards`, so it is refused, never read as "no guard".
PR_PUSH_KEYS = ("record_dir", "static_preflight", "lane", "lane_max", "lane_max_wait_seconds",
                "lane_stale_admitted_seconds", "prepush_guards", "prepush_skip_rulings", "prepush_guards_mode",
                "merge_gates", "prepush_static_rules", "prepush_static_timeout_seconds")
_PREFIX_SHAPE = re.compile(r"[A-Z][A-Z0-9_]*")
_SLUG_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
HEAD_LABEL = "HEAD:.hstack.yaml"
GIT_TIMEOUT_SECONDS = 30
#: git's words when HEAD holds no `.hstack.yaml`: no such path, a path only on disk, no commit yet, or no repository
#: found from here up. A NAMED git directory that is broken reads "not a git repository: <path>": that is a failure.
_NOT_IN_HEAD = ("does not exist in 'HEAD'", "exists on disk, but not in 'HEAD'", "invalid object name 'HEAD'",
                "not a git repository (or any ")
_REPO_LINE = re.compile(r"""(["']?)repo\1\s*:\s*(?:#.*)?""")
_NAME_KEY = re.compile(r"""(?P<indent>\s+)(?P<quote>["']?)(?P<key>slug|env_var_prefix)(?P=quote)\s*:""")
_NAME_VALUE = re.compile(r"""\s+(["']?)([A-Za-z0-9._-]+)\1\s*(?:\s#.*)?""")


class ConfigUnavailableError(Exception):
    """The lane settings cannot be read from `.hstack.yaml`; the message names the file and the cause."""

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


#: What the lane reads: the names, `pr_push.lane`, and (lane_max, max wait, stale bound).
Settings = tuple[Names, str, tuple[int, int, int]]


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


def committed_text(root: Path) -> str | None:
    """`.hstack.yaml` as HEAD holds it at the top of `root`'s repository, None when HEAD holds none; any other git
    failure raises, so an unanswered question never reads as "no config"."""
    argv = ["git", "-C", str(root), "show", HEAD_LABEL]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=GIT_TIMEOUT_SECONDS,
                              env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigUnavailableError(f"cannot read {HEAD_LABEL} in {root}: {exc}") from exc
    if proc.returncode == 0:
        return proc.stdout
    if any(words in proc.stderr for words in _NOT_IN_HEAD):
        return None
    raise ConfigUnavailableError(f"cannot read {HEAD_LABEL} in {root}: git show exited {proc.returncode}: "
                                 f"{proc.stderr.strip()[-300:]}")


def _config_of(root: Path) -> dict[str, object] | None:
    """`root`'s parsed `.hstack.yaml`; None for a repository without one. A file HEAD tracks but the checkout lacks
    raises."""
    path = root / ".hstack.yaml"
    if path.is_file():
        return _load_yaml(path)
    refuse_removed_config(root)
    return None


def refuse_removed_config(root: Path) -> None:
    """Raise when HEAD tracks a `.hstack.yaml` the checkout lacks, so a removed file never reads as "nothing
    configured"."""
    if (root / ".hstack.yaml").is_file() or committed_text(root) is None:
        return
    raise ConfigUnavailableError(f"the checkout's copy of {HEAD_LABEL} is missing; restore it: "
                                 f"git -C {shlex.quote(str(root))} checkout HEAD -- :/.hstack.yaml")


def _names(path: Path | str, data: dict[str, object]) -> Names:
    repo = data.get("repo")
    block = repo if isinstance(repo, dict) else {}
    slug, prefix = str(block.get("slug") or ""), str(block.get("env_var_prefix") or "")
    prefix = prefix or slug.upper().replace("-", "_").replace(".", "_")
    if not (_SLUG_SHAPE.fullmatch(slug) and _PREFIX_SHAPE.fullmatch(prefix)):
        raise ConfigUnavailableError(f"{path}: repo.slug {slug!r} and repo.env_var_prefix {prefix!r} must name the "
                                     "push lane's directory and env variables (e.g. `demo`, `DEMO`)")
    return Names(prefix=prefix, slug=slug)


def _pr_push(path: Path | str, data: dict[str, object]) -> dict[object, object]:
    """The `pr_push` block; absent (or left empty in the YAML) means the defaults, any other non-mapping is refused."""
    block = data.get("pr_push")
    if block is None:
        return {}
    if not isinstance(block, dict):
        raise InvalidSettingError(f"{path}: `pr_push` must be a mapping; got {block!r}")
    return block


def declares_guards(root: Path) -> bool:
    """Whether `root`'s config holds `pr_push.prepush_guards`, read without the hstack package. A file that cannot be
    read, a `pr_push` that is no mapping, an unknown `pr_push` key and a waiver registry that is no path inside the
    repository all raise: none of them means "no guard"."""
    path = root / ".hstack.yaml"
    block = _pr_push(path, _config_of(root) or {})
    unknown = sorted(str(key) for key in block if key not in PR_PUSH_KEYS)
    if unknown:
        raise ConfigUnavailableError(f"{path}: unknown `pr_push` key(s): {', '.join(unknown)}")
    rulings = block.get("prepush_skip_rulings", "default")
    if not isinstance(rulings, str) or not rulings.strip() or rulings.startswith("/") or ".." in Path(rulings).parts:
        raise InvalidSettingError(f"{path}: `pr_push.prepush_skip_rulings` must be a repo-relative file path; "
                                  f"got {rulings!r}")
    return "prepush_guards" in block


def _mode(block: dict[object, object], key: str) -> object:
    """The mode value of `key`: a bare YAML `off` is the boolean False, which means the mode "off"."""
    value = block.get(key, "canonical")
    return "off" if value is False else value


def _knob(path: Path | str, block: dict[object, object], key: str, default: int) -> int:
    value = block.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise InvalidSettingError(f"{path}: `pr_push.{key}` must be a positive integer; got {value!r}")
    return value


def read_settings(root: Path) -> Settings:
    """The names, `pr_push.lane` mode and (lane_max, wait, stale) of `root`'s config; defaults without one."""
    data = _config_of(root)
    return (Names(), "canonical", DEFAULTS) if data is None else _settings(root / ".hstack.yaml", data)


def _settings(path: Path | str, data: dict[str, object]) -> Settings:
    block = _pr_push(path, data)
    mode = _mode(block, "lane")
    if mode not in MODES:
        raise InvalidSettingError(f"{path}: `pr_push.lane` must be one of {', '.join(MODES)}; got {mode!r}")
    knobs = ("lane_max", "lane_max_wait_seconds", "lane_stale_admitted_seconds")
    slots, max_wait, stale = (_knob(path, block, key, default) for key, default in zip(knobs, DEFAULTS, strict=True))
    return _names(path, data), str(mode), (slots, max_wait, stale)


def _names_in_text(label: str, text: str) -> Names | None:
    """The names in the top-level `repo:` block of a config that does not parse (bad YAML elsewhere in it, or no
    PyYAML), read line by line; None when the block does not give them, or gives one in a form not read here: a name
    is never derived over one that was written."""
    found: dict[str, object] = {}
    inside, indent = False, ""
    for line in text.splitlines():
        if line[:1] not in ("", " ", "\t", "#"):
            inside, indent = _REPO_LINE.fullmatch(line.rstrip()) is not None, ""
        elif inside and line.strip() and not line.lstrip().startswith("#"):
            indent = indent or line[:len(line) - len(line.lstrip())]
            key = _NAME_KEY.match(line)
            if key and key["indent"] == indent:
                value = _NAME_VALUE.fullmatch(line, key.end())
                if value is None:
                    return None
                found[key["key"]] = value[2]
    try:
        return _names(label, {"repo": found})
    except ConfigUnavailableError:
        return None


def _fallback(root: Path, cause: ConfigUnavailableError) -> tuple[Settings, str]:
    """This repository's own settings without its checkout's config, and where they were found: HEAD's copy, else the
    names in the text that does not parse, with the default knobs. Raises when neither names the repository: a push
    must not queue under another one's name."""
    path, committed = root / ".hstack.yaml", committed_text(root)
    if committed is not None:
        try:
            return _settings(HEAD_LABEL, parse_yaml_text(committed, HEAD_LABEL)), HEAD_LABEL
        except InvalidSettingError:
            raise
        except ConfigUnavailableError as exc:
            print(f"push-lane: WARNING HEAD's config cannot be read either ({exc})", file=sys.stderr)
    on_disk = path.read_text(encoding="utf-8", errors="replace") if os.access(path, os.R_OK) else ""
    for label, text in ((str(path), on_disk), (HEAD_LABEL, committed or "")):
        names = _names_in_text(label, text)
        if names is not None:
            return (names, "canonical", DEFAULTS), f"the repo block of {label} and the default knobs {DEFAULTS}"
    raise ConfigUnavailableError(f"{cause}; neither it nor {HEAD_LABEL} names this repository (repo.slug), so its "
                                 "push queue is unknown: repair or restore the file") from cause


def settings_or_fallback(root: Path, waiver: str) -> Settings:
    """`read_settings`; when the config is unavailable and `waiver` names the caller's escape hatch, the fallback
    settings with a warning. An invalid value is refused under either."""
    try:
        return read_settings(root)
    except ConfigUnavailableError as exc:
        if exc.invalid_value or not waiver:
            raise
        settings, source = _fallback(root, exc)
        print(f"push-lane: WARNING the lane config cannot be read ({exc}); using {source} under {waiver}",
              file=sys.stderr)
        return settings


def read_guards_settings(root: Path) -> tuple[Names, str]:
    """The names and the `pr_push.prepush_guards_mode` (`canonical` or `off`) of `root`'s config."""
    path, data = root / ".hstack.yaml", _config_of(root)
    if data is None:
        return Names(), "canonical"
    mode = _mode(_pr_push(path, data), "prepush_guards_mode")
    if mode not in MODES:
        raise InvalidSettingError(
            f"{path}: `pr_push.prepush_guards_mode` must be one of {', '.join(MODES)}; got {mode!r}")
    return _names(path, data), str(mode)
