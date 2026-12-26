#!/usr/bin/env python3
"""The ``.hstack.yaml`` policy the Main CI mode selector and its gates act on.

The canonical Main CI scripts need consumer policy at run time and may carry
none: the mode selector's ``main_ci.mode_select``, the docs-only gate's
``main_ci.docs_inert_paths``, a lane gate's ``ci_lanes[].paths``, the slot's
``main_ci.slot_lock_dir`` and ``test_job_prefixes``. The donor wrote those INTO
its scripts, and a canonical asset hardcodes no user, project or host.

It runs inside a consumer's CI job, where the ``hstack`` package is usually NOT
installed, so it re-reads the few keys it needs rather than importing
``hstack.config``. The schema stays owned by ``hstack.ci_program_policies`` and
``hstack.ci_lanes`` (validated at ``hstack sync`` time); the defaults below are
pinned equal to theirs by ``tests/test_main_ci_policy.py``.

PATH DIALECT. The one ``hstack.ci_lanes`` documents — GitHub Actions ``paths:``
filter syntax: ``*`` stays inside one segment, ``**`` crosses ``/``, ``?`` and
``+`` qualify the preceding character, ``[...]`` is a character class, and a
leading ``!`` negates with the LAST matching pattern deciding.

Every failure to read the policy is a :class:`PolicyError` naming the file and
the key, and the CLI exits :data:`EXIT_POLICY_ERROR`. Nothing here guesses a
policy the consumer did not write.

PATHS IN, PATHS OUT. The gates feed ``git diff -z`` output with ``--nul``: git QUOTES
an unusual filename otherwise, and the quoted spelling matches no pattern. A path
printed back goes through :func:`printable`, keeping the two-line output contract.

THE POLICY FILE IS PART OF EVERY LANE. Given ``--repo-root``, the file read —
``.hstack.yaml`` or wherever ``MAIN_CI_HSTACK_CONFIG`` points — selects every
lane and is never inert, and so is EVERY symlink followed to reach it, because
retargeting one changes the policy as editing the file does (:func:`resolution_chain`).

Names and patterns are STRIPPED exactly as the sync-time schema strips them,
so a declaration ``hstack sync`` accepted means the same thing here.

Guard test: tests/test_main_ci_policy.py
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

EXIT_POLICY_ERROR = 2
#: Names the ``.hstack.yaml`` to read, as the Main CI gates already document.
CONFIG_ENV = "MAIN_CI_HSTACK_CONFIG"

#: Equal to ``hstack.ci_program_policies.MainCIPolicy.docs_inert_paths``.
DEFAULT_DOCS_INERT_PATHS: tuple[str, ...] = ("docs/**/*.md", "coordination/**/*.md")

_PATTERN_CHARSET = re.compile(r"[A-Za-z0-9_./*!?\[\]{}@+,-]+")


class PolicyError(Exception):
    """The Main CI policy could not be read; the message names file and key."""


@dataclass(frozen=True)
class MainCIPolicy:
    """The subset of ``.hstack.yaml`` the Main CI scripts consume."""

    mode_select: bool
    docs_inert_paths: tuple[str, ...]
    #: ``None`` when ``ci_lanes`` is absent: no lane was declared.
    lanes: dict[str, tuple[str, ...]] | None
    #: ``main_ci.slot_lock_dir`` as written (``~`` unexpanded); ``None`` when unset.
    slot_lock_dir: str | None = None
    #: ``main_ci.test_job_prefixes``; empty declares no test job.
    test_job_prefixes: tuple[str, ...] = ()


def default_config_path() -> Path:
    """``$MAIN_CI_HSTACK_CONFIG``, else the ``.hstack.yaml`` of the checkout: ``<checkout>/scripts/``
    when synced, ``<checkout>/templates/scripts/`` in hstack's own tree (its ``scripts/`` symlink here)."""
    raw, here = os.environ.get(CONFIG_ENV, ""), Path(__file__).resolve().parent
    synced, source = here.parent / ".hstack.yaml", here.parent.parent / ".hstack.yaml"
    if raw:
        return Path(raw).expanduser()
    return source if here.parent.name == "templates" and not synced.is_file() and source.is_file() else synced


