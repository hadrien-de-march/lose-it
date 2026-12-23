"""Where the actors of ``actor_resources.py`` live on this host: repos, worktree pools, caches and the research floor.

Read from the ``actor_resources:`` block of the repository's ``.hstack.yaml`` (every key optional):

    actor_resources:
      repos:                      # default: this repository plus every ``check_platform.consumers`` entry
        - {checkout: LOSEIT_REPO, repo: owner/Name, name: loseit, aliases: [QTP], path: "~/Code/Name/name_repo"}
      worktree_pools:             # runtime -> pool roots; a runtime listed here replaces its default
        claude: ["~/ClaudeWorktrees"]
      cache_roots:                # repo name -> directories it owns outside its checkout and pools
        loseit: ["~/.cache/loseit"]
      runtime_process_names: {claude: [claude], codex: [codex], grok: [grok]}
      research_floor: {cpus: 0, ram_gib: 0, disk_gib: 0}  # no block: no floor recorded, never a 0 one
      launch_agents_dir: "~/Library/LaunchAgents"
      disk_cache: {path: "~/.hstack/actor-resources/disk-cache.json", max_age_hours: 6}  # per-tree sizes reused

``checkout`` is the NAME of an environment variable holding the shared checkout's path, as in
``check_platform.consumers``: no user path is written in a canonical file. A host config may add ``path`` (``~``
allowed), the checkout to use where that variable is unset, and ``name``, the repo's name whatever the environment:
a LaunchAgent has none of the variables, so without them the hourly recorder named repos by their GitHub names and
measured no checkout (hstack#5627). A repo with neither its variable nor ``path`` keeps its pool directories
(matched by alias) and loses only the checkout root; the layout says so in ``notes``.
``disk_cache`` is where the disk measure keeps each tree's last private size (``actor_resources_disk_cache.py``);
``$HSTACK_ACTOR_DISK_CACHE`` overrides its path. A wrong shape is refused naming the file and the key.
"""
from __future__ import annotations

import os
import re
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

RUNTIMES = ("claude", "codex", "grok")
DEFAULT_POOLS: dict[str, tuple[str, ...]] = {
    "claude": ("~/ClaudeWorktrees",), "codex": ("~/CodexWorktrees",), "grok": ("~/GrokWorktrees",),
}
CONFIG_NAME = ".hstack.yaml"
DEFAULT_LAUNCH_AGENTS = "~/Library/LaunchAgents"
_KEYS = ("repos", "worktree_pools", "cache_roots", "runtime_process_names", "research_floor", "launch_agents_dir",
         "disk_cache")
_FLOOR_KEYS = ("cpus", "ram_gib", "disk_gib")
_ENV_SUFFIX = "_REPO"
DISK_CACHE_ENV = "HSTACK_ACTOR_DISK_CACHE"
DEFAULT_DISK_CACHE = "~/.hstack/actor-resources/disk-cache.json"
DEFAULT_DISK_CACHE_MAX_AGE_HOURS = 6.0


class ConfigError(Exception):
    """The layout could not be read; the message names the file and the key."""


@dataclass(frozen=True)
class Repo:
    name: str
    checkout: Path | None
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class Floor:
    """The research floor; ``declared`` is false when the config has no ``research_floor`` block, which a measure
    records as no floor at all, never as a 0 GiB one (the floor-0 measures of 2026-12-04)."""
    cpus: float = 0.0
    ram_gib: float = 0.0
    disk_gib: float = 0.0
    declared: bool = True


@dataclass(frozen=True)
class DiskCache:
    """Where the disk measure keeps each tree's last private size, and how old a size it may still reuse."""
    path: Path
    max_age_seconds: float


@dataclass(frozen=True)
class Layout:
    repos: tuple[Repo, ...]
    pools: dict[str, tuple[Path, ...]]
    cache_roots: dict[str, tuple[Path, ...]]
    runtime_names: dict[str, tuple[str, ...]]
    floor: Floor
    launch_agents: Path
    timezone: str
    notes: tuple[str, ...]
    #: None: every tree is walked on every measure (a layout built in code, not read from a config).
    disk_cache: DiskCache | None = None


def normal(name: str) -> str:
    """A directory or repo name as compared: lower case, ``_`` and ``.`` read as ``-``."""
    return re.sub(r"[_.]", "-", name.strip().lower())


def repo_named(layout: Layout, name: str) -> str | None:
    """The layout's name of the repo called ``name`` or any alias of it, else None. An alias two repos share names
    both and raises, so layout order never decides whose budget or row is judged (hstack#5640)."""
    wanted = normal(name)
    found = sorted({repo.name for repo in layout.repos if wanted == normal(repo.name) or wanted in repo.aliases})
    if len(found) > 1:
        raise ConfigError(f"repo name {name!r} is an alias of {len(found)} repos of the layout: {', '.join(found)}; "
                          "give each repo a distinct `name` and `aliases`")
    return found[0] if found else None


