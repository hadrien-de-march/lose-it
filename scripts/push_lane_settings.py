#!/usr/bin/env python3
"""What the push lane reads: the host's folder and number of places, and each repository's names and `pr_push.lane*`.

Split out of ``push_lane.py`` (400-line cap, hstack#6309). The HOST has one queue, `~/.host/push-lane/`, and one number
of places, the `places` file in it. A REPOSITORY has its env names, `<PREFIX>_PUSH_LANE_MEMBER` / `_DIR` / `_SLOTS` from
`repo.env_var_prefix`, and its own limit inside that queue, `pr_push.lane_max`, counted under `repo.slug`. This file
imports no other canonical script, so a consumer that excludes `pr_push_config.py` (hstack#6309) still works.

A repository that has no `.hstack.yaml` at all uses the defaults under hstack's names. A file that HEAD tracks and the
checkout lacks is NOT that case: it reads as unavailable, like an unparsable one, so a push never counts against
hstack's limit instead of its own in silence. Under the caller's waiver, `settings_or_fallback` finds the names again.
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
PR_PUSH_KEYS = ("record_dir", "record_failure", "static_preflight", "lane", "lane_max", "lane_max_wait_seconds",
                "lane_stale_admitted_seconds", "prepush_guards", "prepush_skip_rulings", "prepush_guards_mode",
                "merge_gates", "prepush_static_rules", "prepush_static_timeout_seconds", "preflight_checks",
                "undo_declared_in")
_PREFIX_SHAPE = re.compile(r"[A-Z][A-Z0-9_]*")
_SLUG_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
HEAD_LABEL = "HEAD:.hstack.yaml"
#: The host's own names, the same in every repository. The folder is per user account, like a user's checkouts.
HOST_DIR_ENV = "HOST_PUSH_LANE_DIR"
HOST_MEMBER_ENV = "HOST_PUSH_LANE_MEMBER"
PLACES_FILE = "places"
OFF_ENV = "PR_PUSH_STATIC_PREFLIGHT"
POLL_SECONDS = 2.0
#: The longest an admitted push counts, whatever its ticket says: that number binds every repository, so a mistyped one
#: must not close the host's queue for good.
MAX_STALE_SECONDS = 86400.0
GIT_TIMEOUT_SECONDS = 30
#: git's words when HEAD holds no `.hstack.yaml`: no such path, a path only on disk, no commit yet, or no repository
#: found from here up. A NAMED git directory that is broken reads "not a git repository: <path>": that is a failure.
_NOT_IN_HEAD = ("does not exist in 'HEAD'", "exists on disk, but not in 'HEAD'", "invalid object name 'HEAD'",
                "not a git repository (or any ")
_REPO_LINE = re.compile(r"""(["']?)repo\1\s*:\s*(?:#.*)?""")
_REPO_KEY = re.compile(r"""(["']?)repo\1\s*:""")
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
    """The env names of one repository, from `repo.env_var_prefix`, and the `repo.slug` its pushes count under."""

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


class LaneError(Exception):
    """The lane cannot be read or configured; the message names the file and the cause."""


@dataclass(frozen=True)
class Config:
    """One repository's side of the lane: `slots` is its own limit (`pr_push.lane_max`), never the host's places."""

    slots: int
    max_wait_seconds: float
    stale_admitted_seconds: float
    poll_seconds: float = POLL_SECONDS
    mode: str = "canonical"
    names: Names = Names()


def lane_dir(env: dict[str, str], names: Names = Names()) -> Path:
    """The host's one queue. `HOST_PUSH_LANE_DIR` moves it; `<PREFIX>_PUSH_LANE_DIR` takes one repository out of it."""
    override = env.get(names.dir_env, "") or env.get(HOST_DIR_ENV, "")
    return Path(override) if override else Path.home() / ".host" / "push-lane"


def host_places(root: Path, floor: int) -> int:
    """How many pushes the host runs at once: the integer in `<root>/places`, else half its cores (a push's local
    phases hold about one core), never under `floor`, the highest own limit in the queue: that repository keeps it."""
    path = root / PLACES_FILE
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return max(floor, (os.cpu_count() or 1) // 2)
    except (OSError, ValueError) as exc:
        raise LaneError(f"push-lane: cannot read the host's number of places in {path}: {exc}") from exc
    if not text.isdecimal() or int(text) < 1:
        raise LaneError(f"push-lane: {path} holds {text!r}, not a positive number of places; correct or remove it")
    return int(text)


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
    is never derived over one that was written. What was written and not read is said on stderr."""
    found: dict[str, object] = {}
    inside, indent = False, ""
    for line in text.splitlines():
        if line[:1] not in ("", " ", "\t", "#"):
            inside, indent = _REPO_LINE.fullmatch(line.rstrip()) is not None, ""
            if not inside and _REPO_KEY.match(line):
                _say_unread(label, "repo", line.partition(":")[2])
        elif inside and line.strip() and not line.lstrip().startswith("#"):
            indent = indent or line[:len(line) - len(line.lstrip())]
            key = _NAME_KEY.match(line)
            if key and key["indent"] == indent:
                value = _NAME_VALUE.fullmatch(line, key.end())
                if value is None:
                    _say_unread(label, f"repo.{key['key']}", line[key.end():])
                    return None
                found[key["key"]] = value[2]
    try:
        return _names(label, {"repo": found})
    except ConfigUnavailableError as exc:
        if found:
            print(f"push-lane: WARNING {exc}", file=sys.stderr)
        return None


def _say_unread(label: str, key: str, written: str) -> None:
    print(f"push-lane: WARNING {label}: {key} is written as {written.strip()!r}, a form this line-by-line reading "
          "does not take: write a plain name on the key's own line", file=sys.stderr)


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


def load_config(env: dict[str, str], start: Path | None = None) -> Config:
    """The lane's config from `.hstack.yaml` `pr_push.lane*`; an unreadable file or a bad value is a LaneError.
    PR_PUSH_STATIC_PREFLIGHT=off is the escape hatch for an unreadable or removed file, never for a bad value; the push
    then still counts as this repository's (`settings_or_fallback`)."""
    waiver = f"{OFF_ENV}=off" if env.get(OFF_ENV) == "off" else ""
    try:
        names, mode, (slots, max_wait, stale) = settings_or_fallback(start or find_root(), waiver)
    except ConfigUnavailableError as exc:
        raise LaneError(f"push-lane: the lane config cannot be read: {exc}") from exc
    override = env.get(names.slots_env, "")
    if override:
        if not override.isdigit() or int(override) < 1:
            raise LaneError(f"push-lane: {names.slots_env}={override!r} must be a positive integer")
        slots = int(override)
    return Config(slots=slots, max_wait_seconds=float(max_wait), stale_admitted_seconds=float(stale), mode=mode,
                  names=names)


def ancestors(pid: int) -> set[int]:
    """The PIDs above `pid` (its parent, grandparent, ...) from one `ps` listing; a failed `ps` is a LaneError."""
    proc = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise LaneError(f"push-lane: `ps -A -o pid=,ppid=` exited {proc.returncode}: {proc.stderr.strip()}")
    parent = {int(a): int(b) for a, b in (line.split() for line in proc.stdout.splitlines() if line.strip())}
    found: set[int] = set()
    current = parent.get(pid, 0)
    while current > 1 and current not in found:
        found.add(current)
        current = parent.get(current, 0)
    return found


def inherited(env: dict[str, str], owner: int, names: Names = Names()) -> str:
    """The marker `<name>=<pid>` of an OUTER pr-push.sh (a live ancestor other than `owner`) that already holds this
    subtree's place, else "". The host's marker counts for every repository, the repository's own for an older outer."""
    name = HOST_MEMBER_ENV if env.get(HOST_MEMBER_ENV) else names.member_env
    marker = env.get(name, "")
    if not marker or marker == str(owner):
        return ""
    if marker.isdigit() and int(marker) in ancestors(os.getpid()):
        return f"{name}={marker}"
    print(f"push-lane: WARNING: {name}={marker!r} names no live ancestor of this push; taking a slot", file=sys.stderr)
    return ""
