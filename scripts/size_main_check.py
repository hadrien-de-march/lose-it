#!/usr/bin/env python3
"""Is main free of the size violations that came in? Red until the last one is split.

    python3 scripts/size_main_check.py --repo OWNER/NAME --sha <a commit of main> [--branch main]

Founders' decision, 25 December 2026: a push and a merge may defer a size with ``Size deferred: <why now>``; main then
shows it, and stays red until it is gone. ``.github/workflows/main-size-limits.yml`` runs this for every push to main,
and the main-red follower puts each line it prints in its issue.

THE BASE is the newest commit of main, before the judged one, whose run of this workflow was green. All that came in
since is judged together, by ``check_function_size_cap.py`` beside this file, so the base stays where it is while main
is red, and a file that comes back under its limit turns main green. The green runs on GitHub are the only record. When
none is known yet, the base is the commit that brought the workflow file to main: older debt never counts.

NO LINE LETS A SIZE THROUGH HERE, and the settings are those of the judged commit, so an exemption merged into
``.hstack.yaml`` ends a red too.

Exit: 0 free; 1 a violation is open, one line each with the pull request that brought it; 2 not judged, or not all of it
(an unreadable answer of GitHub or git, a shallow clone, no base, a check that broke, a file that cannot be measured).
2 is red as well, never "free".
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(os.path.abspath(__file__)).parent))

from size_check_answer import ON_MAIN, Answer, NoAnswer, answer_for, git  # noqa: E402
from size_refusal import NO_SIZE  # noqa: E402

WORKFLOW = "main-size-limits.yml"
WORKFLOW_PATH = f".github/workflows/{WORKFLOW}"
CHECK_SECONDS = 300.0
GITHUB_SECONDS = 120
#: Runs on one page, and the pages GitHub gives of a filtered list of runs.
PAGE, PAGES = 100, 10
#: Earlier commits of its file and of the settings asked, newest first, since when a violation stands.
TRIES = 12
PULL_REQUEST = re.compile(r"\((#\d+)\)\s*$")
#: A number of its own, not one inside a name such as ``parse1``.
COUNT = re.compile(r"(?<!\S)\d")


class Violation(NamedTuple):
    path: str
    #: The text up to its first count: the same unit and rule at another commit, whatever its size there.
    unit: str
    text: str


def _green_runs(repo: str, branch: str, page: int) -> list[tuple[str, str]]:
    """The commit and the branch of each green run of this workflow on one page, newest first."""
    path = f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?branch={branch}&status=success&per_page={PAGE}&page={page}"
    try:
        done = subprocess.run(["gh", "api", path], capture_output=True, text=True, check=False, timeout=GITHUB_SECONDS)
        if done.returncode != 0:
            raise NoAnswer(f"`gh api {path}` failed (exit {done.returncode}): {done.stderr.strip()}")
        return [(str(row["head_sha"]), str(row["head_branch"])) for row in json.loads(done.stdout)["workflow_runs"]]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as error:
        raise NoAnswer(f"the green runs of {WORKFLOW} could not be read (`gh api {path}`): {error!r}") from error


def green_pages(repo: str, branch: str) -> Iterator[set[str]]:
    """The commits of the green runs on ``branch``, newest first. Each page costs one request, and is asked only when
    the pages before it did not answer: an old commit judged again has newer runs in front of it."""
    for page in range(1, PAGES + 1):
        runs = _green_runs(repo, branch, page)
        yield {sha for sha, on in runs if on == branch}
        if len(runs) < PAGE:
            return
    raise NoAnswer(f"none of the newest {PAGE * PAGES} green runs of {WORKFLOW} is of an earlier commit")


def base_of(root: Path, tip: str, pages: Iterable[set[str]]) -> str:
    """The newest green commit before ``tip`` on main's own line, no older than the arrival of the workflow file."""
    if git(root, "rev-parse", "--is-shallow-repository") != "false":
        raise NoAnswer("this clone is shallow: check out with fetch-depth 0")
    arrivals = git(root, "log", "--first-parent", "--diff-filter=A", "--format=%H", tip, "--", WORKFLOW_PATH).split()
    if not arrivals:
        raise NoAnswer(f"no commit of main before {tip[:12]} brought {WORKFLOW_PATH}, so there is no base")
    line = git(root, "rev-list", "--first-parent", tip).split()
    earlier = line[1:line.index(arrivals[0]) + 1]
    return next((commit for green in pages for commit in earlier if commit in green), arrivals[0])


