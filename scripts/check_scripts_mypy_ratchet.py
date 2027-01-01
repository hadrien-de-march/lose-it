#!/usr/bin/env python3
"""Ratchet: a change may not ADD ``mypy --strict`` errors to the Python scripts hstack renders into consumers.

hstack's ``quality`` job type-checks ``src/`` only, but a consumer runs ``mypy --strict`` over the
``scripts/`` it receives, so a typing defect in ``templates/scripts/`` reaches a consumer's sync instead of
failing here. The defect that motivated this gate: ``**dict[str, object]`` passed to keyword-only ``str`` /
``int`` parameters in ``_tracker_commit_close.py`` (fixed by hstack#6376).

WHY A RATCHET, not a full gate: measured 2026-12-13, strict mypy over four entry points already reaches 15
files and reports 63 errors. A full-tree gate would fail every PR; the existing errors shrink through
dedicated sweeps, like the size-cap backlog.

THE RULE. Head: run mypy over the ``templates/scripts/*.py`` files the change adds or modifies (mypy follows
their imports). Base: run it over the same files that exist there, plus every file that reported an error
at the head, so a newly followed import is not blamed on the change for debt it already carried. An error
is NEW when its (file, message) key occurs more often at the head than at the base. Line numbers are never
part of the key, so a shifted pre-existing error stays quiet. Errors in a followed ``.pyi`` stub count too.
An error line the gate cannot parse (no file and line), or a mypy that exits 1 with no parsed error, is a
mypy failure that prints those lines, never "no new error" (hstack#7275).

A FILE MYPY CANNOT READ. Checked as a plain script, a file with ``if __package__: from . import x`` stops mypy at
once (exit 2, "No parent module"), and nothing else is checked. A project that checks it as a package needs that
form, so it is legal here. mypy then runs again without that file, and what imports it sees ``Any``, until no such
file stops it. The error counts like any other: a new one is refused, one the base has too is quiet. Each file left
out is named on stdout. Any other stop of mypy is a failure of this gate.

STRICTNESS is the consumers': strict, ``disallow_any_explicit``, ``warn_unused_ignores``, Python 3.12; the config
file is empty, or only skips the imports of the files mypy cannot read;
sibling imports resolve through ``MYPYPATH=templates/scripts`` (the scripts bootstrap
``sys.path`` the same way).

Usage:
    python3 scripts/check_scripts_mypy_ratchet.py --base origin/main      # merge base against HEAD
    python3 scripts/check_scripts_mypy_ratchet.py --merge-commit HEAD     # CI: first parent against HEAD

Exit codes: 0 no new error (or no touched script), 1 new errors, 2 usage / git / mypy failure, or a head with no
``templates/scripts`` tree (a consumer): nothing was checked there, which must not read as clean.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

SCRIPTS_DIR = "templates/scripts"
MYPY_FLAGS = [
    "--strict",
    "--disallow-any-explicit",
    "--warn-unused-ignores",
    "--python-version",
    "3.12",
    "--no-error-summary",
    "--no-pretty",
    "--show-error-codes",
    "--no-incremental",
]
#: What mypy says before it stops at a relative import in a file it was given, or followed, as a plain script.
NO_PARENT = "No parent module -- cannot perform relative import"
ERROR_LINE = re.compile(r"^(?P<file>[^:\n]+\.pyi?):\d+: error: (?P<message>.*)$")
#: The severity of any mypy line, whatever its location looks like: the first one on the line is its own.
SEVERITY = re.compile(r"(?:^|: )(?P<severity>error|warning|note): ")
#: One error key: the file and the message, never the line.
Key = tuple[str, str]


class RatchetError(Exception):
    """A git or mypy failure that stops the gate from proving anything (exit 2)."""


def _git(repo: Path, *args: str) -> bytes:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if done.returncode != 0:
        raise RatchetError(f"git {' '.join(args)} failed in {repo}: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def touched_scripts(repo: Path, base: str, head: str) -> list[str]:
    """Python files directly under ``templates/scripts`` that ``head`` adds or modifies relative to ``base``."""
    raw = _git(repo, "diff", "--name-only", "--diff-filter=AMR", "-z", base, head, "--", SCRIPTS_DIR)
    names = [n for n in raw.decode().split("\0") if n.endswith(".py")]
    return sorted(n for n in names if n.count("/") == SCRIPTS_DIR.count("/") + 1)


def require_scripts_tree(repo: Path, head: str) -> None:
    """Refuse a ``head`` without ``templates/scripts``: its empty diff is not a clean one (WealthVibeManager#183)."""
    if not _git(repo, "ls-tree", "-d", "--full-tree", "--name-only", head, "--", SCRIPTS_DIR).strip():
        raise RatchetError(f"{head} in {repo} has no {SCRIPTS_DIR}/ tree, so nothing was checked: this gate reads "
                           "hstack's own templates; run it in an hstack checkout")


def export_revision(repo: Path, rev: str, dest: Path) -> None:
    """Extract ``templates/scripts`` of ``rev`` into ``dest``."""
    archive = _git(repo, "archive", "--format=tar", rev, "--", SCRIPTS_DIR)
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter="data")