def load_policy(config_path: Path) -> MainCIPolicy:
    """Read ``main_ci`` and ``ci_lanes`` from ``config_path``, or raise."""

    raw = _read_mapping(config_path)
    block = _main_ci_block(config_path, raw)
    return MainCIPolicy(
        mode_select=_mode_select(config_path, block),
        docs_inert_paths=_docs_inert_paths(config_path, block),
        lanes=_lanes(config_path, raw),
        slot_lock_dir=_slot_lock_dir(config_path, block),
        test_job_prefixes=_test_job_prefixes(config_path, block),
    )


_DIR_CHARSET = re.compile(r"[A-Za-z0-9_~./-]+")  # as hstack.config_values.require_directory
_JOB_PREFIX_CHARSET = re.compile(r"[^\x00-\x1f\x7f]+")


def _slot_lock_dir(config_path: Path, block: dict[object, object]) -> str | None:
    value = block.get("slot_lock_dir")
    if value is None:
        return None
    directory = value.strip() if isinstance(value, str) else ""
    if not _DIR_CHARSET.fullmatch(directory) or not directory.startswith(("/", "~/")) or ".." in directory.split("/"):
        raise PolicyError(
            f"{config_path}: `main_ci.slot_lock_dir` must be an absolute or ~/ directory with no "
            f"'..' segment (letters, digits and _ ~ . / -); got {value!r}."
        )
    return directory


def _test_job_prefixes(config_path: Path, block: dict[object, object]) -> tuple[str, ...]:
    value = block.get("test_job_prefixes", [])
    if not isinstance(value, list):
        raise PolicyError(f"{config_path}: `main_ci.test_job_prefixes` must be a list; got {value!r}.")
    bad = [item for item in value if not isinstance(item, str) or not _JOB_PREFIX_CHARSET.fullmatch(item.strip())]
    if bad:
        raise PolicyError(
            f"{config_path}: `main_ci.test_job_prefixes` entries must be non-empty job-name prefixes "
            f"with no control characters; offending: {bad!r}."
        )
    return tuple(str(item).strip() for item in value)


def _read_mapping(config_path: Path) -> dict[object, object]:
    try:
        import yaml
    except ImportError as exc:
        raise PolicyError(
            f"{config_path}: cannot read the Main CI policy — PyYAML is not importable by "
            f"{sys.executable} ({exc}). Install PyYAML for that interpreter, or point "
            f"MAIN_CI_PYTHON at one that has it."
        ) from exc
    try:
        loaded: object = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PolicyError(f"{config_path}: cannot read the Main CI policy: {exc}") from exc
    if not isinstance(loaded, dict):
        raise PolicyError(f"{config_path}: must be a YAML mapping; got {type(loaded).__name__}.")
    return loaded


def _main_ci_block(config_path: Path, raw: dict[object, object]) -> dict[object, object]:
    block = raw.get("main_ci", {})
    if not isinstance(block, dict):
        raise PolicyError(f"{config_path}: `main_ci` must be a mapping; got {block!r}.")
    return block


def _mode_select(config_path: Path, block: dict[object, object]) -> bool:
    value = block.get("mode_select", False)
    if not isinstance(value, bool):
        raise PolicyError(f"{config_path}: `main_ci.mode_select` must be true or false; got {value!r}.")
    return value


def _docs_inert_paths(config_path: Path, block: dict[object, object]) -> tuple[str, ...]:
    if "docs_inert_paths" not in block:
        return DEFAULT_DOCS_INERT_PATHS
    return _patterns(config_path, "main_ci.docs_inert_paths", block["docs_inert_paths"], allow_empty=True)


