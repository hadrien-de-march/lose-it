"""The line that lets a change over the size limits go on, and the only place that reads it.

``Size deferred: <why now>``, alone on its line in a commit message of the change or in the pull request body, with a
reason of ten characters or more (founders' decision, 25 December 2026). ``check_function_size_cap.py`` obeys it for
every size limit, so the CI quality job, the push and the merge do too: what is too long is still named, as a warning.

It covers sizes only: not added comments, not source hygiene, not a file that cannot be measured, and never a check
that gave no answer.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap_git import WORKING_TREE, _git  # noqa: E402

DEFERRED = re.compile(r"^Size deferred: \S.{9,}$")
#: Set to 1 for the check of main (``size_main_check.py``): what a line let in is then judged like the rest.
ON_MAIN = "HSTACK_SIZE_ON_MAIN"
HOW = (
    "It cannot wait? One line `Size deferred: <why now>` (10 characters or more), alone on its line in a commit "
    "message of the change or in the pull request body, lets it through the push and the merge. "
    "A push reads commit messages only. "
    "Main's size check is then red until it is split."
)


def on_main() -> bool:
    return os.environ.get(ON_MAIN) == "1"


def said_lines(repo: Path, base: str, head: str) -> list[str]:
    """The lines of the change's commit messages and of ``PR_BODY``, which CI and the merge hand over. CI's shallow
    clone holds the last commit only, hence the body too. None for the check of main."""
    if on_main():
        return []
    commits = _git(repo, "log", "--format=%B", f"{base}..{'HEAD' if head == WORKING_TREE else head}")
    return f"{commits}\n{os.environ.get('PR_BODY', '')}".splitlines()


def deferral(repo: Path, base: str, head: str) -> str | None:
    """The first line that defers the sizes of this change; None without one. Blanks at its end are no reason."""
    said = (line.rstrip() for line in said_lines(repo, base, head))
    return next((line for line in said if DEFERRED.search(line)), None)
