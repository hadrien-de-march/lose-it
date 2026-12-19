"""Coverage map path bases and optional sound DB candidate closure configuration."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import main_ci_policy

HstackConfigError = main_ci_policy.PolicyError

_KEY = 'main_ci.coverage_impact'
_ROOT_RE = re.compile(r'[A-Za-z0-9_.][A-Za-z0-9_./-]*')
_DB_KEYS = ('import_roots', 'test_roots', 'flat_dirs', 'always_on_token')


@dataclass(frozen=True)
class DBCandidatePolicy:
    import_roots: tuple[str, ...]
    test_roots: tuple[str, ...]
    flat_dirs: tuple[str, ...] = ()
    always_on_token: str = ''


def _root(path: Path, key: str, value: object) -> str:
    if not isinstance(value, str) or not _ROOT_RE.fullmatch(value) or '..' in value.split('/'):
        raise HstackConfigError(
            f'{path}: `{key}` must be a repo-relative directory without parent segments; got {value!r}.'
        )
    return PurePosixPath(value).as_posix()


def map_root(path: Path, sub: dict[object, object]) -> str:
    """The base of paths inside the harvested map and frozen baseline; '.' by default."""
    return _root(path, f'{_KEY}.map_root', sub.get('map_root', '.'))


def _roots(path: Path, sub: dict[object, object], name: str, *, required: bool) -> tuple[str, ...]:
    key = f'{_KEY}.db_candidate_impact.{name}'
    value = sub.get(name, [])
    if not isinstance(value, list) or (required and not value):
        raise HstackConfigError(f'{path}: `{key}` must be a {"non-empty " if required else ""}list of directories.')
    values = tuple(_root(path, key, item) for item in value)
    if len(values) != len(set(values)):
        raise HstackConfigError(f'{path}: `{key}` repeats a normalized directory.')
    return values


def db_candidate_impact(path: Path, sub: dict[object, object]) -> DBCandidatePolicy | None:
    """Explicit import/test roots opt into reverse-import DB candidate selection."""
    raw = sub.get('db_candidate_impact')
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise HstackConfigError(f'{path}: `{_KEY}.db_candidate_impact` must be a mapping.')
    unknown = set(raw) - set(_DB_KEYS)
    if unknown:
        raise HstackConfigError(f"{path}: `{_KEY}.db_candidate_impact` has unknown keys: {sorted(map(str, unknown))}.")
    token = raw.get('always_on_token', '')
    if not isinstance(token, str):
        raise HstackConfigError(f'{path}: `{_KEY}.db_candidate_impact.always_on_token` must be a regex string.')
    try:
        re.compile(token)
    except re.error as exc:
        raise HstackConfigError(f'{path}: `{_KEY}.db_candidate_impact.always_on_token` is invalid: {exc}') from exc
    return DBCandidatePolicy(
        import_roots=_roots(path, raw, 'import_roots', required=True),
        test_roots=_roots(path, raw, 'test_roots', required=True),
        flat_dirs=_roots(path, raw, 'flat_dirs', required=False), always_on_token=token,
    )


def repo_path(root: str, path: str) -> str:
    """Normalize one map/baseline entry into a safe repo-relative path."""
    pure = PurePosixPath(path)
    if not path or pure.is_absolute() or ".." in pure.parts or pure.as_posix() == ".":
        raise ValueError(f"map_root {root!r}: unsafe map/baseline path {path!r}")
    return (PurePosixPath(root) / pure).as_posix()


def map_source_roots(path: Path, sub: dict[object, object]) -> tuple[tuple[str, str], ...]:
    """Explicit source-only namespace roots; test entries still use map_root."""
    key = f'{_KEY}.map_source_roots'
    raw = sub.get('map_source_roots', {})
    if not isinstance(raw, dict):
        raise HstackConfigError(f'{path}: `{key}` must be a mapping from namespace names to directories.')
    entries: list[tuple[str, str]] = []
    for name, root in raw.items():
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_-]*', name):
            raise HstackConfigError(f'{path}: `{key}` has invalid namespace name {name!r}.')
        entries.append((name, _root(path, f'{key}.{name}', root)))
    return tuple(sorted(entries))


def source_path(root: str, namespaces: tuple[tuple[str, str], ...], path: str) -> str:
    """Normalize an explicitly declared source namespace without rebasing test paths."""
    if ':' in path:
        name, entry = path.split(':', 1)
        declared = dict(namespaces)
        if name not in declared:
            raise ValueError(f'undeclared source namespace {name!r} in map path {path!r}')
        return repo_path(declared[name], entry)
    return repo_path(root, path)
