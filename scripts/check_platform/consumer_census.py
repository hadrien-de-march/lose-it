"""The innovation census of the ``consumers`` section: functions a repository owns that hstack lacks.

Method (the 2026-11-14 QTP port census, hstack#4383). A function is a Python ``def`` or a shell ``name() {``.
It is an INNOVATION when a file the repository OWNS defines it and its NAME exists nowhere in hstack's tracked
code, so a renamed or split hstack module is never miscounted. Everything is read through ``git`` at a commit
(no checkout, no fetch, no GitHub call):

* hstack's tracked code is every ``.py``, ``.sh``, ``.j2``, ``.yml`` and ``.yaml`` file outside ``tests/``
  (the workflow suffixes because a consumer's workflow can define shell functions);
* the repository OWNS every ``sync_exclude`` path of its ``.hstack.yaml`` and every file matching an
  ``innovation_globs`` entry that its ``.hstack-rendered-hashes.json`` does not list (a managed file is hstack's),
  minus the ``innovation_exclude`` globs that keep domain code local.

An owned file whose path hstack EVER shipped (any commit of any ref: ``git log --all``) but no longer ships is a
RETIRED canonical file (hstack#4385): ``hstack sync`` stopped rendering it and left it behind. It is not an
innovation and is reported on the pin row instead. The history is read once per hstack commit and cached.

A code file named ``<name>.local.<suffix>`` is neither: hstack's own scripts run it where a repository has one
(``scripts/run-local-quality-gate.local.sh``), also at a path that an early hstack shipped.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from check_platform.rows import BOARD_COMMAND, MeasureError

#: Where hstack keeps what it ships: its own ``scripts/`` and ``templates/<group>/...`` (the packaged copy of the
#: templates is a byte mirror of it, so its history adds no path).
SHIPPED_PATHSPECS = ("templates", "scripts")
TEMPLATE_ROOT = "templates/"
#: Groups that render under another directory (``hstack.engine_groups.GROUP_TARGET_PREFIXES``); a test pins this copy.
GROUP_PREFIX = {"codex": ".codex", "safety-hooks": ".safety-hooks", "ci": ".github", "backend-config": "backend",
                "frontend-config": "frontend"}
#: Every ``claude*`` group (the base commands and the opt-in overlays) renders under ``.claude``.
CLAUDE_GROUP_PREFIX = "claude"
#: Groups that render at the repository root (prefix ``.``).
ROOT_GROUPS = frozenset({"ao", "suite-shards", "agent-safety", "linux-runners", "alembic", "deploy", "retro",
                         "deploy-evidence", "agent-rules"})
CODE_SUFFIXES = (".py", ".sh", ".j2", ".yml", ".yaml")
PY_FUNCTION = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", re.MULTILINE)
SHELL_FUNCTION = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(\)\s*\{", re.MULTILINE)
_OWN_EXTENSIONS = tuple(f".local{suffix}" for suffix in CODE_SUFFIXES)
MANIFEST = ".hstack-rendered-hashes.json"
HSTACK_YAML = ".hstack.yaml"
_LIST_ITEM = re.compile(r"^\s+-\s+(.*?)\s*$")

TRUSTED_SOURCE_ENV = "HSTACK_TRUSTED_SOURCE"
MANAGED_ROOT_ENV = "HSTACK_MANAGED_ROOT"
_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
_REFLOG_TIME = re.compile(r"@\{(\d+)\}")
Version = tuple[int, ...]


class NotMeasurable(RuntimeError):
    """Nothing to measure BY DECLARATION (a consumer listed with no ``checkout``): an UNMEASURED row. A read that
    failed (a missing trusted source, an unset checkout variable, a missing path) is a ``MeasureError``: UNKNOWN."""

    def __init__(self, message: str, action: str, proof: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.action = action
        self.proof = proof


class NotFound(MeasureError):
    """A source the board must read does not exist where it was looked for: UNKNOWN (exit 2), the places tried in
    ``proof`` so the row's evidence names every one, and the ``action`` that brings the source (hstack#4393)."""

    def __init__(self, command: str, detail: str, proof: tuple[str, ...], action: str) -> None:
        super().__init__(command, detail)
        self.proof = proof
        self.action = action


@dataclass(frozen=True)
class Source:
    """A git repository read at one commit."""

    root: Path
    sha: str


