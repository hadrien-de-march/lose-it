"""The remote hosts of the actor budgets (actor-budgets-2026-12/8): which CI hosts are measured, and their budgets.

    actor_budgets:
      remote:
        history_dir: "~/.hstack/actor-resources/remote"   # one <host>.jsonl history per remote host
        horizon_days: 30
        ssh_seconds: 120                                    # the bound of one host's read-only reading
        budgets:
          <host>:                                           # a name of linux_runners.pool.guest_boxes
            <repo>:                                         # the layout's repo name of a runner's repository
              none: {<entry>}                               # a runner is a process under no agent
        research:                                           # row 8b: boxes the research brain measures itself
          facts_dir: "~/some/dir"                           # holds <host>.facts.json, read-only (no default)
          repo: <repo>                                      # the layout repo the box's research chain is charged to
          max_age_hours: 6                                  # facts older than this are refused, never recorded
          hosts: [<host>, ...]                              # budgets for them sit under budgets.<host> like a CI box's

The hosts are the persistent CI boxes the config already declares, ``linux_runners.pool.guest_boxes`` (each entry's
``name`` and ssh ``host``): no host or user is written here. A research box (``research.hosts``) is not read over
ssh: its measure is the research brain's facts file (``actor_budgets_remote_facts``), at the configured directory.
The throwaway boxes live minutes and are not budgeted.
An entry has the shape of ``actor_budgets.actors`` (``actor_budgets_config``): at least one of the five resources,
``basis`` and ``decided``. A budget for a host the pool does not declare is refused naming it, so a renamed box
cannot keep a budget nobody measures.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from actor_budgets_config import BLOCK, Budget, _entry, _number, _unknown
from actor_resources_config import ConfigError, _load_yaml, _mapping

KEY = f"{BLOCK}.remote"
POOL_KEY = "linux_runners.pool.guest_boxes"
DEFAULT_HISTORY_DIR = "~/.hstack/actor-resources/remote"
DEFAULT_HORIZON_DAYS = 30.0
DEFAULT_SSH_SECONDS = 120.0
#: A runner (and every other remote actor this row measures) runs under no agent.
REMOTE_RUNTIMES = ("none",)
DEFAULT_FACTS_AGE_HOURS = 6.0
_KEYS = ("history_dir", "horizon_days", "ssh_seconds", "budgets", "research")
_RESEARCH_KEYS = ("facts_dir", "repo", "max_age_hours", "hosts")


@dataclass(frozen=True)
class RemoteHost:
    """One CI box: its pool name, its ssh target, and the budgets of its actors keyed ``(repo, runtime)``."""

    name: str
    target: str
    budgets: Mapping[tuple[str, str], Budget]
    #: A research box (row 8b): its facts file, the repo its chain is charged to and the age bound; "" for a CI box.
    facts: str = ""
    facts_repo: str = ""
    facts_max_age_hours: float = DEFAULT_FACTS_AGE_HOURS


@dataclass(frozen=True)
class RemoteConfig:
    history_dir: str
    horizon_days: float
    ssh_seconds: float
    hosts: tuple[RemoteHost, ...]

    def host(self, name: str) -> RemoteHost:
        """The host called ``name``; an unknown name is refused naming the hosts there are."""
        for host in self.hosts:
            if host.name == name:
                return host
        known = ", ".join(host.name for host in self.hosts) or "none"
        raise ConfigError(f"`{POOL_KEY}` declares no host {name!r}; declared: {known}")

    def history(self, name: str, home: Path | None = None) -> Path:
        """The history file of host ``name``: ``<history_dir>/<name>.jsonl``, ``~`` expanded."""
        home = Path.home() if home is None else home
        text = self.history_dir
        folder = home / text[2:] if text.startswith("~/") else Path(text)
        return folder / f"{name}.jsonl"

    def last(self, name: str, home: Path | None = None) -> Path:
        """The outcome of the newest reading attempt of host ``name`` (``<name>.last.json``)."""
        return self.history(name, home).with_suffix(".last.json")


def _pool_hosts(raw: Mapping[object, object], path: Path) -> list[tuple[str, str]]:
    """``(name, ssh target)`` of every ``linux_runners.pool.guest_boxes`` entry, refused naming a malformed one."""
    pool = _mapping(_mapping(raw.get("linux_runners"), "linux_runners", path).get("pool"), "linux_runners.pool", path)
    boxes = pool.get("guest_boxes") or []
    if not isinstance(boxes, list):
        raise ConfigError(f"{path}: `{POOL_KEY}` must be a list, found {type(boxes).__name__}")
    found: list[tuple[str, str]] = []
    for index, box in enumerate(boxes):
        name = box.get("name") if isinstance(box, dict) else None
        target = box.get("host") if isinstance(box, dict) else None
        if not isinstance(name, str) or not name or not isinstance(target, str) or not target:
            raise ConfigError(f"{path}: `{POOL_KEY}[{index}]` needs a non-empty `name` and `host`, found {box!r}")
        found.append((name, target))
    return found


def _host_budgets(raw: object, host: str, path: Path,
                  resolve: Callable[[str], str]) -> dict[tuple[str, str], Budget]:
    key = f"{KEY}.budgets.{host}"
    found: dict[tuple[str, str], Budget] = {}
    for repo, runtimes in _mapping(raw, key, path).items():
        if not isinstance(repo, str) or not repo:
            raise ConfigError(f"{path}: `{key}` keys must be repo names, found {repo!r}")
        entries = _mapping(runtimes, f"{key}.{repo}", path)
        _unknown(entries, REMOTE_RUNTIMES, f"{key}.{repo}", path)
        for runtime, entry in entries.items():
            actor = (resolve(repo), str(runtime))
            if actor in found:
                raise ConfigError(f"{path}: more than one `{key}` entry resolves to {actor[0]} x {actor[1]}")
            found[actor] = _entry(entry, f"{key}.{repo}.{runtime}", path)
    return found


def _research(block: Mapping[object, object], path: Path,
              resolve: Callable[[str], str]) -> list[tuple[str, str, str, float]]:
    """``(name, facts file, repo, max age hours)`` of each ``research.hosts`` entry; none without the block."""
    raw = block.get("research")
    if raw is None:
        return []
    key = f"{KEY}.research"
    research = _mapping(raw, key, path)
    _unknown(research, _RESEARCH_KEYS, key, path)
    folder, repo, hosts = (research.get(name) for name in ("facts_dir", "repo", "hosts"))
    if not isinstance(folder, str) or not folder.strip().startswith(("/", "~/")):
        raise ConfigError(f"{path}: `{key}.facts_dir` must be an absolute path or start with `~/`, found {folder!r}")
    if not isinstance(repo, str) or not repo.strip():
        raise ConfigError(f"{path}: `{key}.repo` must name the layout repo the research chain is charged to")
    if not isinstance(hosts, list) or not all(isinstance(name, str) and name for name in hosts):
        raise ConfigError(f"{path}: `{key}.hosts` must be a list of host names, found {hosts!r}")
    hours = _number(research.get("max_age_hours", DEFAULT_FACTS_AGE_HOURS), f"{key}.max_age_hours", path, True)
    home = Path.home()
    base = home / folder.strip()[2:] if folder.strip().startswith("~/") else Path(folder.strip())
    return [(name, str(base / f"{name}.facts.json"), resolve(repo.strip()), hours) for name in hosts]


def _history_dir(block: Mapping[object, object], path: Path) -> str:
    text = block.get("history_dir", DEFAULT_HISTORY_DIR)
    if not isinstance(text, str) or not text.strip().startswith(("/", "~/")):
        raise ConfigError(f"{path}: `{KEY}.history_dir` must be an absolute path or start with `~/`, found {text!r}")
    return text.strip()


def load_remote(path: Path, resolve: Callable[[str], str] = str) -> RemoteConfig | None:
    """The remote hosts and budgets of ``path``; None when its ``actor_budgets`` declares no ``remote`` block.

    ``resolve`` maps a budget's repo key to the layout's repo name (``actor_budgets.canonical_repo``)."""
    raw = _load_yaml(path)
    block = _mapping(raw.get(BLOCK), BLOCK, path).get("remote")
    if block is None:
        return None
    block = _mapping(block, KEY, path)
    _unknown(block, _KEYS, KEY, path)
    pool = _pool_hosts(raw, path)
    budgets = _mapping(block.get("budgets"), f"{KEY}.budgets", path)
    research = _research(block, path, resolve)
    names = {name for name, _target in pool} | {name for name, *_rest in research}
    if len(names) != len(pool) + len(research):
        raise ConfigError(f"{path}: a host is named twice across `{POOL_KEY}` and `{KEY}.research.hosts`")
    stray = sorted(str(name) for name in budgets if name not in names)
    if stray:
        raise ConfigError(f"{path}: `{KEY}.budgets` names host(s) {', '.join(stray)} that `{POOL_KEY}` and "
                          f"`{KEY}.research.hosts` do not declare; declared: {', '.join(sorted(names)) or 'none'}")
    hosts = tuple(RemoteHost(name, target, _host_budgets(budgets.get(name), name, path, resolve))
                  for name, target in pool)
    hosts += tuple(RemoteHost(name, facts, _host_budgets(budgets.get(name), name, path, resolve), facts, repo, hours)
                   for name, facts, repo, hours in research)
    horizon = _number(block.get("horizon_days", DEFAULT_HORIZON_DAYS), f"{KEY}.horizon_days", path, True)
    seconds = _number(block.get("ssh_seconds", DEFAULT_SSH_SECONDS), f"{KEY}.ssh_seconds", path, True)
    return RemoteConfig(_history_dir(block, path), horizon, seconds, hosts)
