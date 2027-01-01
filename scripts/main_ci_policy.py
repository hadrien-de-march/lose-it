#!/usr/bin/env python3
"""The ``.hstack.yaml`` policy the Main CI mode selector and its gates act on.

The canonical Main CI scripts need consumer policy at run time and may carry
none: the mode selector's ``main_ci.mode_select``, the docs-only gate's
``main_ci.docs_inert_paths``, a lane gate's ``ci_lanes[].paths`` or ``main_ci.gated_legs``. The donor wrote
those INTO its scripts, and a canonical asset hardcodes no user, project or host.

It runs inside a consumer's CI job, where the ``hstack`` package is usually NOT
installed, so it re-reads the few keys it needs rather than importing
``hstack.config``. The schema stays owned by ``hstack.ci_program_policies`` and
``hstack.ci_lanes`` (validated at ``hstack sync`` time); the defaults below are
pinned equal to theirs by ``tests/test_main_ci/test_main_ci_policy.py``.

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
retargeting one changes the policy as editing the file does (``main_ci_policy_files``).

WITHOUT PyYAML the settings are read from the copy that ``hstack sync`` rendered beside this
script (``main_ci_policy_files.rendered_copy``), and the log says so.

Names and patterns are STRIPPED exactly as the sync-time schema strips them,
so a declaration ``hstack sync`` accepted means the same thing here.

Guard test: tests/test_main_ci/test_main_ci_policy.py
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

EXIT_POLICY_ERROR = 2
#: The policy is readable, but not the list ``main_ci.docs_read_file`` names: the gate then runs the tests.
EXIT_DOCS_READ_UNUSABLE = 3
#: Names the ``.hstack.yaml`` to read, as the Main CI gates already document.
CONFIG_ENV = "MAIN_CI_HSTACK_CONFIG"

#: Equal to ``hstack.ci_program_policies.MainCIPolicy.docs_inert_paths``.
DEFAULT_DOCS_INERT_PATHS: tuple[str, ...] = ("docs/**/*.md", "coordination/**/*.md")

_PATTERN_CHARSET = re.compile(r"[A-Za-z0-9_./*!?\[\]{}@+,-]+")
#: Equal to ``hstack.main_ci_list_knobs.DOCS_READ_FILE_RE``. Never Markdown: a change of the list must run the tests.
DOCS_READ_FILE_RE = re.compile(r"(?!(?:.*/)?\.{1,2}/)[A-Za-z0-9_.][A-Za-z0-9_./-]*\.txt")


class PolicyError(Exception):
    """The Main CI policy could not be read; the message names file and key."""


class DocsReadUnusable(PolicyError):
    """The list of documents that tests read could not be used; the message names the file and the row."""


@dataclass(frozen=True)
class MainCIPolicy:
    """The subset of ``.hstack.yaml`` the Main CI scripts consume."""

    mode_select: bool
    docs_inert_paths: tuple[str, ...]
    #: The lanes of ``ci_lanes`` and the legs of ``main_ci.gated_legs``; ``None`` when neither is declared.
    lanes: dict[str, tuple[str, ...]] | None
    docs_read_file: str | None = None
    #: What that list names; ``None`` until :func:`with_read_documents` loaded it.
    read_documents: tuple[str, ...] | None = None


def load_policy(config_path: Path) -> MainCIPolicy:
    """Read ``main_ci`` and ``ci_lanes`` from ``config_path``, or raise."""

    raw = _read_mapping(config_path) if importlib.util.find_spec("yaml") else _rendered_copy(config_path)
    block = _main_ci_block(config_path, raw)
    return MainCIPolicy(
        mode_select=_mode_select(config_path, block),
        docs_inert_paths=_docs_inert_paths(config_path, block),
        lanes=_lanes(config_path, raw),
        docs_read_file=_docs_read_file(config_path, block),
    )


def with_read_documents(policy: MainCIPolicy, repo_root: Path) -> MainCIPolicy:
    """``policy`` with the documents that tests read, or :class:`DocsReadUnusable`."""

    if policy.docs_read_file is None:
        return policy
    import main_ci_docs_read
    import main_ci_policy_files

    path = repo_root.resolve() / policy.docs_read_file
    try:
        if len(main_ci_policy_files.resolution_chain(path)) > 1:
            raise ValueError(f"{path} is reached through a symbolic link, whose target may be a document that is inert")
        return replace(policy, read_documents=main_ci_docs_read.documents(path))
    except (OSError, ValueError) as exc:
        raise DocsReadUnusable(f"`main_ci.docs_read_file` cannot be used: {exc}") from exc


def _rendered_copy(config_path: Path) -> dict[object, object]:
    import main_ci_policy_files

    try:
        return main_ci_policy_files.rendered_copy(config_path, Path(__file__).parent)
    except (OSError, ValueError) as exc:
        raise PolicyError(
            f"{config_path}: cannot read the Main CI policy: {sys.executable} has no PyYAML, and the rendered copy "
            f"cannot be used ({exc}). Install PyYAML for it, or point MAIN_CI_PYTHON at an interpreter that has it."
        ) from exc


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


def _docs_read_file(config_path: Path, block: dict[object, object]) -> str | None:
    value = block.get("docs_read_file")
    if value is None:
        return None
    if not isinstance(value, str) or not DOCS_READ_FILE_RE.fullmatch(value.strip()):
        raise PolicyError(
            f"{config_path}: `main_ci.docs_read_file` must be the path of a .txt file in the checkout; got {value!r}."
        )
    return value.strip()


def _lanes(config_path: Path, raw: dict[object, object]) -> dict[str, tuple[str, ...]] | None:
    #: (where an entry stands, where its paths stand, the entry)
    entries: list[tuple[str, str, object]] = []
    if "ci_lanes" in raw:
        lanes_raw = raw["ci_lanes"]
        if not isinstance(lanes_raw, list) or not lanes_raw:
            raise PolicyError(f"{config_path}: `ci_lanes` must be a non-empty list of lanes; got {lanes_raw!r}.")
        entries += [(f"ci_lanes[{index}]", f"ci_lanes[{index}].paths", entry) for index, entry in enumerate(lanes_raw)]
    legs = _main_ci_block(config_path, raw).get("gated_legs", {})
    if not isinstance(legs, dict):
        raise PolicyError(f"{config_path}: `main_ci.gated_legs` must map a leg to its path patterns; got {legs!r}.")
    for name, paths in legs.items():
        entries.append((f"main_ci.gated_legs.{name}", f"main_ci.gated_legs.{name}", {"name": name, "paths": paths}))
    return _paths_by_name(config_path, entries) if entries else None


def _paths_by_name(config_path: Path, entries: Sequence[tuple[str, str, object]]) -> dict[str, tuple[str, ...]]:
    lanes: dict[str, tuple[str, ...]] = {}
    places: dict[str, str] = {}
    for key, paths_key, entry in entries:
        raw_name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(entry, dict) or not isinstance(raw_name, str) or not raw_name.strip():
            raise PolicyError(f"{config_path}: `{key}` must be a mapping with a non-empty `name`; got {entry!r}.")
        name = raw_name.strip()
        if name in places:
            # Keeping either declaration would be a guess about which patterns
            # the consumer meant, and one of the two guesses skips a real change.
            raise PolicyError(
                f"{config_path}: `{places[name]}` and `{key}` both declare a lane named {name!r}; lane names must be unique."
            )
        places[name] = key
        lanes[name] = _patterns(config_path, paths_key, entry.get("paths"), allow_empty=False)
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
    """Markdown no test reads. A non-``.md`` file is never inert, and nothing is before the declared list is loaded."""

    if policy.docs_read_file is not None:
        import main_ci_docs_read

        if policy.read_documents is None or main_ci_docs_read.is_read(policy.read_documents, path):
            return False
    return path.endswith(".md") and selects(policy.docs_inert_paths, path)


def lane_patterns(policy: MainCIPolicy, lane: str, config_path: Path) -> tuple[str, ...]:
    """The declared patterns of ``lane``, or a PolicyError naming what IS declared."""

    if policy.lanes is None:
        raise PolicyError(
            f"{config_path}: no `ci_lanes` is declared, and no leg in `main_ci.gated_legs`, so there is no lane "
            f"{lane!r} to gate. Declare its name and paths under one of them."
        )
    if lane not in policy.lanes:
        raise PolicyError(
            f"{config_path}: `ci_lanes` declares no lane named {lane!r}, and `main_ci.gated_legs` no such leg; "
            f"declared: {', '.join(sorted(policy.lanes))}."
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


def _first(paths: Sequence[str], wanted: bool, predicate: Callable[[str], bool]) -> str:
    return next((path for path in paths if predicate(path) is wanted), "")


def _run(args: argparse.Namespace, paths: Sequence[str]) -> str:
    import main_ci_policy_files

    config_path = Path(args.config)
    policy = load_policy(config_path)
    if args.command == "mode-select":
        return "true" if policy.mode_select else "false"
    root = Path(args.repo_root) if args.repo_root else None
    own = main_ci_policy_files.config_relpaths(config_path, root) if root else frozenset()
    if args.command == "first-non-inert":
        policy = with_read_documents(policy, root) if root else policy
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
    lane.add_argument("--lane", required=True, help="a name declared under ci_lanes or main_ci.gated_legs")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    paths = [] if args.command == "mode-select" else read_paths(sys.stdin.buffer.read(), nul=args.nul)
    try:
        answer = _run(args, paths)
    except PolicyError as exc:
        print(f"main_ci_policy: {exc}", file=sys.stderr)
        return EXIT_DOCS_READ_UNUSABLE if isinstance(exc, DocsReadUnusable) else EXIT_POLICY_ERROR
    if answer:
        print(printable(answer))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