def git_bytes(root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    argv = ["git", "-C", str(root), *args]
    try:
        proc = subprocess.run(argv, input=stdin, capture_output=True, check=False, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MeasureError(" ".join(argv), f"{type(exc).__name__}: {exc}") from exc
    if proc.returncode != 0:
        raise MeasureError(" ".join(argv), proc.stderr.decode("utf-8", "replace").strip()[-300:])
    return proc.stdout


def git_text(root: Path, *args: str) -> str:
    return git_bytes(root, *args).decode("utf-8", "replace")


def resolve(root: Path, ref: str) -> str:
    """The commit SHA ``ref`` names in ``root``; a missing repository or ref is a named failure (``--quiet`` makes
    git print nothing for a missing ref, so the detail names the ref itself, hstack#4401)."""
    try:
        return git_text(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip()
    except MeasureError as exc:
        raise MeasureError(exc.command, f"ref {ref} does not resolve to a commit in {root}: "
                                        f"{exc.detail or 'git printed nothing (the ref is missing)'}") from exc


@dataclass(frozen=True)
class Hstack:
    """The hstack side: its release tags and the commit whose tracked code names the functions it has."""

    source: Source
    ref: str
    newest: Version
    versions: tuple[Version, ...]
    #: Hours since ``source`` was last fetched; ``None``: no record of any fetch.
    fetched_hours: float | None = None
    #: The ``check_platform.trusted_source_max_age_hours`` knob.
    max_age_hours: int = 24

    @property
    def newest_tag(self) -> str:
        return "v" + ".".join(map(str, self.newest))

    @property
    def stale_note(self) -> str | None:
        """Why the rows WARN: the source's last fetch is older than the knob, or unrecorded (hstack#4393)."""
        hours = self.fetched_hours
        if hours is not None and hours <= self.max_age_hours:
            return None
        age = "has no fetch record" if hours is None else f"was last fetched {hours:.1f} h ago"
        return (f"hstack source {self.source.root} {age} (limit {self.max_age_hours} h): "
                f"its tags and code may miss a newer release")

    @property
    def stale_action(self) -> str:
        return f"`git -C {self.source.root} fetch --tags origin main`, then rerun {BOARD_COMMAND} --section consumers"


def fetch_hours(root: Path, now_seconds: float) -> float | None:
    """Hours since the last fetch into ``root``: the mtime of ``FETCH_HEAD``, else the newest reflog entry of
    ``origin/main`` (a clone writes no ``FETCH_HEAD``); ``None``: neither exists."""
    fetch_head = Path(git_text(root, "rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD").strip())
    if fetch_head.is_file():
        return max(0.0, now_seconds - fetch_head.stat().st_mtime) / 3600
    entry = git_text(root, "reflog", "show", "--date=unix", "--format=%gd", "-n", "1", "origin/main").strip()
    found = _REFLOG_TIME.search(entry)
    return None if found is None else max(0.0, now_seconds - int(found.group(1))) / 3600


def read_hstack(root: Path, now_seconds: float, max_age_hours: int) -> Hstack:
    """Tags from ``root``'s own git and the code at its ``origin/main``. A failed read of ``origin/main`` raises (the
    row is UNKNOWN naming the ref and git's stderr): it never falls back to the newest tag (hstack#4401)."""
    tags = git_text(root, "tag", "--list", "v*").split()
    versions = tuple(sorted(tuple(int(n) for n in m.groups()) for tag in tags if (m := _TAG.fullmatch(tag))))
    if not versions:
        raise MeasureError(f"git -C {root} tag --list v*", "no v<major>.<minor>.<patch> release tag; fetch the tags")
    source = Source(root, resolve(root, "origin/main"))
    return Hstack(source, "origin/main", versions[-1], versions, fetch_hours(root, now_seconds), max_age_hours)


def trusted_candidates(home: Path) -> list[Path]:
    """The trusted hstack source paths in the sync's order; the first that is a git checkout is used."""
    explicit = os.environ.get(TRUSTED_SOURCE_ENV)
    if explicit:
        return [Path(explicit)]
    managed = os.environ.get(MANAGED_ROOT_ENV)
    return [*([Path(managed) / "repos" / "hstack"] if managed else []), home / ".hstack" / "repos" / "hstack"]


def trusted_hstack(home: Path, now_seconds: float, max_age_hours: int) -> Hstack:
    tried = trusted_candidates(home)
    for path in tried:
        if (path / ".git").exists():
            return read_hstack(path, now_seconds, max_age_hours)
    raise NotFound(
        f"find the trusted hstack source (${TRUSTED_SOURCE_ENV}, ${MANAGED_ROOT_ENV}, ~/.hstack)",
        f"no trusted hstack source found; tried {', '.join(map(str, tried))}",
        tuple(f"tried {path}: not a git checkout" for path in tried),
        f"set ${TRUSTED_SOURCE_ENV} to an hstack checkout, or run `hstack sync` once so the managed checkout exists",
    )


def tracked(source: Source) -> list[str]:
    return [line for line in git_text(source.root, "ls-tree", "-r", "--name-only", source.sha).splitlines() if line]


def read_blobs(source: Source, paths: list[str]) -> dict[str, str]:
    """The text of each path at the commit, through ONE ``git cat-file --batch`` (a missing path is absent)."""
    if not paths:
        return {}
    request = "".join(f"{source.sha}:{path}\n" for path in paths).encode()
    out, texts, pos = git_bytes(source.root, "cat-file", "--batch", stdin=request), {}, 0
    for path in paths:
        end = out.index(b"\n", pos)
        header = out[pos:end].split()
        pos = end + 1
        if header[-1] == b"missing":
            continue
        size = int(header[2])
        texts[path] = out[pos:pos + size].decode("utf-8", "replace")
        pos += size + 1
    return texts


def function_names(path: str, text: str) -> set[str]:
    """The names of the functions ``text`` defines: Python in ``.py`` and templates, shell elsewhere."""
    names: set[str] = set()
    if path.endswith((".py", ".j2")):
        names |= set(PY_FUNCTION.findall(text))
    if not path.endswith(".py"):
        names |= set(SHELL_FUNCTION.findall(text))
    return names


def is_code(path: str) -> bool:
    return path.endswith(CODE_SUFFIXES)


def is_own_extension(path: str) -> bool:
    """A file by which a repository extends a script of hstack: never retired, and no innovation to centralize."""
    return path.endswith(_OWN_EXTENSIONS)


@dataclass(frozen=True)
class History:
    """The consumer-side code paths hstack has ever shipped, and the ones it ships at the commit read."""

    ever: frozenset[str]
    current: frozenset[str]

    def retired(self, path: str) -> bool:
        return path in self.ever and path not in self.current


def group_prefix(group: str) -> str:
    """The directory a template group renders under in a consumer (``""``: the repository root)."""
    if group in ROOT_GROUPS:
        return ""
    return ".claude" if group.startswith(CLAUDE_GROUP_PREFIX) else GROUP_PREFIX.get(group, group)


def rendered_path(source_path: str) -> str | None:
    """The consumer path an hstack source path renders to: ``scripts/x`` as it is, ``templates/<group>/<rest>``
    under its group's target prefix with ``.j2`` and ``.example`` dropped. ``None``: not a rendered code file, or one of
    the repository's own (:func:`is_own_extension`)."""
    rendered = source_path
    if source_path.startswith(TEMPLATE_ROOT):
        group, _, rest = source_path[len(TEMPLATE_ROOT):].partition("/")
        if not rest:
            return None
        prefix = group_prefix(group)
        rendered = f"{prefix}/{rest}" if prefix else rest
    for suffix in (".j2", ".example"):
        rendered = rendered.removesuffix(suffix)
    return rendered if is_code(rendered) and not is_own_extension(rendered) else None


def rendered_set(source_paths: list[str]) -> frozenset[str]:
    return frozenset(path for source in source_paths if (path := rendered_path(source)) is not None)


def shipped_history(hstack: Source) -> dict[str, list[str]]:
    """``{"ever": [...], "current": [...]}``, JSON-safe so the board can cache it: ONE ``git log --all`` over every
    path hstack has shipped (``--no-renames``, so a renamed file's old path is listed too) and one ``ls-tree``."""
    logged = git_bytes(hstack.root, "log", "--all", "--no-renames", "--name-only", "-z", "--format=", "--",
                       *SHIPPED_PATHSPECS).decode("utf-8", "replace")
    now = git_bytes(hstack.root, "ls-tree", "-r", "--name-only", "-z", hstack.sha, "--",
                    *SHIPPED_PATHSPECS).decode("utf-8", "replace")
    return {"ever": sorted(rendered_set(logged.split("\0"))), "current": sorted(rendered_set(now.split("\0")))}


def parse_history(raw: object) -> History:
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), list) for k in ("ever", "current")):
        raise MeasureError("read the cached hstack history", f"unexpected shape {raw!r}; delete the board cache")
    return History(frozenset(str(p) for p in raw["ever"]), frozenset(str(p) for p in raw["current"]))