def count_errors(output: str, returncode: int, *, where: str) -> Counter[Key]:
    """The errors of mypy's *output* by (file, message); refused when an error line has no file and line to key it
    by, or when mypy exited nonzero and nothing parsed: either would read a rejected revision as clean."""
    found: Counter[Key] = Counter()
    unparsed: list[str] = []
    for line in output.splitlines():
        match, severity = ERROR_LINE.match(line), SEVERITY.search(line)
        if match:
            found[(match["file"], match["message"])] += 1
        elif severity is not None and severity["severity"] == "error":
            unparsed.append(line)
    if unparsed or (returncode != 0 and not found):
        shown = "\n".join(unparsed) or output.strip() or "(mypy printed nothing)"
        raise RatchetError(f"mypy exited {returncode} in {where} with output this gate cannot parse:\n{shown[:2000]}")
    return found


def unreadable(errors: Iterable[Key]) -> list[str]:
    """The files of ``errors`` that stop mypy at a relative import."""
    return sorted({file for file, message in errors if message == NO_PARENT})


def _run_mypy(root: Path, files: list[str], skipped: list[str], python: str) -> subprocess.CompletedProcess[str]:
    """Strict mypy in ``root`` over ``files``; an import of a ``skipped`` file is not followed."""
    config = root / "mypy-ratchet.ini"
    # Without the second setting mypy follows a ``.pyi`` all the same.
    sections = [f"[mypy-{Path(file).stem}]\nfollow_imports = skip\nfollow_imports_for_stubs = True\n"
                for file in skipped]
    config.write_text("".join(["[mypy]\n", *sections]), encoding="utf-8")
    env = {**os.environ, "MYPYPATH": SCRIPTS_DIR, "MYPY_CACHE_DIR": str(root / ".mypy_cache")}
    command = [python, "-m", "mypy", *MYPY_FLAGS, "--config-file", str(config) if skipped else "", *files]
    try:
        return subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise RatchetError(f"cannot run {python} -m mypy in {root}: {exc}") from exc


def mypy_errors(root: Path, files: list[str], python: str) -> Counter[Key]:
    """Run strict mypy in ``root`` over ``files`` and count its errors by (file, message).

    A file mypy cannot read (module text) is left out of the next run, its own errors kept. Each run leaves out at
    least one more file, so the runs end; a stop that names no further one is a failure.
    """
    left = [f for f in files if (root / f).is_file()]
    found: Counter[Key] = Counter()
    while left:
        done = _run_mypy(root, left, unreadable(found), python)
        if done.returncode == 2 and not done.stderr.strip():
            stopped = count_errors(done.stdout, done.returncode, where=str(root))
            if further := set(unreadable(stopped)) - set(unreadable(found)):
                found.update({key: count for key, count in stopped.items() if key[0] in further})
                left = [f for f in left if f not in further]
                continue
        if done.returncode not in (0, 1) or (done.returncode == 1 and done.stderr.strip()):
            shown = (done.stderr or done.stdout).strip()[:2000]
            raise RatchetError(f"mypy exited {done.returncode} in {root}: {shown}")
        return found + count_errors(done.stdout, done.returncode, where=str(root))
    return found


def new_errors(repo: Path, base: str, head: str, python: str) -> list[str]:
    """Rendered new errors of ``head`` over ``base``; empty when nothing touched or nothing added."""
    require_scripts_tree(repo, head)
    files = touched_scripts(repo, base, head)
    if not files:
        return []
    with tempfile.TemporaryDirectory(prefix="mypy-ratchet-") as tmp:
        head_dir, base_dir = Path(tmp, "head"), Path(tmp, "base")
        export_revision(repo, head, head_dir)
        at_head = mypy_errors(head_dir, files, python)
        for file in unreadable(at_head):
            print(f"scripts mypy ratchet: {file} was not checked: mypy cannot read its relative import in a script.")
        if not at_head:
            return []
        export_revision(repo, base, base_dir)
        at_base = mypy_errors(base_dir, sorted({*files, *(f for f, _ in at_head)}), python)
    return [
        f"  {file}: {message}"
        for (file, message), count in sorted(at_head.items())
        for _ in range(count - at_base[(file, message)])
    ]


def _resolve(repo: Path, args: argparse.Namespace) -> tuple[str, str]:
    if args.merge_commit:
        return _git(repo, "rev-parse", f"{args.merge_commit}^1").decode().strip(), args.merge_commit
    return _git(repo, "merge-base", args.base, args.head).decode().strip(), args.head


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--base", default="origin/main", help="revision whose merge base with --head is compared")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--merge-commit", help="CI: compare this merge commit with its first parent")
    parser.add_argument("--python", default=sys.executable, help="interpreter that has mypy installed")
    args = parser.parse_args(argv)
    try:
        base, head = _resolve(args.repo_root, args)
        errors = new_errors(args.repo_root, base, head, args.python)
    except RatchetError as exc:
        print(f"scripts mypy ratchet: {exc}", file=sys.stderr)
        return 2
    if errors:
        print(
            f"scripts mypy ratchet: {len(errors)} new strict-mypy error(s) in {SCRIPTS_DIR}/ (consumers run this):",
            file=sys.stderr,
        )
        print("\n".join(errors), file=sys.stderr)
        print("Fix them in this change; pre-existing errors are not reported.", file=sys.stderr)
        return 1
    print("scripts mypy ratchet: no new strict-mypy error in the touched scripts.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