def _ask(root: Path, base: str, commit: str) -> Answer:
    return answer_for(root, base, commit, "", seconds=CHECK_SECONDS)


def violations(root: Path, base: str, commit: str, answer: Answer) -> list[Violation]:
    """Each refused line of the check that names a file changed since ``base``."""
    changed = git(root, "diff", "--name-only", "--no-renames", "-z", base, commit).split("\0")
    found = []
    for line in answer.text.splitlines() if answer.refuses else []:
        said = line.strip()
        paths = [path for path in changed if path and said.startswith((f"{path}:", f"{path} "))]
        if line.startswith("  ") and paths:
            path = max(paths, key=len)
            found.append(Violation(path, COUNT.split(said[len(path):], maxsplit=1)[0], said))
    return found


def _name(sha: str, subject: str) -> str:
    return match[1] if (match := PULL_REQUEST.search(subject)) else sha[:12]


def _stood(root: Path, base: str, sha: str, one: Violation) -> bool:
    """Was the violation there at ``sha``? ``NoAnswer`` when its file could not be measured at that commit."""
    there = [other for other in violations(root, base, sha, _ask(root, base, sha)) if other.path == one.path]
    if any(other.unit == one.unit for other in there):
        return True
    unread = next((other.text for other in there if other.text.endswith(NO_SIZE)), "")
    if unread:
        raise NoAnswer(unread)
    return False


def brought_by(root: Path, base: str, tip: str, one: Violation) -> str:
    """The pull request since which the violation stands without a break, else its commit. A change of the settings can
    end one and bring it back while its file stays as it is."""
    rows = git(root, "log", "--first-parent", "--format=%H%x09%s", f"{base}..{tip}", "--", one.path,
               ".hstack.yaml").splitlines()
    commits = [(sha, _name(sha, subject)) for sha, _, subject in (row.partition("\t") for row in rows)]
    if not commits:
        return "an unnamed change"
    since = commits[0][1]
    for sha, name in commits[1:TRIES + 1]:
        try:
            if not _stood(root, base, sha, one):
                return since
        except NoAnswer as error:
            print(f"main-size-limits: NOTE {sha[:12]} was not judged: {' '.join(str(error).split())}", file=sys.stderr)
            return f"{since} or an earlier change"
        since = name
    return f"{since} or an earlier change" if len(commits) > TRIES + 1 else since


def judge(root: Path, repo: str, branch: str, sha: str) -> int:
    tip = git(root, "rev-parse", f"{sha}^{{commit}}")
    base = base_of(root, tip, green_pages(repo, branch))
    answer = _ask(root, base, tip)
    if not answer.refuses:
        print(f"main-size-limits: {tip[:12]} is free of size violations since {base[:12]}. {answer.text}")
        return 0
    found = violations(root, base, tip, answer)
    unread = [one for one in found if one.text.endswith(NO_SIZE)]
    sizes = [one for one in found if one not in unread]
    if unread:
        print(f"::error::{len(unread)} file(s) that came to {branch} since {base[:12]} were NOT judged. "
              "Repair each one.")
    for one in unread:
        print(f"  size not judged: {brought_by(root, base, tip, one)} {one.text}")
    if sizes or not found:
        print(f"::error::{len(sizes) or 'unnamed'} size violation(s) open on {branch} since {base[:12]}. Split each "
              "within 24 h; this check stays red until then, and no line defers it here.")
    for one in sizes:
        print(f"  open size violation: {brought_by(root, base, tip, one)} {one.text}")
    if not found:
        print(answer.text)
    return 2 if unread else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    os.environ[ON_MAIN] = "1"
    try:
        return judge(args.repo_root.resolve(), args.repo, args.branch, args.sha)
    except NoAnswer as error:
        print(f"::error::the size limits of {args.branch} were NOT judged at {args.sha[:12]}: {error}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
