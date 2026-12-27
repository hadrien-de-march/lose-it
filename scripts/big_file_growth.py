"""No file goes over its limit, and a file already over it never grows.

The limit is 800 lines for test code, under 400 for other code (``code_limit``), 2,000 for documents and settings.

The 400-line cap of ``check_function_size_cap.py`` reads Python only and lets a file already over it grow. This one
reads every language. ``regrowth.py`` runs it; its settings are ``quality.file_growth`` (``regrowth_config.py``).
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import is_exempt_path, is_test_path, physical_lines  # noqa: E402
from regrowth_changes import Change  # noqa: E402
from regrowth_config import FileGrowthPolicy  # noqa: E402
from size_refusal import advice, longest_parts  # noqa: E402

#: Written by a tool, one entry after the other.
RECORDS = ("CHANGELOG.md", "pnpm-lock.yaml")
#: The list of paths a generator writes inside a script: it grows with every file added anywhere.
SCRIPT_TEST = re.compile(r"\.(test|spec)\.\w+$")
PROSE_AND_SETTINGS = (".md", ".yml", ".yaml", ".toml", ".css", ".scss", ".sql")
PATH_LIST = re.compile(r"^# CANONICAL_PATHS_BEGIN\n\w+='(\[.*?\])'\n# CANONICAL_PATHS_END$", re.MULTILINE | re.DOTALL)


def hand_lines(text: str) -> int:
    """The lines of ``text``, without its generated list of paths when it holds exactly one that reads as such."""
    blocks = PATH_LIST.findall(text)
    if len(blocks) != 1:
        return physical_lines(text)
    try:
        listed = json.loads(blocks[0])
    except ValueError:
        return physical_lines(text)
    generated = isinstance(listed, list) and all(isinstance(item, str) for item in listed)
    return physical_lines(text) - (physical_lines(blocks[0]) if generated else 0)


def _suffix(path: str) -> str:
    """The language suffix: a template or a part is judged as the file it makes."""
    return PurePosixPath(PurePosixPath(path).name.removesuffix(".j2").removesuffix(".part")).suffix


def judged(path: str, policy: FileGrowthPolicy) -> bool:
    """Whether the limit reads this path."""
    return (policy.enabled and _suffix(path) in ("", *policy.suffixes) and PurePosixPath(path).name not in RECORDS
            and not is_exempt_path(path, policy.exempt_paths))


def _is_test_code(path: str) -> bool:
    """Test code in any language; a document or a settings file beside the tests is not."""
    folders = {"e2e", "__tests__"}.intersection(PurePosixPath(path).parts)
    return _suffix(path) not in PROSE_AND_SETTINGS and bool(is_test_path(path) or folders or SCRIPT_TEST.search(path))


def limit_of(path: str, policy: FileGrowthPolicy) -> int:
    """The most lines the file may have. ``code_limit`` is the first count that is too long, like the 400-line cap."""
    if _is_test_code(path):
        return min(policy.limit, policy.test_limit)
    if policy.code_limit is None or _suffix(path) in PROSE_AND_SETTINGS:
        return policy.limit
    return min(policy.limit, policy.code_limit - 1)


def _is_source(change: Change) -> bool:
    """A file without a suffix counts when it is a script."""
    return bool(_suffix(change.path) or change.after.startswith("#!"))


def refusals(changes: Iterable[Change], policy: FileGrowthPolicy) -> list[str]:
    """One line per file the change leaves over the limit and longer than before."""
    grown: list[str] = []
    for change in changes:
        before, after = hand_lines(change.before), hand_lines(change.after)
        limit = limit_of(change.path, policy)
        if after > max(limit, before) and _is_source(change):
            was = f"{before} -> {after} lines" if change.before else f"new file, {after} lines"
            also = f" (and {change.copies} identical copies)" if change.copies else ""
            how = "; split it by behaviour into test_<thing>_<part>.py" if _is_test_code(change.path) else ""
            parts = longest_parts(change.after, document=_suffix(change.path) == ".md")
            grown.append(f"{change.path}: {was}, limit {limit}{also}{how}"
                         + advice(after - max(limit, before), "another file", parts))
    return grown
