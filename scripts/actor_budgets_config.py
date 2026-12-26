"""The budgets of ``actor_budgets.py``: one entry per actor, read from ``.hstack.yaml`` and never written in code.

    actor_budgets:
      cpu_budgets: caps                # caps: ceilings that may sum past the cores | reservations: they may not
      history: {path: "~/.hstack/actor-resources/history.jsonl", horizon_days: 30}
      default: {<entry>}               # the budget of an actor with no entry; absent: the generic default below
      actors:
        <repo>:                        # the measure's repo name; ``other`` is the sessions in no repo
          <runtime>: {<entry>}         # claude, codex, grok, or ``none``: the repo's processes under no agent
      remote: {...}                    # the remote CI hosts and their budgets: actor_budgets_remote_config.py
      storage: {...}                   # the storage targets and their writers: actor_budgets_storage_config.py

An entry holds any of ``ai_percent_per_hour`` (% of that runtime's own weekly limit per hour), ``ram_gib``,
``cpus``, ``disk_gib`` (private GiB held) and ``disk_net_gib_per_hour``, each a number >= 0; a resource it leaves
out has no budget. It must carry ``basis`` (how the numbers were derived, and from which measure) and ``decided``
(the link of the ruling that set them), and may carry a ``note``. A change is an edit of the entry and a new
``decided``: no number lives in this module.

Two files combine by ONE rule. The config the command runs from is the measuring host's and it wins: its entry for
an actor is the budget. A repo of the host's layout may declare ``actor_budgets.actors.<its own name>`` in its own
``.hstack.yaml``; such an entry applies only where the host's config has none for that actor, so it can add a
limit and never loosen one. Its entries for other repos, its ``default`` and its ``history`` are not read.
An actor with no entry in either gets the host's ``default``, else the generic default: no resource budgeted,
which the report prints as ``no budget`` and never as within budget. A wrong shape is refused naming file and key.
"""
from __future__ import annotations

import math
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from actor_resources_config import ConfigError, _load_yaml, _mapping

BLOCK = "actor_budgets"
RESOURCES = ("ai_percent_per_hour", "ram_gib", "cpus", "disk_gib", "disk_net_gib_per_hour")
#: ``none`` is the measure's runtime of a ``<repo> (no agent)`` row.
ACTOR_RUNTIMES = ("claude", "codex", "grok", "none")
OTHER_REPO = "other"
CPU_SEMANTICS = ("caps", "reservations")
DEFAULT_HISTORY_PATH = "~/.hstack/actor-resources/history.jsonl"
DEFAULT_HORIZON_DAYS = 30.0
GENERIC_SOURCE = "generic default"
#: ``machines`` is read by the platform board (``check_platform/machine_config.py``), not here.
_KEYS = ("cpu_budgets", "history", "default", "actors", "remote", "storage", "machines")
_HISTORY_KEYS = ("path", "horizon_days")
_TEXT_KEYS = ("basis", "decided")
_ENTRY_KEYS = (*RESOURCES, *_TEXT_KEYS, "note")


@dataclass(frozen=True)
class Budget:
    """One actor's budget. ``limits`` maps a resource to its ceiling; a resource it lacks has no budget."""

    limits: Mapping[str, float]
    basis: str
    decided: str
    source: str
    note: str = ""


@dataclass(frozen=True)
class HistoryConfig:
    path: str = DEFAULT_HISTORY_PATH
    horizon_days: float = DEFAULT_HORIZON_DAYS


@dataclass(frozen=True)
class Budgets:
    actors: Mapping[tuple[str, str], Budget]
    default: Budget
    cpu_budgets: str
    history: HistoryConfig
    notes: tuple[str, ...]

    def of(self, repo: str, runtime: str) -> Budget:
        """The budget of ``repo x runtime``: its entry, else the default."""
        return self.actors.get((repo, runtime), self.default)


#: What an actor with no entry gets when the config declares no ``default``: nothing budgeted, and said so.
GENERIC_DEFAULT = Budget({}, "no `actor_budgets` entry names this actor and the config declares no `default`", "",
                         GENERIC_SOURCE)