@lru_cache(maxsize=4)
def _hstack_names(root: Path, sha: str) -> frozenset[str]:
    source = Source(root, sha)
    paths = [p for p in tracked(source) if is_code(p) and not p.startswith("tests/")]
    names: set[str] = set()
    for path, text in read_blobs(source, paths).items():
        names |= function_names(path, text)
    return frozenset(names)


def hstack_names(hstack: Source) -> frozenset[str]:
    """Every function name in hstack's tracked code (one scan per run and commit)."""
    return _hstack_names(hstack.root, hstack.sha)


def glob_regex(glob: str) -> re.Pattern[str]:
    """``*`` stays inside one directory, ``**`` crosses them, ``?`` is one character."""
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        char = glob[i]
        out.append("[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char))
        i += 1
    return re.compile("".join(out))


def matches(path: str, globs: tuple[str, ...]) -> bool:
    return any(glob_regex(glob).fullmatch(path) for glob in globs)


def sync_exclude(yaml_text: str) -> tuple[str, ...]:
    """The ``sync_exclude:`` list of a ``.hstack.yaml`` (a block list at the top level; no YAML library needed)."""
    items: list[str] = []
    inside = False
    for line in yaml_text.splitlines():
        if re.match(r"^sync_exclude:\s*(#.*)?$", line):
            inside = True
        elif inside and (match := _LIST_ITEM.match(line)):
            value = re.sub(r"\s+#.*$", "", match.group(1)).strip().strip("\"'")
            if value:
                items.append(value)
        elif inside and line.strip() and not line.lstrip().startswith("#"):
            inside = False
    return tuple(items)


def managed_paths(manifest_text: str | None) -> frozenset[str]:
    """The paths hstack renders into the repository (its ``.hstack-rendered-hashes.json`` keys)."""
    if manifest_text is None:
        return frozenset()
    try:
        loaded = json.loads(manifest_text)
    except ValueError as exc:
        raise MeasureError(f"read {MANIFEST}", f"not JSON ({exc})") from exc
    if not isinstance(loaded, dict):
        raise MeasureError(f"read {MANIFEST}", f"expected an object of path to hash, got {type(loaded).__name__}")
    return frozenset(str(key) for key in loaded)


def owned_files(files: list[str], excluded: tuple[str, ...], managed: frozenset[str], globs: tuple[str, ...],
                left_out: tuple[str, ...]) -> list[str]:
    """The code files the repository owns: sync-excluded ones, plus unmanaged ones under the globs."""
    owned = [path for path in files if is_code(path) and not matches(path, left_out)
             and (matches(path, excluded) or (path not in managed and matches(path, globs)))]
    return sorted(owned)


def census(consumer: Source, hstack: Source, globs: tuple[str, ...], left_out: tuple[str, ...],
           history: History) -> dict[str, object]:
    """``{"owned": n, "novel": {path: [names hstack lacks]}, "retired": [paths]}``: JSON-safe and cacheable.

    A retired file is reported whatever ``left_out`` says (domain code is never a path hstack once shipped)."""
    config = read_blobs(consumer, [HSTACK_YAML, MANIFEST])
    managed = managed_paths(config.get(MANIFEST))
    candidates = [path for path in owned_files(tracked(consumer), sync_exclude(config.get(HSTACK_YAML, "")), managed,
                                               globs, ()) if not is_own_extension(path)]
    # A manifest path is still rendered by hstack, even when `sync_exclude` also keeps it: never retired.
    retired = [path for path in candidates if path not in managed and history.retired(path)]
    owned = [path for path in candidates if path not in retired and not matches(path, left_out)]
    known = hstack_names(hstack)
    novel: dict[str, list[str]] = {}
    for path, text in read_blobs(consumer, owned).items():
        names = sorted(function_names(path, text) - known)
        if names:
            novel[path] = names
    return {"owned": len(owned), "novel": novel, "retired": retired}


@dataclass(frozen=True)
class Census:
    owned: int
    novel: dict[str, list[str]]
    retired: tuple[str, ...]


def parse_census(raw: object) -> Census:
    """The typed census from its cached JSON; any other shape is a named failure, never a guess."""
    if (not isinstance(raw, dict) or not isinstance(raw.get("novel"), dict) or not isinstance(raw.get("owned"), int)
            or not isinstance(raw.get("retired"), list)):
        raise MeasureError("read the cached census", f"unexpected shape {raw!r}; delete the board cache")
    novel = {str(path): [str(n) for n in names] for path, names in raw["novel"].items()}
    return Census(raw["owned"], novel, tuple(str(path) for path in raw["retired"]))


def top_files(novel: dict[str, list[str]], limit: int = 10) -> list[tuple[str, int]]:
    """The files with the most innovations, biggest first."""
    return sorted(((path, len(names)) for path, names in novel.items()), key=lambda item: (-item[1], item[0]))[:limit]