def _lanes(config_path: Path, raw: dict[object, object]) -> dict[str, tuple[str, ...]] | None:
    if "ci_lanes" not in raw:
        return None
    lanes_raw = raw["ci_lanes"]
    if not isinstance(lanes_raw, list) or not lanes_raw:
        raise PolicyError(f"{config_path}: `ci_lanes` must be a non-empty list of lanes; got {lanes_raw!r}.")
    lanes: dict[str, tuple[str, ...]] = {}
    positions: dict[str, int] = {}
    for index, entry in enumerate(lanes_raw):
        key = f"ci_lanes[{index}]"
        raw_name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise PolicyError(f"{config_path}: `{key}` must be a mapping with a non-empty `name`; got {entry!r}.")
        name = raw_name.strip()
        if name in positions:
            # Keeping either declaration would be a guess about which patterns
            # the consumer meant, and one of the two guesses skips a real change.
            raise PolicyError(
                f"{config_path}: `ci_lanes[{positions[name]}]` and `{key}` both declare a lane named "
                f"{name!r}; lane names must be unique."
            )
        positions[name] = index
        lanes[name] = _patterns(config_path, f"{key}.paths", entry.get("paths"), allow_empty=False)
    return lanes


def _patterns(config_path: Path, key: str, value: object, *, allow_empty: bool) -> tuple[str, ...]:
    if not isinstance(value, list) or (not value and not allow_empty):
        raise PolicyError(f"{config_path}: `{key}` must be a list of path patterns; got {value!r}.")
    bad = [item for item in value if not isinstance(item, str) or not _PATTERN_CHARSET.fullmatch(item.strip())]
    if bad:
        raise PolicyError(
            f"{config_path}: `{key}` entries must be path patterns in the ci_lanes dialect "
            f"(letters, digits and _ . / * ! ? [ ] {{ }} @ + , -); offending: {bad!r}."
        )
    patterns = tuple(str(item).strip() for item in value)
    for pattern in patterns:
        try:
            _pattern_regex(pattern.removeprefix("!"))
        except re.error as exc:
            raise PolicyError(f"{config_path}: `{key}` pattern {pattern!r} is not a valid glob: {exc}.") from exc
    return patterns


@lru_cache(maxsize=512)
def _pattern_regex(pattern: str) -> re.Pattern[str]:
    """Translate one GitHub ``paths:`` glob (no leading ``!``) into a regex."""

    out: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif pattern[index] == "[" and "]" in pattern[index + 1 :]:
            close = pattern.index("]", index + 1)
            out.append("[" + pattern[index + 1 : close].replace("\\", "\\\\") + "]")
            index = close + 1
        else:
            out.append(_single_token(pattern[index]))
            index += 1
    # DOTALL: `**` must cross a newline inside a filename too, or such a path
    # would silently fall outside every lane that declares it.
    return re.compile("".join(out), re.DOTALL)


def _single_token(char: str) -> str:
    # `?` and `+` qualify the PRECEDING character in GitHub's dialect, which is
    # exactly what the regex quantifiers of the same spelling do.
    return {"*": "[^/]*", "?": "?", "+": "+"}.get(char, re.escape(char))


def selects(patterns: Sequence[str], path: str) -> bool:
    """Whether ``path`` is selected by ``patterns`` — last match wins."""

    selected = False
    for pattern in patterns:
        negated = pattern.startswith("!")
        body = pattern[1:] if negated else pattern
        if _pattern_regex(body).fullmatch(path):
            selected = not negated
    return selected


def is_docs_inert(policy: MainCIPolicy, path: str) -> bool:
    """Markdown no test reads. A non-``.md`` file is never inert, whatever the patterns say."""

    return path.endswith(".md") and selects(policy.docs_inert_paths, path)


def lane_patterns(policy: MainCIPolicy, lane: str, config_path: Path) -> tuple[str, ...]:
    """The declared patterns of ``lane``, or a PolicyError naming what IS declared."""

    if policy.lanes is None:
        raise PolicyError(
            f"{config_path}: no `ci_lanes` is declared, so there is no lane {lane!r} to gate. "
            f"Declare the lane (name + paths) under `ci_lanes`."
        )
    if lane not in policy.lanes:
        raise PolicyError(
            f"{config_path}: `ci_lanes` declares no lane named {lane!r}; declared: {', '.join(sorted(policy.lanes))}."
        )
    return policy.lanes[lane]