def _unknown(raw: Mapping[object, object], allowed: Sequence[str], key: str, path: Path) -> None:
    unknown = sorted(str(name) for name in raw if name not in allowed)
    if unknown:
        raise ConfigError(f"{path}: `{key}` has unknown keys: {', '.join(unknown)}; allowed: {', '.join(allowed)}")


def _skip_newer_sections(block: dict[object, object], path: Path) -> None:
    """Drop (with ONE stderr warning) top-level keys a newer hstack added, so an older pin still reads the host's
    config (hstack#6182). Only this level is lenient: entry-level and history typos stay refused."""
    newer = [name for name in block if name not in _KEYS]
    if not newer:
        return
    for name in newer:
        del block[name]
    names = ", ".join(f"`{name}`" for name in sorted(map(str, newer)))
    print(f"{path}: {BLOCK}: {names} {'is' if len(newer) == 1 else 'are'} not known to this hstack version; "
          "skipped (sync to read it)", file=sys.stderr)


def _number(value: object, key: str, path: Path, minimum_open: bool = False) -> float:
    """A finite number >= 0 (> 0 with ``minimum_open``); a bool, a string or ``null`` is refused."""
    bound = "> 0" if minimum_open else ">= 0"
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ConfigError(f"{path}: `{key}` must be a number {bound}, found {value!r}")
    if value < 0 or (minimum_open and value == 0):
        raise ConfigError(f"{path}: `{key}` must be a number {bound}, found {value!r}")
    return float(value)


def _text(raw: Mapping[object, object], name: str, key: str, path: Path, required: bool) -> str:
    value = raw.get(name, None if required else "")
    if not isinstance(value, str) or (required and not value.strip()):
        need = "a non-empty string" if required else "a string"
        raise ConfigError(f"{path}: `{key}.{name}` must be {need}, found {value!r}")
    return value.strip()


def _entry(raw: object, key: str, path: Path) -> Budget:
    """One entry, refused naming its key when a number, ``basis`` or ``decided`` is missing or malformed."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: `{key}` must be a mapping of budgets with `basis` and `decided`, found {raw!r}")
    _unknown(raw, _ENTRY_KEYS, key, path)
    limits = {name: _number(raw[name], f"{key}.{name}", path) for name in RESOURCES if name in raw}
    if not limits:
        raise ConfigError(f"{path}: `{key}` budgets no resource; give at least one of: {', '.join(RESOURCES)}")
    basis, decided = (_text(raw, name, key, path, required=True) for name in _TEXT_KEYS)
    return Budget(limits, basis, decided, f"{path}: {key}", _text(raw, "note", key, path, required=False))


def _actors(raw: object, path: Path, known: Sequence[str] | None,
            resolve: Callable[[str], str] | None = None) -> dict[tuple[str, str], Budget]:
    """``actors.<repo>.<runtime>`` entries. With ``known``, a repo the layout does not have is refused; with
    ``resolve``, a key is checked as the name it resolves to, so any declared spelling of an alias is accepted."""
    key = f"{BLOCK}.actors"
    found: dict[tuple[str, str], Budget] = {}
    for repo, runtimes in _mapping(raw, key, path).items():
        if not isinstance(repo, str) or not repo:
            raise ConfigError(f"{path}: `{key}` keys must be repo names, found {repo!r}")
        if known is not None and (resolve(repo) if resolve is not None else repo) not in (*known, OTHER_REPO):
            raise ConfigError(f"{path}: `{key}.{repo}` names a repo this host's layout does not have; known: "
                              f"{', '.join(sorted({*known, OTHER_REPO}))}")
        entries = _mapping(runtimes, f"{key}.{repo}", path)
        _unknown(entries, ACTOR_RUNTIMES, f"{key}.{repo}", path)
        for runtime, entry in entries.items():
            found[(repo, str(runtime))] = _entry(entry, f"{key}.{repo}.{runtime}", path)
    return found


def _canonical(actors: dict[tuple[str, str], Budget], resolve: Callable[[str], str] | None,
               path: Path) -> dict[tuple[str, str], Budget]:
    """The host entries keyed by the layout's repo names; two keys that resolve to one actor are refused."""
    if resolve is None:
        return actors
    found: dict[tuple[str, str], Budget] = {}
    for (repo, runtime), budget in actors.items():
        key = (resolve(repo), runtime)
        if key in found:
            raise ConfigError(f"{path}: more than one `{BLOCK}.actors` entry resolves to {key[0]} x {key[1]}: "
                              f"{found[key].source} and {budget.source}; keep one of them")
        found[key] = budget
    return found


