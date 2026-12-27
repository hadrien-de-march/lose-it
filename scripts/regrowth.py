"""Run the checks that stop size, comments and residue from growing back, on one change.

``check_function_size_cap.py`` calls this in its diff mode, so the checks run wherever the size check runs: in the
CI ``quality`` job and before a push. A new check adds its ``judged`` and ``refusals`` here.

An urgent fix may pass with one line in a commit message, or in the pull request body that CI hands over as
``PR_BODY``: ``Regrowth allowed: <link to the issue that will undo it> <why now>``. Where the base has the urgent lane
on (``merge.urgent_lane.enabled``), the ``Danger:`` line of a fix for a declared incident counts too: its form is read
here, and the lane's own verifier checks the incident at the merge. The run prints what it let through.
``Size deferred: <why now>`` lets every size through, without a link (``size_deferral.py``), and no added comment.
No line covers source hygiene, whose exceptions stand on the line itself (``source_hygiene.py``).
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import replace
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

import big_file_growth  # noqa: E402
import block_growth  # noqa: E402
import function_growth  # noqa: E402
import function_growth_shell  # noqa: E402
import prose_ratchet  # noqa: E402
import source_hygiene  # noqa: E402
from function_size_cap_bash import BashUnavailable  # noqa: E402
from function_size_cap_tree import generated_marker  # noqa: E402
from regrowth_changes import Change, read_changes, text_before_parts  # noqa: E402
from regrowth_config import AddedProsePolicy, RegrowthPolicy, SourceHygienePolicy  # noqa: E402
from size_deferral import HOW as HOW_TO_DEFER  # noqa: E402
from size_deferral import deferral, said_lines  # noqa: E402
from size_refusal import Unmeasured  # noqa: E402
from urgent_lane_facts import DANGER_LINE_RE, base_file, parse_knobs  # noqa: E402

#: Set to 1 by the push and the merge (``size_check_answer.py``): they refuse sizes, and leave comments and residue to CI.
SIZES_ONLY = "HSTACK_SIZE_LIMITS_ONLY"
ALLOWED = re.compile(r"^Regrowth allowed: https://\S+/issues/\d+ \S.{9,}$", re.MULTILINE)
HOW = (
    "A file over the limit: put the new code in its own module, or move out at least as many lines as you add.\n"
    "A function, a class or a table over the limit: move one part with a job of its own out of it.\n"
    "Comments and docstrings: say it in fewer lines, or cut others in the same folder.\n"
    f"{HOW_TO_DEFER} It covers sizes, not comments.\n"
    "The rule and its settings: docs/engineering-standards.md, 'No regrowth'."
)


def not_ours(path: str, size_exempt: tuple[str, ...]) -> bool:
    """A migration, or a file in a folder of ``quality.size_cap_exempt_paths``: out of these checks.

    A single file listed there is not: it was let off splitting at 400 lines and the limits of its functions, classes
    and tables (:func:`_sizes`), not off the general ones.
    """
    folders = tuple(entry for entry in size_exempt if entry.endswith("/"))
    return "migrations" in PurePosixPath(path).parts or path.startswith(folders)


def _changes(repo: Path, base: str, head: str, policy: RegrowthPolicy, size_exempt: tuple[str, ...]) -> list[Change]:
    """Every hand-written change that one of the checks judges, read once for all of them."""
    def read(path: str) -> bool:
        return (big_file_growth.judged(path, policy.file_growth) or prose_ratchet.judged(path, policy.added_prose)
                or source_hygiene.judged(path, policy.source_hygiene)
                or block_growth.judged(path, policy)
                or function_growth.judged(path, policy)
                or function_growth_shell.judged(path, policy)) and not not_ours(path, size_exempt)

    if not (policy.file_growth.enabled or policy.added_prose.enabled or policy.source_hygiene.enabled
            or policy.block_size_cap or policy.function_cap):
        return []
    return [change for change in read_changes(repo, base, head, read)
            if not generated_marker(change.after or change.before)]


def _long_code(changes: list[Change], policy: RegrowthPolicy, size_exempt: tuple[str, ...],
               named: frozenset[str]) -> list[str]:
    """The refusals of long files and functions. A single file of ``quality.size_cap_exempt_paths`` keeps the general
    limits only. ``named``: files the 400-line cap already refuses, so that none is refused twice."""
    growth, cap = policy.file_growth, policy.growing_function_cap
    big = [one for one in changes if big_file_growth.judged(one.path, growth) and one.path not in named]
    held = [one for one in changes if one.path not in size_exempt]
    return (big_file_growth.refusals([one for one in big if one.path not in size_exempt], growth)
            + big_file_growth.refusals([one for one in big if one.path in size_exempt], replace(growth, code_limit=None))
            + function_growth.refusals([one for one in held if function_growth.judged(one.path, policy)], cap or 0))


def _shell_functions(changes: list[Change], policy: RegrowthPolicy, size_exempt: tuple[str, ...]) -> list[str]:
    """The refusals of long shell functions; :class:`BashUnavailable` when no bash here can measure them."""
    shell = [one for one in changes if one.path not in size_exempt and function_growth_shell.judged(one.path, policy)]
    return function_growth_shell.refusals(shell, policy.function_cap or 0, growth=bool(policy.growing_function_cap))


def _sizes(changes: list[Change], policy: RegrowthPolicy, size_exempt: tuple[str, ...],
           named: frozenset[str]) -> list[str]:
    """One line per file, function, class or table over its size limit, shell functions apart."""
    blocks = [one for one in changes if one.path not in size_exempt and block_growth.judged(one.path, policy)]
    return _long_code(changes, policy, size_exempt, named) + block_growth.refusals(blocks)


def _prose(changes: list[Change], policy: RegrowthPolicy, size_exempt: tuple[str, ...]) -> list[str]:
    """One line per folder where the change piles up comments."""
    prose = policy.added_prose

    def pays(change: Change) -> bool:
        """What was never counted (generated, or in a folder left out) makes no room when it goes."""
        source = change.source
        return (prose_ratchet.judged(source, prose) and not not_ours(source, size_exempt)
                and not generated_marker(change.before))

    worded = [change for change in changes if prose_ratchet.judged(change.path, prose)]
    return prose_ratchet.refusals(worded, prose, pays)


def _urgent_lane_on(repo: Path, base: str) -> bool:
    """Read from the base, so a change cannot switch the lane on for itself."""
    return parse_knobs(base_file(repo, base, ".hstack.yaml"), f"{base[:12]}:.hstack.yaml", Path.home()).enabled


def _allowed_by(repo: Path, base: str, head: str) -> str | None:
    """The line that lets this regrowth through."""
    said = said_lines(repo, base, head)
    danger = [line for line in said if DANGER_LINE_RE.search(line)]
    named = [line for line in said if ALLOWED.search(line)]
    if danger and _urgent_lane_on(repo, base):
        named += danger
    return named[0] if named else None


def _grown(repo: Path, base: str, head: str, refused: list[str], elsewhere: bool) -> int:
    """0 clean or let through, 1 refused; every refusal is printed either way.

    ``elsewhere``: another limit refuses this change, so it is never said to be let through.
    """
    if not refused:
        return 0
    line = _allowed_by(repo, base, head)
    verdict = f"::error::{len(refused)} regrowth(s) refused"
    if line:
        verdict = (f"::warning::'{line}' covers this regrowth, but the change is refused for another limit"
                   if elsewhere else f"::warning::regrowth let through by '{line}'")
    print(verdict)
    print("\n".join(f"  {item}" for item in refused))
    if line:
        return 0
    print(HOW)
    return 1


def _not_deferred(repo: Path, base: str, head: str, sizes: list[str]) -> list[str]:
    """``sizes``, or only what could not be measured once the change defers them: the rest is printed as a warning."""
    measured = [item for item in sizes if not isinstance(item, Unmeasured)]
    line = deferral(repo, base, head) if measured else None
    if line is None:
        return sizes
    print(f"::warning::{len(measured)} size(s) over the limits let through by '{line}'")
    print("\n".join(f"  {item}" for item in measured))
    return [item for item in sizes if isinstance(item, Unmeasured)]


def run(repo: Path, base: str, head: str, policy: RegrowthPolicy, size_exempt: tuple[str, ...] = (), *,
        refused: bool = False, named: frozenset[str] = frozenset()) -> int:
    """0 when every check passes or was let through, 1 when one refuses, 2 when none refuses and no bash here can measure
    the shell functions; all of them report. ``refused``: the caller refuses this change already, and the size of the
    files ``named``."""
    if os.environ.get(SIZES_ONLY) == "1":
        policy = replace(policy, added_prose=AddedProsePolicy(False), source_hygiene=SourceHygienePolicy(False))
    changes = _changes(repo, base, head, policy, size_exempt)
    hygiene = [change for change in changes if source_hygiene.judged(change.path, policy.source_hygiene)]
    known = text_before_parts(repo, base, head, [change.path for change in hygiene])
    residue = source_hygiene.run(hygiene, policy.source_hygiene.kinds, known)
    sizes, unmeasured = _sizes(changes, policy, size_exempt, named), False
    try:
        sizes += _shell_functions(changes, policy, size_exempt)
    except BashUnavailable as error:
        unmeasured = True
        print(f"::error::the shell functions of this change are NOT measured, so it is not clean: {error}")
    lines = _not_deferred(repo, base, head, sizes) + _prose(changes, policy, size_exempt)
    answer = max(residue, _grown(repo, base, head, lines, refused or bool(residue)))
    return 2 if unmeasured and not answer else answer
