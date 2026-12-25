"""The PR diff a DISMISSED grade's ledger lines are re-checked in, by the merge gate and the watchdog.

``gh pr diff`` answers HTTP 406 past GitHub's cap (20,000 lines, or 300 files). The review still grades such a PR, from
the exact commits of its checkout (``agent-review.sh``), so the gate that re-read the diff only through ``gh pr diff``
refused every dismissal a review had validly graded there, and no push could clear it. Past the cap this module reads
the same change from the pull request's own file list, for the ONE head commit the pull request names before and after
the read, and keeps the Markdown files only: a ledger line counts in no other (``ledger_entries``).

Nothing is guessed: a list shorter than the pull request's own count, a head that moved, a Markdown file GitHub gives no
patch for, or a patch that does not hold the lines GitHub counts refuses, naming it.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from typing import NamedTuple

from _deferral_theme_sections import ThemeSectionError, _json_pages

#: What ``gh pr diff`` prints on stderr past GitHub's cap (the wording ``agent-review.sh`` matches too).
_TOO_LARGE_RE = re.compile(r"too_large|diff exceeded the maximum number of", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class _Head(NamedTuple):
    """The commits and the file count a pull request names: what one read of its file list must belong to."""

    head: str
    base: str
    changed_files: int


def _run(command: list[str], what: str, timeout: float) -> subprocess.CompletedProcess[str]:
    """One read, retried on a throttle; its bytes decoded as they are (text mode makes a bare CR a line end, so ONE
    added line could forge a ledger line, #5906)."""
    from gh_backoff import bytes_call, run_with_backoff  # noqa: PLC0415 -- only a dismissal reads a diff
    try:
        return run_with_backoff(bytes_call(command, timeout), " ".join(command[:3]), timeouts=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ThemeSectionError(f"cannot read {what}: {exc}") from exc


def _api(what: str, *args: str) -> str:
    done = _run(["gh", "api", *args], what, 120)
    if done.returncode != 0:
        raise ThemeSectionError(f"cannot read {what} (rc={done.returncode}): {done.stderr.strip()}")
    return done.stdout


def _head(repo: str, pr: int) -> _Head:
    what = f"the pull request {repo}#{pr}"
    try:
        row = json.loads(_api(what, f"repos/{repo}/pulls/{pr}"))
        found = _Head(row["head"]["sha"], row["base"]["sha"], row["changed_files"])
    except (ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, ThemeSectionError):
            raise
        raise ThemeSectionError(f"{what}: unreadable answer: {exc!r}") from exc
    if not all(isinstance(sha, str) and sha for sha in found[:2]) or type(found.changed_files) is not int:
        raise ThemeSectionError(f"{what} names no head, base and file count: {found}")
    return found


def _file_diff(row: object, where: str) -> str:
    """One listed file's change as ``git diff`` writes it; ``""`` for a file that is no Markdown or did not change."""
    name = row.get("filename") if isinstance(row, Mapping) else None
    if not isinstance(row, Mapping) or not isinstance(name, str) or not name:
        raise ThemeSectionError(f"{where}: a listed file has no name: {row!r:.160}")
    if not name.lower().endswith(".md"):
        return ""
    counts, patch = (row.get("additions"), row.get("deletions")), row.get("patch")
    if counts == (0, 0):
        return ""
    if _CONTROL_RE.search(name) or not isinstance(patch, str) or not patch.startswith("@@"):
        raise ThemeSectionError(f"{where}: GitHub gives no patch for {name!r} ({counts[0]} added, {counts[1]} "
                                "deleted), so its ledger lines cannot be read; put them in a smaller Markdown file")
    lines = patch.split("\n")
    if counts != tuple(sum(line.startswith(sign) for line in lines) for sign in "+-"):
        raise ThemeSectionError(f"{where}: the patch GitHub gives for {name!r} does not hold the {counts[0]} added and "
                                f"{counts[1]} deleted lines it counts")
    return f"diff --git a/{name} b/{name}\n+++ b/{name}\n{patch}\n"


def markdown_diff(rows: Sequence[object], expected: int, where: str) -> str:
    """The diff of the Markdown files among the *rows* of a pull request's file list, which must hold *expected* files
    (GitHub lists 3,000 at most)."""
    if len(rows) != expected:
        raise ThemeSectionError(f"{where}: GitHub lists {len(rows)} of its {expected} changed files; a partial list "
                                "proves no ledger line")
    return "".join(_file_diff(row, where) for row in rows)


def _listed_diff(repo: str, pr: int) -> str:
    where = f"the changed files of {repo}#{pr}"
    before = _head(repo, pr)
    pages = _json_pages(_api(where, f"repos/{repo}/pulls/{pr}/files?per_page=100", "--paginate"), where)
    diff = markdown_diff([row for page in pages for row in page], before.changed_files, where)
    after = _head(repo, pr)
    if after != before:
        raise ThemeSectionError(f"{where} changed while they were read ({before} then {after}); read them again")
    return diff


def gh_pr_diff(repo: str, pr: int) -> str:
    """The diff of *repo*#*pr* byte for byte, for the gate and the watchdog; past GitHub's cap, its Markdown files at
    the exact head (:func:`_listed_diff`), said on stderr with GitHub's own refusal. A failed read raises naming the
    PR."""
    done = _run(["gh", "pr", "diff", str(pr), "--repo", repo], f"the diff of {repo}#{pr}", 120)
    if done.returncode == 0:
        return done.stdout
    if _TOO_LARGE_RE.search(done.stderr):
        print(f"{repo}#{pr}: gh pr diff is past GitHub's cap (rc={done.returncode}: {' '.join(done.stderr.split())}); "
              "reading its Markdown files from the pull request's file list instead", file=sys.stderr)
        return _listed_diff(repo, pr)
    raise ThemeSectionError(f"cannot read the diff of {repo}#{pr} (rc={done.returncode}): {done.stderr.strip()}")