def _history(raw: object, path: Path) -> HistoryConfig:
    key = f"{BLOCK}.history"
    block = _mapping(raw, key, path)
    _unknown(block, _HISTORY_KEYS, key, path)
    log = block.get("path", DEFAULT_HISTORY_PATH)
    if not isinstance(log, str) or not log.strip().startswith(("/", "~/")):
        raise ConfigError(f"{path}: `{key}.path` must be an absolute path or start with `~/`, found {log!r}")
    days = _number(block.get("horizon_days", DEFAULT_HORIZON_DAYS), f"{key}.horizon_days", path, minimum_open=True)
    return HistoryConfig(log.strip(), days)


def _own_entries(name: str, config: Path, taken: Mapping[tuple[str, str], Budget],
                 notes: list[str]) -> dict[tuple[str, str], Budget]:
    """The entries repo ``name`` declares for ITSELF in its own config, less the actors the host already budgets.

    Only the entries that apply are validated: an entry for another repo, or for an actor the host budgets, is
    named in ``notes`` and never read, so a malformed one cannot stop the host's report from loading.
    """
    block = _mapping(_load_yaml(config).get(BLOCK), BLOCK, config)
    key = f"{BLOCK}.actors"
    own: dict[tuple[str, str], Budget] = {}
    for repo, raw in _mapping(block.get("actors"), key, config).items():
        if repo != name:
            for runtime in raw if isinstance(raw, dict) else ("*",):
                notes.append(f"{config}: its entry for {repo} x {runtime} is not read: a repo budgets only itself")
            continue
        entries = _mapping(raw, f"{key}.{name}", config)
        _unknown(entries, ACTOR_RUNTIMES, f"{key}.{name}", config)
        for runtime, entry in entries.items():
            actor = (name, str(runtime))
            if actor in taken:
                notes.append(f"{config}: its entry for {name} x {runtime} is not used: the host's entry wins")
            else:
                own[actor] = _entry(entry, f"{key}.{name}.{runtime}", config)
    return own


def load_budgets(path: Path, known_repos: Sequence[str] | None = None,
                 repo_configs: Mapping[str, Path] | None = None,
                 resolve: Callable[[str], str] | None = None) -> Budgets:
    """The budgets declared by ``path`` (the measuring host's ``.hstack.yaml``), completed by each repo's own.

    ``known_repos`` are the repo names of the host's layout; ``repo_configs`` maps a repo name to its own
    ``.hstack.yaml`` (see the module docstring for the one rule that combines them). ``resolve`` maps a host key
    (a repo name or an alias of it) to the layout's name BEFORE the repos' own entries are merged, so a host entry
    keyed by an alias still wins over the repo's own entry for that actor (hstack#5630).
    """
    block = _mapping(_load_yaml(path).get(BLOCK), BLOCK, path)
    _skip_newer_sections(block, path)
    semantics = block.get("cpu_budgets", CPU_SEMANTICS[0])
    if semantics not in CPU_SEMANTICS:
        raise ConfigError(f"{path}: `{BLOCK}.cpu_budgets` must be one of {', '.join(CPU_SEMANTICS)}, "
                          f"found {semantics!r}")
    actors = _canonical(_actors(block.get("actors"), path, known_repos, resolve), resolve, path)
    notes: list[str] = []
    for name, config in sorted((repo_configs or {}).items()):
        actors.update(_own_entries(name, config, dict(actors), notes))
    default = _entry(block["default"], f"{BLOCK}.default", path) if "default" in block else GENERIC_DEFAULT
    return Budgets(actors, default, str(semantics), _history(block.get("history"), path), tuple(notes))
