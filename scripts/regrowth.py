"""Run the checks that stop size, comments and residue from growing back, on one change.

``check_function_size_cap.py`` calls this in its diff mode, so the checks run wherever the size check runs: in the
CI ``quality`` job and before a push. A new check adds its ``judged`` and ``refusals`` here.

An urgent fix may pass with one line in a commit message, or in the pull request body that CI hands over as
``PR_BODY``: ``Regrowth allowed: <link to the issue that will undo it> <why now>``. The run prints what it let through.
That line does not cover source hygiene, whose exceptions stand on the line itself (``source_hygiene.py``).
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

import big_file_growth  # noqa: E402
import prose_ratchet  # noqa: E402
import source_hygiene  # noqa: E402
from function_size_cap_git import WORKING_TREE, _git  # noqa: E402
from function_size_cap_tree import generated_marker  # noqa: E402
from regrowth_changes import Change, read_changes, text_before_parts  # noqa: E402
from regrowth_config import RegrowthPolicy  # noqa: E402

ALLOWED = re.compile(r"^Regrowth allowed: https://\S+/issues/\d+ \S.{9,}$", re.MULTILINE)
HOW = (
    "A file over the limit: put the new code in its own module, or move out at least as many lines as you add.\n"
    "Comments and docstrings: say it in fewer lines, or cut others in the same folder.\n"
    "The rule and its settings: docs/engineering-standards.md, 'No regrowth'."
)


def not_ours(path: str, size_exempt: tuple[str, ...]) -> bool:
    """A migration, or a file in a folder of ``quality.size_cap_exempt_paths``: out of these checks.

    A single file listed there is not: it was let off splitting at 400 lines, not off these limits.
    """
    folders = tuple(entry for entry in size_exempt if entry.endswith("/"))
    return "migrations" in PurePosixPath(path).parts or path.startswith(folders)


def _changes(repo: Path, base: str, head: str, policy: RegrowthPolicy, size_exempt: tuple[str, ...]) -> list[Change]:
    """Every hand-written change that one of the checks judges, read once for all of them."""
    def read(path: str) -> bool:
        return (big_file_growth.judged(path, policy.file_growth) or prose_ratchet.judged(path, policy.added_prose)
                or source_hygiene.judged(path, policy.source_hygiene)) and not not_ours(path, size_exempt)

    if not (policy.file_growth.enabled or policy.added_prose.enabled or policy.source_hygiene.enabled):
        return []
    return [change for change in read_changes(repo, base, head, read)
            if not generated_marker(change.after or change.before)]


def found(changes: list[Change], policy: RegrowthPolicy, size_exempt: tuple[str, ...]) -> list[str]:
    """One line per refusal of the two growth checks."""
    growth, prose = policy.file_growth, policy.added_prose

    def pays(change: Change) -> bool:
        """What was never counted (generated, or in a folder left out) makes no room when it goes."""
        source = change.source
        return (prose_ratchet.judged(source, prose) and not not_ours(source, size_exempt)
                and not generated_marker(change.before))

    big = [change for change in changes if big_file_growth.judged(change.path, growth)]
    worded = [change for change in changes if prose_ratchet.judged(change.path, prose)]
    return big_file_growth.refusals(big, growth) + prose_ratchet.refusals(worded, prose, pays)


def _allowed_by(repo: Path, base: str, head: str) -> str | None:
    """The line that lets this change through. CI's shallow clone holds the last commit only, hence the body too."""
    commits = _git(repo, "log", "--format=%B", f"{base}..{'HEAD' if head == WORKING_TREE else head}")
    line = ALLOWED.search(f"{commits}\n{os.environ.get('PR_BODY', '')}".replace("\r", ""))
    return line.group(0) if line else None


def _grown(repo: Path, base: str, head: str, refused: list[str]) -> int:
    """0 clean or let through, 1 refused; every refusal is printed either way."""
    if not refused:
        return 0
    line = _allowed_by(repo, base, head)
    verdict = f"::warning::regrowth let through by '{line}'" if line else f"::error::{len(refused)} regrowth(s) refused"
    print(verdict)
    print("\n".join(f"  {item}" for item in refused))
    if line:
        return 0
    print(HOW)
    return 1


def run(repo: Path, base: str, head: str, policy: RegrowthPolicy, size_exempt: tuple[str, ...] = ()) -> int:
    """0 when every check passes or was let through, 1 when one refuses; all of them report."""
    changes = _changes(repo, base, head, policy, size_exempt)
    hygiene = [change for change in changes if source_hygiene.judged(change.path, policy.source_hygiene)]
    known = text_before_parts(repo, base, head, [change.path for change in hygiene])
    grown = _grown(repo, base, head, found(changes, policy, size_exempt))
    return max(grown, source_hygiene.run(hygiene, policy.source_hygiene.kinds, known))