def default_config() -> Path:
    """The nearest ``.hstack.yaml`` above this script AS INVOKED (a symlinked copy reads its own repository's)."""
    invoked = Path(__file__).absolute()
    for parent in invoked.parents:
        if (parent / CONFIG_NAME).is_file():
            return parent / CONFIG_NAME
    return invoked.parent.parent / CONFIG_NAME


def _read_regular(path: Path) -> str:
    """The text of ``path``, refused unless the OPENED descriptor is a regular file. The open is non-blocking, so a
    FIFO with no writer returns at once instead of blocking forever, and the check is on the descriptor itself, so a
    swap of the path between a check and the open cannot slip a FIFO or a device past it."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ConfigError(f"{path}: could not be read: not a regular file (a directory, FIFO or device)")
        with os.fdopen(descriptor, encoding="utf-8", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(descriptor)


#: A tab (libyaml takes one after a colon, the Python parser refuses it) and a byte order mark (libyaml skips one at
#: the start of any line, the Python parser reads it as text).
_PYTHON_ONLY = ("\t", "\ufeff")


def _parsed(text: str, path: Path) -> object:
    """``text`` as ``yaml.safe_load`` reads it, by libyaml's parser when PyYAML was built with it: the same
    constructors for a tenth of the CPU (the agent gate reads every repo's config on each launch). A text libyaml
    refuses, or one holding a mark the two parsers read differently (``_PYTHON_ONLY``), is judged by the Python
    parser alone, so the refusals and their messages stay the same; a text libyaml alone refuses (``{b:}``) is
    named on stderr, since ``path`` then costs the slow read each time. One spelling only libyaml reads is left: a
    ``?`` inside an unquoted scalar of a flow collection, ``{a?: 1}``, read as the text it is."""
    import yaml

    loader = getattr(yaml, "CSafeLoader", None)
    if loader is not None and not any(mark in text for mark in _PYTHON_ONLY):
        try:
            found: object = yaml.load(text, Loader=loader)
            return found
        except yaml.YAMLError as error:
            accepted: object = yaml.safe_load(text)  # raises its own error when it refuses the text too
            print(f"{path}: read by PyYAML's slower Python parser, libyaml refuses it ({type(error).__name__}: "
                  f"{' '.join(str(error).split())})", file=sys.stderr)  # its text spans several lines
            return accepted
    return yaml.safe_load(text)


def _load_yaml(path: Path) -> dict[object, object]:
    import yaml

    try:
        raw = _parsed(_read_regular(path), path)
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: could not be read: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: is not valid YAML: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: the top level must be a mapping, found {type(raw).__name__}")
    return raw


def _mapping(raw: object, key: str, path: Path) -> dict[object, object]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: `{key}` must be a mapping, found {type(raw).__name__}")
    return raw


def _strings(raw: object, key: str, path: Path) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise ConfigError(f"{path}: `{key}` must be a list of non-empty strings, found {raw!r}")
    return tuple(str(item) for item in raw)


def _expand(text: str, home: Path) -> Path:
    if text == "~" or text.startswith("~/"):
        return home / text[2:]
    return Path(text)


def _slug(checkout: Path) -> str:
    """``repo.slug`` of a checkout's own ``.hstack.yaml``; "" when it has none. One that exists and cannot be read
    or parsed raises ConfigError naming it, never falling back to another name (which would charge the wrong actor)."""
    config = checkout / ".hstack.yaml"
    try:
        config.lstat()  # only NO entry is absence: a directory or a dangling link is read, and refused, below
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise ConfigError(f"{config}: could not be inspected: {exc}") from exc
    repo = _load_yaml(config).get("repo")
    slug = repo.get("slug") if isinstance(repo, dict) else None
    return slug if isinstance(slug, str) else ""


def _checkout_of(entry: dict[object, object], variable: str, where: str, config: Path, env: Mapping[str, str],
                 home: Path) -> Path | None:
    """The checkout: the environment variable when set, else the entry's ``path``, else None. A ``path`` written
    is checked whatever the environment, so a shell and the recorder accept or refuse the same config, and a
    relative one is read from the config's directory, never from the working directory of the reader."""
    fallback = entry.get("path")
    if "path" in entry and (not isinstance(fallback, str) or not fallback):
        raise ConfigError(f"{config}: `{where}.path` must be a non-empty path, found {fallback!r}")
    value = env.get(variable, "")
    if value:
        return Path(value)
    if not isinstance(fallback, str):
        return None
    expanded = _expand(fallback, home)
    return expanded if expanded.is_absolute() else config.parent / expanded


def _repo_of(entry: object, where: str, path: Path, env: Mapping[str, str], notes: list[str], home: Path) -> Repo:
    if not isinstance(entry, dict) or not isinstance(entry.get("checkout"), str) or not entry["checkout"]:
        raise ConfigError(f"{path}: `{where}` needs `checkout`, the NAME of an environment variable; found {entry!r}")
    variable = str(entry["checkout"])
    github = entry.get("repo")
    github_name = github.rsplit("/", 1)[-1] if isinstance(github, str) else ""
    checkout = _checkout_of(entry, variable, where, path, env, home)
    explicit = entry.get("name")
    name = explicit if isinstance(explicit, str) and explicit else (
        (checkout and _slug(checkout)) or github_name.lower() or (checkout.name if checkout else variable.lower()))
    if checkout is None:
        notes.append(f"repo {name}: environment variable {variable} is unset on this host and `{where}` has no "
                     "`path`, so its checkout is not a root (its pool directories still match by alias)")
    aliases = {name, github_name, variable.removesuffix(_ENV_SUFFIX), *_strings(entry.get("aliases"), where, path)}
    if checkout is not None:
        aliases.add(checkout.name)
    if isinstance(entry.get("path"), str):  # the configured checkout's name, whichever root the environment picks
        aliases.add(Path(str(entry["path"])).name)
    return Repo(str(name), checkout, tuple(sorted({normal(alias) for alias in aliases if alias})))


def _own_repo(raw: dict[object, object], path: Path, env: Mapping[str, str]) -> Repo:
    """The repository the config belongs to. Its shared checkout is ``<env_var_prefix>_REPO`` when that variable is
    set (the config may be read from a worktree copy), else the directory holding the config."""
    repo = _mapping(raw.get("repo"), "repo", path)
    slug = repo.get("slug")
    github = repo.get("github")
    prefix = repo.get("env_var_prefix")
    shared = env.get(f"{prefix}{_ENV_SUFFIX}", "") if isinstance(prefix, str) and prefix else ""
    root = Path(shared) if shared else path.resolve().parent
    name = slug if isinstance(slug, str) and slug else root.name
    aliases = {name, root.name, github.rsplit("/", 1)[-1] if isinstance(github, str) else "",
               prefix if isinstance(prefix, str) else ""}
    return Repo(name, root, tuple(sorted({normal(alias) for alias in aliases if alias})))


def _repos(raw: dict[object, object], block: dict[object, object], path: Path, env: Mapping[str, str],
           notes: list[str], home: Path) -> tuple[Repo, ...]:
    key = "actor_resources.repos"
    entries = block.get("repos")
    if entries is None:
        key = "check_platform.consumers"
        entries = _mapping(raw.get("check_platform"), "check_platform", path).get("consumers") or []
    if not isinstance(entries, list):
        raise ConfigError(f"{path}: `{key}` must be a list, found {type(entries).__name__}")
    repos = [_own_repo(raw, path, env)]
    repos += [_repo_of(entry, f"{key}[{index}]", path, env, notes, home) for index, entry in enumerate(entries)]
    names = [repo.name for repo in repos]
    twice = sorted({name for name in names if names.count(name) > 1})
    if twice:
        raise ConfigError(f"{path}: `{key}` names a repo twice: {', '.join(twice)}; give each a distinct `name`")
    return tuple(repos)


def _pools(block: dict[object, object], path: Path, home: Path) -> dict[str, tuple[Path, ...]]:
    configured = _mapping(block.get("worktree_pools"), "actor_resources.worktree_pools", path)
    unknown = sorted(str(key) for key in configured if key not in RUNTIMES)
    if unknown:
        raise ConfigError(f"{path}: `actor_resources.worktree_pools` has unknown runtimes: {', '.join(unknown)}; "
                          f"allowed: {', '.join(RUNTIMES)}")
    pools: dict[str, tuple[Path, ...]] = {}
    for runtime in RUNTIMES:
        texts = (_strings(configured[runtime], f"actor_resources.worktree_pools.{runtime}", path)
                 if runtime in configured else DEFAULT_POOLS[runtime])
        pools[runtime] = tuple(_expand(text, home) for text in texts)
    return pools


def _floor(block: dict[object, object], path: Path) -> Floor:
    if block.get("research_floor") is None:
        return Floor(declared=False)
    raw = _mapping(block.get("research_floor"), "actor_resources.research_floor", path)
    unknown = sorted(str(key) for key in raw if key not in _FLOOR_KEYS)
    if unknown:
        raise ConfigError(f"{path}: `actor_resources.research_floor` has unknown keys: {', '.join(unknown)}; "
                          f"allowed: {', '.join(_FLOOR_KEYS)}")
    values: dict[str, float] = {}
    for key in _FLOOR_KEYS:
        value = raw.get(key, 0)
        # .nan, .inf and an int past the float range (an OverflowError in float()) all fail here (hstack#5768)
        if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= sys.float_info.max:
            raise ConfigError(f"{path}: `actor_resources.research_floor.{key}` must be a finite number in "
                              f"[0, {sys.float_info.max}], found {value!r}")
        values[key] = float(value)
    return Floor(values["cpus"], values["ram_gib"], values["disk_gib"])


def _disk_cache(block: dict[object, object], path: Path, env: Mapping[str, str], home: Path) -> DiskCache:
    raw = _mapping(block.get("disk_cache"), "actor_resources.disk_cache", path)
    unknown = sorted(str(key) for key in raw if key not in ("path", "max_age_hours"))
    if unknown:
        raise ConfigError(f"{path}: `actor_resources.disk_cache` has unknown keys: {', '.join(unknown)}; "
                          "allowed: path, max_age_hours")
    where, hours = raw.get("path", DEFAULT_DISK_CACHE), raw.get("max_age_hours", DEFAULT_DISK_CACHE_MAX_AGE_HOURS)
    if not isinstance(where, str) or not where:
        raise ConfigError(f"{path}: `actor_resources.disk_cache.path` must be a path, found {where!r}")
    if isinstance(hours, bool) or not isinstance(hours, int | float) or not 0 < hours <= 24 * 365:
        raise ConfigError(f"{path}: `actor_resources.disk_cache.max_age_hours` must be a number in (0, 8760], "
                          f"found {hours!r}")
    override = env.get(DISK_CACHE_ENV)
    return DiskCache(_expand(override or where, home), float(hours) * 3600.0)


def _runtime_names(block: dict[object, object], path: Path) -> dict[str, tuple[str, ...]]:
    key = "actor_resources.runtime_process_names"
    configured = _mapping(block.get("runtime_process_names"), key, path)
    unknown = sorted(str(name) for name in configured if name not in RUNTIMES)
    if unknown:
        raise ConfigError(f"{path}: `{key}` has unknown runtimes: {', '.join(unknown)}; allowed: {', '.join(RUNTIMES)}")
    return {runtime: tuple(name.lower() for name in _strings(configured[runtime], f"{key}.{runtime}", path))
            if runtime in configured else (runtime,) for runtime in RUNTIMES}


def _cache_roots(block: dict[object, object], repos: tuple[Repo, ...], path: Path,
                 home: Path) -> dict[str, tuple[Path, ...]]:
    key = "actor_resources.cache_roots"
    configured = _mapping(block.get("cache_roots"), key, path)
    known = {repo.name for repo in repos}
    unknown = sorted(str(name) for name in configured if name not in known)
    if unknown:
        raise ConfigError(f"{path}: `{key}` names unknown repos: {', '.join(unknown)}; "
                          f"known: {', '.join(sorted(known))}")
    return {str(name): tuple(_expand(text, home) for text in _strings(texts, f"{key}.{name}", path))
            for name, texts in configured.items()}


def load_layout(path: Path, env: Mapping[str, str] | None = None, home: Path | None = None) -> Layout:
    """The layout declared by ``path`` (a ``.hstack.yaml``), with ``env`` resolving the checkout variables."""
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    raw = _load_yaml(path)
    block = _mapping(raw.get("actor_resources"), "actor_resources", path)
    unknown = sorted(str(key) for key in block if key not in _KEYS)
    if unknown:
        raise ConfigError(f"{path}: `actor_resources` has unknown keys: {', '.join(unknown)}; "
                          f"allowed: {', '.join(_KEYS)}")
    notes: list[str] = []
    repos = _repos(raw, block, path, env, notes, home)
    agents = block.get("launch_agents_dir", DEFAULT_LAUNCH_AGENTS)
    if not isinstance(agents, str) or not agents:
        raise ConfigError(f"{path}: `actor_resources.launch_agents_dir` must be a path, found {agents!r}")
    zone = _mapping(raw.get("kpi"), "kpi", path).get("timezone")
    return Layout(repos, _pools(block, path, home), _cache_roots(block, repos, path, home),
                  _runtime_names(block, path), _floor(block, path), _expand(agents, home),
                  zone if isinstance(zone, str) and zone else "UTC", tuple(notes), _disk_cache(block, path, env, home))
