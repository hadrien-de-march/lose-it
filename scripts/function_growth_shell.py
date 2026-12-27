"""No shell function goes over its cap, and one already over it never grows.

Bash itself measures (``function_size_cap_shell.py``), as in ``--full-tree``: the changed files only, both sides in one
batch. Judged: ``.sh`` and ``.bash`` files, their ``.j2`` templates, and scripts without a suffix whose first line names
a shell; zsh is left out, because bash cannot read it. A bash too old to measure raises ``BashUnavailable``: the check
then has no answer, which is never "no long function".

A function that left one changed file and stands in another with the same code and the same redirections on its closing
line is moved, not new. ``regrowth.py`` runs this; ``quality.function_size_cap: false`` turns it off.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_growth import A_NEW_FUNCTION  # noqa: E402
from function_size_cap import function_cap_for, is_exempt_path  # noqa: E402
from function_size_cap_shell import ShellFunction, ShellMeasurement, measure_shell_texts  # noqa: E402
from function_size_cap_tree import SHELL, ShebangError, candidate_kind, shebang_kind  # noqa: E402
from regrowth_changes import Change  # noqa: E402
from regrowth_config import RegrowthPolicy  # noqa: E402
from size_refusal import Unmeasured, advice, longest_parts  # noqa: E402


class _Measured(NamedTuple):
    """One changed file and its functions on both sides."""

    change: Change
    before: ShellMeasurement
    after: ShellMeasurement


def judged(path: str, policy: RegrowthPolicy) -> bool:
    """Whether the path may hold shell; a name without a suffix is decided by its text. Research folders are out."""
    if policy.function_cap is None or is_exempt_path(path, policy.file_growth.exempt_paths):
        return False
    return candidate_kind(path) in (SHELL, "") and ".zsh" not in PurePosixPath(path).suffixes


def _is_shell(path: str, text: str) -> bool:
    first = text.split("\n", 1)[0] if text.startswith("#!") else ""
    if "zsh" in first:
        return False
    return candidate_kind(path) == SHELL or shebang_kind(text) == SHELL


def _measured(changes: list[Change]) -> list[_Measured]:
    texts = [(text, path.endswith(".j2")) for change in changes
             for path, text in ((change.source, change.before), (change.path, change.after))]
    answers = iter(measure_shell_texts(texts))
    return [_Measured(change, next(answers), next(answers)) for change in changes]


def _named(functions: list[ShellFunction]) -> dict[str, list[ShellFunction]]:
    """The functions by name, the longest first where a name repeats."""
    groups: dict[str, list[ShellFunction]] = {}
    for function in sorted(functions, key=lambda item: -item.count):
        groups.setdefault(function.name, []).append(function)
    return groups


def _gone(files: list[_Measured], cap: int) -> list[ShellFunction]:
    """The functions over the cap that no longer stand, under their name, in the file they were in."""
    return [function for file in files if file.after.unmeasurable is None
            for name, group in _named(file.before.functions).items()
            if name not in _named(file.after.functions)
            for function in group if function.count >= function_cap_for(file.change.source, cap=cap)]


def _moved(function: ShellFunction, gone: list[ShellFunction]) -> bool:
    """Whether it is one of those that left another file; each excuses one."""
    for index, old in enumerate(gone):
        if old == function and (old.code, old.closing) == (function.code, function.closing):
            del gone[index]
            return True
    return False


def _refused(file: _Measured, cap: int, growth: bool, gone: list[ShellFunction]) -> Iterator[str]:
    path, limit = file.change.path, function_cap_for(file.change.path, cap=cap)
    old_limit = function_cap_for(file.change.source, cap=cap)
    before = _named(file.before.functions)
    unread = f" (the text before it cannot be measured: {file.before.unmeasurable})" if file.before.unmeasurable else ""
    for name, group in _named(file.after.functions).items():
        known = before.get(name, [])
        for index, function in enumerate(group):
            was = known[index].count if index < len(known) else 0
            debt = was >= old_limit
            if function.count < limit or (debt and (function.count <= was or not growth)):
                continue
            if not was and _moved(function, gone):
                continue
            size = f"{was} -> {function.count}" if was else f"new shell function{unread}, {function.count}"
            rule = f"already at or over {limit}" if debt else f"must be under {limit}"
            yield (f"{path}: {name}: {size} executable lines, {rule}"
                   + advice(function.count - (was if debt else limit - 1), A_NEW_FUNCTION,
                            longest_parts(function.code), numbered=False))


def _unmeasurable(file: _Measured) -> Unmeasured | None:
    """The refusal of a file bash could read before, or that is new. One it never could read is only named."""
    if file.after.unmeasurable is None:
        return None
    if file.change.before and file.before.unmeasurable is not None:
        print(f"::warning::regrowth: {file.change.path}: bash could not read it before this change either, so its "
              f"functions are not measured: {file.after.unmeasurable}")
        return None
    return Unmeasured(f"{file.change.path}: its shell functions cannot be measured: {file.after.unmeasurable}")


def refusals(changes: Iterable[Change], cap: int, *, growth: bool) -> list[str]:
    """One line per shell function the change brings or pushes over the cap, or (``growth``) makes longer when it was
    over already, and per file that bash cannot read."""
    shell: list[Change] = []
    lines: list[str] = []
    for change in changes:
        try:
            if _is_shell(change.path if change.after else change.source, change.after or change.before):
                shell.append(change)
        except ShebangError as error:
            lines.append(Unmeasured(f"{change.path}: {error}; its functions are not measured"))
    files = _measured(shell)
    gone = _gone(files, cap)
    for file in files:
        unread = _unmeasurable(file)
        lines += [unread] if unread else _refused(file, cap, growth, gone)
    return lines
