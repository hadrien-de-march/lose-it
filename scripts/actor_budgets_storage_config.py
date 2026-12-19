"""The storage targets of the actor budgets (actor-budgets-2026-12/9): what is measured, its reserve, its writers.

    actor_budgets:
      storage:
        history_dir: "~/.hstack/actor-resources/storage"   # one <target>.last.json per target
        max_age_hours: 6                                    # a reading older than this is stale (UNKNOWN, 76)
        ssh_seconds: 60
        rclone_seconds: 120
        targets:
          <target>:
            kind: ssh_volume        # `df` of `mount` over read-only ssh to `ssh`  |  rclone: `rclone about <remote>:`
            ssh: <user@host>        # ssh_volume only
            mount: /mnt/<volume>    # ssh_volume only; the reading is refused when `mount` is not a mount point
            remote: <name>          # rclone only: a remote this host's rclone already has (never created here)
            reserve_gib: <number>   # what the target keeps free for emergencies: a DECIDED number, never a default
            basis: "..."            # required with reserve_gib: how the number was derived
            decided: "<ruling url>" # required with reserve_gib
            writers:
              "<repo>:<job>":       # the writer's name; {} (or only a note) = no budget decided yet
                gib: <number>       # the GiB this writer may hold on the target (with `basis` and `decided`)

No target, access path, reserve or budget lives in code. A target whose access is not configured reads UNMEASURED
naming what is missing; a writer or a reserve with no decided number reads ``no budget`` and is never within budget.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from actor_budgets_config import BLOCK, _number, _text, _unknown
from actor_resources_config import ConfigError, _load_yaml, _mapping

KEY = f"{BLOCK}.storage"
KINDS = ("ssh_volume", "rclone")
DEFAULT_HISTORY_DIR = "~/.hstack/actor-resources/storage"
DEFAULT_MAX_AGE_HOURS = 6.0
DEFAULT_SSH_SECONDS = 60.0
DEFAULT_RCLONE_SECONDS = 120.0
_KEYS = ("history_dir", "max_age_hours", "ssh_seconds", "rclone_seconds", "targets")
_TARGET_KEYS = ("kind", "ssh", "mount", "remote", "reserve_gib", "basis", "decided", "note", "writers")
_WRITER_KEYS = ("gib", "basis", "decided", "note")
#: A mount or a remote name goes into a remote shell line or an argv: only plain path and name characters.
SAFE_PATH = re.compile(r"^/[A-Za-z0-9._/-]+$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class Writer:
    """One writer (``<repo>:<job>``) of a target; ``gib`` None is "no budget decided"."""

    name: str
    gib: float | None
    basis: str = ""
    decided: str = ""
    note: str = ""


@dataclass(frozen=True)
class Target:
    name: str
    kind: str
    ssh: str
    mount: str
    remote: str
    reserve_gib: float | None
    basis: str
    decided: str
    writers: tuple[Writer, ...]
    source: str

    def writer(self, name: str) -> Writer | None:
        return next((writer for writer in self.writers if writer.name == name), None)


@dataclass(frozen=True)
class StorageConfig:
    history_dir: str
    max_age_hours: float
    ssh_seconds: float
    rclone_seconds: float
    targets: tuple[Target, ...]

    def target(self, name: str) -> Target | None:
        return next((target for target in self.targets if target.name == name), None)

    def last(self, name: str, home: Path | None = None) -> Path:
        """The newest reading attempt of target ``name``: ``<history_dir>/<name>.last.json``, ``~`` expanded."""
        home = Path.home() if home is None else home
        text = self.history_dir
        folder = home / text[2:] if text.startswith("~/") else Path(text)
        return folder / f"{name}.last.json"


def _writer(name: object, raw: object, key: str, path: Path) -> Writer:
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"{path}: `{key}` keys must be writer names like `<repo>:<job>`, found {name!r}")
    body = _mapping(raw, f"{key}.{name}", path)
    _unknown(body, _WRITER_KEYS, f"{key}.{name}", path)
    note = _text(body, "note", f"{key}.{name}", path, required=False)
    if "gib" not in body:
        return Writer(name.strip(), None, note=note)
    where = f"{key}.{name}"
    return Writer(name.strip(), _number(body["gib"], f"{where}.gib", path), _text(body, "basis", where, path, True),
                  _text(body, "decided", where, path, True), note)


def _check_access(kind: object, body: Mapping[object, object], key: str, path: Path) -> str:
    if kind not in KINDS:
        raise ConfigError(f"{path}: `{key}.kind` must be one of {', '.join(KINDS)}, found {kind!r}")
    fields = ("ssh", "mount") if kind == "ssh_volume" else ("remote",)
    for name in fields:
        _text(body, name, key, path, required=True)
    other = {"ssh", "mount", "remote"} - set(fields)
    if any(name in body for name in other):
        raise ConfigError(f"{path}: `{key}` is `{kind}` and must not carry {', '.join(sorted(other))}")
    mount, remote = str(body.get("mount", "")).strip(), str(body.get("remote", "")).strip()
    if (mount and not SAFE_PATH.match(mount)) or (remote and not SAFE_NAME.match(remote)):
        raise ConfigError(f"{path}: `{key}` mount {mount!r} or remote {remote!r} holds a character a remote shell "
                          "line or an argv must not take")
    return str(kind)


def _target(name: object, raw: object, path: Path) -> Target:
    if not isinstance(name, str) or not SAFE_NAME.match(name):
        raise ConfigError(f"{path}: `{KEY}.targets` keys must be plain target names, found {name!r}")
    key = f"{KEY}.targets.{name}"
    body = _mapping(raw, key, path)
    _unknown(body, _TARGET_KEYS, key, path)
    kind = _check_access(body.get("kind"), body, key, path)
    reserve = _number(body["reserve_gib"], f"{key}.reserve_gib", path) if "reserve_gib" in body else None
    basis, decided = (_text(body, field, key, path, required=reserve is not None) for field in ("basis", "decided"))
    writers = _mapping(body.get("writers"), f"{key}.writers", path)
    return Target(name, kind, str(body.get("ssh", "")).strip(), str(body.get("mount", "")).strip(),
                  str(body.get("remote", "")).strip(), reserve, basis, decided,
                  tuple(_writer(who, entry, f"{key}.writers", path) for who, entry in writers.items()),
                  f"{path}: {key}")


def load_storage(path: Path) -> StorageConfig | None:
    """The storage targets of ``path``; None when ``actor_budgets`` declares no ``storage`` block (the board's NA)."""
    block = _mapping(_load_yaml(path).get(BLOCK), BLOCK, path).get("storage")
    if block is None:
        return None
    block = _mapping(block, KEY, path)
    _unknown(block, _KEYS, KEY, path)
    folder = block.get("history_dir", DEFAULT_HISTORY_DIR)
    if not isinstance(folder, str) or not folder.strip().startswith(("/", "~/")):
        raise ConfigError(f"{path}: `{KEY}.history_dir` must be an absolute path or start with `~/`, found {folder!r}")
    numbers = {name: _number(block.get(name, default), f"{KEY}.{name}", path, True) for name, default in (
        ("max_age_hours", DEFAULT_MAX_AGE_HOURS), ("ssh_seconds", DEFAULT_SSH_SECONDS),
        ("rclone_seconds", DEFAULT_RCLONE_SECONDS))}
    targets = tuple(_target(name, raw, path) for name, raw in _mapping(block.get("targets"), f"{KEY}.targets",
                                                                       path).items())
    return StorageConfig(folder.strip(), numbers["max_age_hours"], numbers["ssh_seconds"],
                         numbers["rclone_seconds"], targets)