def printable(path: str) -> str:
    """``path`` on one line: control characters and undecodable bytes become ``\\xNN``."""

    out: list[str] = []
    for char in path:
        code = ord(char)
        if char == "\\":
            out.append("\\\\")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\x{code:02x}")
        elif 0xDC80 <= code <= 0xDCFF:  # a byte `surrogateescape` could not decode
            out.append(f"\\x{code - 0xDC00:02x}")
        else:
            out.append(char)
    return "".join(out)


def read_paths(data: bytes, *, nul: bool) -> list[str]:
    """Split stdin into paths; ``nul`` for ``git -z`` records (the only newline-safe form)."""

    text = data.decode("utf-8", "surrogateescape")
    return [path for path in text.split("\0" if nul else "\n") if path]


#: The kernel's own bound on symlink hops before ELOOP (SYMLOOP_MAX on Linux).
_SYMLINK_HOP_LIMIT = 40


def resolution_chain(path: Path) -> list[Path]:
    """Every path the kernel visits to open ``path``: each symlink it follows, then the file.

    Walked one component at a time, exactly as path resolution does, so a
    symlink in ANY position — the leaf, a directory, a link inside another
    link's target — is recorded before it is followed. There is no position left
    for a retargeted link to hide in.
    """

    visited: list[Path] = []
    absolute = path.absolute()
    current = Path(absolute.anchor)
    pending = list(absolute.parts[1:])
    hops = 0
    while pending and hops <= _SYMLINK_HOP_LIMIT:
        part = pending.pop(0)
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        if not candidate.is_symlink():
            current = candidate
            continue
        hops += 1
        visited.append(candidate)
        target = Path(os.readlink(candidate))
        current = Path(target.anchor) if target.is_absolute() else current
        pending = list(target.parts[1:] if target.is_absolute() else target.parts) + pending
    visited.append(current)
    return visited


def config_relpaths(config_path: Path, repo_root: Path) -> frozenset[str]:
    """Every checkout path that decides which bytes the policy is.

    Each symlink followed to reach it, and the file itself. A path outside the
    checkout is in no diff and is left out.
    """

    root = repo_root.resolve()
    found: set[str] = set()
    for visited in resolution_chain(config_path):
        try:
            found.add(visited.relative_to(root).as_posix())
        except ValueError:
            continue
    return frozenset(found)


def _first(paths: Sequence[str], wanted: bool, predicate: Callable[[str], bool]) -> str:
    return next((path for path in paths if predicate(path) is wanted), "")


def _run(args: argparse.Namespace, paths: Sequence[str]) -> str:
    config_path = Path(args.config)
    policy = load_policy(config_path)
    if args.command == "mode-select":
        return "true" if policy.mode_select else "false"
    own = config_relpaths(config_path, Path(args.repo_root)) if args.repo_root else frozenset()
    if args.command == "first-non-inert":
        return _first(paths, False, lambda path: path not in own and is_docs_inert(policy, path))
    patterns = lane_patterns(policy, args.lane, config_path)
    return _first(paths, True, lambda path: path in own or selects(patterns, path))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read the Main CI policy from .hstack.yaml.")
    parser.add_argument("--config", required=True, help="path to the consumer's .hstack.yaml")
    parser.add_argument("--nul", action="store_true", help="stdin paths are NUL-separated (`git diff -z`)")
    parser.add_argument("--repo-root", default=None, help="the checkout; makes the policy file itself count")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("mode-select", help="print true|false for main_ci.mode_select")
    commands.add_parser("first-non-inert", help="print the first stdin path that is not docs-inert")
    lane = commands.add_parser("first-lane-match", help="print the first stdin path selecting --lane")
    lane.add_argument("--lane", required=True, help="a lane name declared under ci_lanes")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    paths = [] if args.command == "mode-select" else read_paths(sys.stdin.buffer.read(), nul=args.nul)
    try:
        answer = _run(args, paths)
    except PolicyError as exc:
        print(f"main_ci_policy: {exc}", file=sys.stderr)
        return EXIT_POLICY_ERROR
    if answer:
        print(printable(answer))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
