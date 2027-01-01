#!/usr/bin/env python3
"""Refuse a change that undoes a whole commit of main without saying so.

    python3 scripts/main_put_back.py --base origin/main

A squash made on a tree older than its merge base undoes what others merged in between, and nothing in it says so.
A file goes back when the change gives it exactly a version main had before one of its commits of the last
``WINDOW_DAYS`` days: the older content, no file where that commit added one, or the older mode of the same content. A
file the change moves to a new place does not, unless a commit of main touched that place in those days: then an older
tree can hold the file there, edited or not.

Refused: a commit undone whole. A squash of an older tree holds each file of it as that tree had it, or edited. So one
file of it goes back, and the change touches every other one, save those that main itself holds with a content it had in
those days before that commit, in any mode: the older tree can have them so too. A file that commit moved counts as
touched at both paths once its new path goes back: the content is then at neither.
Printed only: a commit undone in part; a file one of those commits added, gone, that git reads as moved to a new file;
an edited file that holds none of the lines a commit added there and all those it removed, or that lost a line which
several commits in a row wrote anew (not seen when the change's own edit stands right beside that line).

A WANTED UNDO says so, one line for each commit: ``Undoes: <commit> <why>``, or git's own ``This reverts commit <id>``.
The commit messages of the branch are read first, which needs no network, then the text of its open pull request. When
that text cannot be read, a commit undone whole is refused until it can or a commit message says so.
Where the base's ``pr_push.undo_declared_in`` is ``pull_request``, only an ``Undoes:`` line in the pull request's text
counts: the text this push brings (``PR_PUSH_BODY_FILE``, set by the push queue), else the open one's.
When git cannot be read nothing is refused: one ``WARN NOT JUDGED`` line names what failed and the push goes on.
``pr_push_static_preflight.py`` runs this as its check ``main_put_back`` and shows the ``WARN`` lines of a pass.
Exit 0 pass or not judged, 1 refused; with ``--files``, 2 when unreadable.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Collection, Iterator, Sequence
from functools import cache
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_put_back_rows import undone_in_a_row, without_cycles  # noqa: E402 (path above)
from main_put_back_words import BODY_FILE_ENV, CHECK, first, gone_back, only_the_text, refusal, unread  # noqa: E402
from pr_push_base_ref import BaseUnreadable, current_branch, open_pulls  # noqa: E402

#: Measured in the reference consumer: the two losses undid work under 2 hours old; over 3,000 merges to 2026-12-25,
#: 7 days refuse 6 others.
WINDOW_DAYS = 7
#: Measured there too: the four moves of recently added files in those merges read 75 to 100 % alike.
MOVED = "-M75%"
#: The read of the history took 1 to 6 s there, on a loaded machine.
GIT_SECONDS = 120
CHANGED = re.compile(r":(\d{6}) (\d{6}) ([0-9a-f]{40}) ([0-9a-f]{40}) ([A-Z])\d*")
UNDOES = re.compile(
    r"^(?:Undoes:[ \t]+([0-9a-f]{7,40})[ \t]+(?!<why>)\S|This reverts commit ([0-9a-f]{40}))", re.MULTILINE
)
PR_NUMBER = re.compile(r"\((#\d+)\)$")


class UnreadableError(RuntimeError):
    """Git did not give the change or the history: nothing was judged."""


class Version(NamedTuple):
    mode: str
    blob: str


ABSENT = Version("0" * 6, "0" * 40)
SUBMODULE = "160000"  # its id is a commit of another repository, not a content


class Versions(NamedTuple):
    before: Version
    after: Version

    def back_to(self, older: Version) -> bool:
        """The content decides; the mode does where the change keeps the content."""
        return self.after == older if self.before.blob == self.after.blob else self.after.blob == older.blob


class Commit(NamedTuple):
    sha: str
    parent: str
    subject: str
    files: dict[str, Versions]

    @property
    def label(self) -> str:
        number = PR_NUMBER.search(self.subject)
        return f"{self.sha[:10]} {number[1] if number else self.subject[:60]}"


class Undone(NamedTuple):
    commit: Commit
    back: dict[str, str]  # each file, and the older commit of main whose version it has again
    rewritten: list[str]
    whole: bool


def _git_bytes(repo: Path, *args: str, sent: bytes = b"") -> bytes:
    asked = f"`git {' '.join(args)}` in {repo}"
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args], input=sent, capture_output=True, check=False, timeout=GIT_SECONDS
        )
    except subprocess.TimeoutExpired as exc:
        raise UnreadableError(f"{asked} did not end within {GIT_SECONDS} s") from exc
    except OSError as exc:
        raise UnreadableError(f"{asked} did not start: {exc}") from exc
    if proc.returncode:
        said = proc.stderr.decode("utf-8", "replace").strip() or "it printed no reason"
        raise UnreadableError(f"{asked} exited {proc.returncode}: {said}")
    return proc.stdout


def _git(repo: Path, *args: str) -> str:
    return _git_bytes(repo, *args).decode("utf-8", "backslashreplace")


def changed_files(raw: str) -> tuple[dict[str, Versions], dict[str, str]]:
    """The files of one ``--raw -z`` listing, and the new path of those that were moved."""
    files: dict[str, Versions] = {}
    moved: dict[str, str] = {}
    tokens = iter(raw.strip("\n\0").split("\0") if raw.strip("\n\0") else ())
    for token in tokens:
        entry = CHANGED.fullmatch(token)
        path = next(tokens, "")
        if entry is None or not path:
            raise UnreadableError(f"git listed a change in a form this check does not know: {token[:120]!r}")
        old_mode, new_mode, old_blob, new_blob, status = entry.groups()
        before, after = Version(old_mode, old_blob), Version(new_mode, new_blob)
        new = next(tokens, "") if status in "RC" else path  # the old path, then the new one
        if not new:
            raise UnreadableError(f"git listed {path!r} as moved or copied with no new path")
        if status == "R":
            moved[path] = new
            files[path], files[new] = Versions(before, ABSENT), Versions(ABSENT, after)
        elif status == "C":  # with -B: the old path stays, rewritten, and has an entry of its own
            files[new] = Versions(ABSENT, after)
        else:
            files[path] = Versions(before, after)
    return files, moved


def history(repo: Path, since: str) -> list[Commit]:
    """The commits of main up to ``since``, newest first, over ``WINDOW_DAYS``."""
    oldest = int(_git(repo, "show", "-s", "--format=%ct", since)) - WINDOW_DAYS * 86400
    raw = _git(
        repo,
        "log",
        "--first-parent",
        "--raw",
        "-z",
        "--no-abbrev",
        "--no-renames",
        f"--max-age={oldest}",
        "--format=%x01%H%x00%P%x00%s",
        since,
    )
    commits = []
    for record in raw.split("\x01")[1:]:
        sha, parents, subject, listing = (*record.split("\0", 3), "")[:4]
        if not parents and "\nparent " in _git(repo, "cat-file", "commit", sha):
            raise UnreadableError(
                f"the history of main stops at {sha[:10]}, inside the last {WINDOW_DAYS} days: "
                f"{repo} is a shallow clone; run git fetch --unshallow"
            )
        commits.append(Commit(sha, parents.partition(" ")[0] or "none", subject, changed_files(listing)[0]))
    if not commits or commits[0].sha != since:
        raise UnreadableError(f"git log gave no history of main from the merge base {since[:10]}")
    return commits


@cache
def moves_of(repo: Path, parent: str, sha: str) -> dict[str, str]:
    """The files one commit of main moved, each with its new path. ``-B`` also sees a move onto a path that existed."""
    return changed_files(_git(repo, "diff-tree", "-r", "--raw", "-z", "--no-abbrev", "-B", MOVED, parent, sha))[1]


def _moved_to(repo: Path, commit: Commit, path: str) -> str:
    """Where ``commit`` moved ``path``, or ``path`` itself. A file the commit added came from nowhere."""
    if path not in commit.files or commit.files[path].before == ABSENT:
        return path
    return moves_of(repo, commit.parent, commit.sha).get(path, path)


def _went_back(change: dict[str, Versions], commits: Sequence[Commit]) -> dict[str, dict[str, str]]:
    """For each commit, its files that ``change`` gives an older version of main, and the commit that is from."""
    back: dict[str, dict[str, str]] = defaultdict(dict)
    for path, versions in change.items():
        theirs = [commit for commit in commits if path in commit.files]
        # One content in two modes: the state that also has the change's mode is the one it goes back to.
        exact = any(versions.after == commit.files[path].before for commit in theirs)
        for number, commit in enumerate(theirs, 1):
            before = commit.files[path].before
            if versions.after == before if exact else versions.back_to(before):
                for newer in theirs[:number]:
                    back[newer.sha][path] = commit.parent
                break
    return back


def _moved_on(moved: dict[str, str], back: dict[str, dict[str, str]], commits: Sequence[Commit]) -> set[str]:
    """The files the change itself moves to a new place: one that no commit of main in the window touched."""
    gone = {path for files in back.values() for path in files}
    known = {path for commit in commits for path in commit.files}  # an older tree can bring any of these back
    return {old for old, new in moved.items() if old in gone and new not in gone and new not in known}


def undone(repo: Path, change: dict[str, Versions], moved: dict[str, str], commits: Sequence[Commit]) -> list[Undone]:
    """The commits that ``change`` undoes, newest first."""
    back = _went_back(change, commits)
    own = _moved_on(moved, back, commits)
    now = {path: versions.after.blob for commit in reversed(commits) for path, versions in commit.files.items()}
    held: dict[str, set[str]] = defaultdict(set)  # each file's contents in the states of main before the commit at hand
    found = []
    for commit in reversed(commits):
        for path, versions in commit.files.items():
            held[path].add(versions.before.blob)
        files = back.get(commit.sha, {})
        lost = {path: older for path, older in files.items() if path not in own}
        if not lost:
            continue
        whole = all(
            path in change or now[path] in held[path] or _moved_to(repo, commit, path) in lost for path in commit.files
        )
        # In a commit undone whole, a move the change seems to make can be a new file that is like the lost one.
        listed = files if whole else lost
        found.append(
            Undone(commit, listed, [path for path in commit.files if path in change and path not in listed], whole)
        )
    return found[::-1]


def _lines(repo: Path, blobs: Collection[str]) -> dict[str, list[bytes]]:
    """The lines of each content that are not blank, all read by one git."""
    asked = sorted(blobs)
    raw = (
        _git_bytes(repo, "cat-file", "--batch", sent="".join(f"{blob}\n" for blob in asked).encode()) if asked else b""
    )
    found, at = {}, 0
    for blob in asked:
        end = raw.find(b"\n", at)
        header = raw[at : max(end, at)].decode("utf-8", "replace").split(" ")
        if len(header) != 3 or header[:2] != [blob, "blob"]:
            raise UnreadableError(f"git cat-file in {repo} gave {' '.join(header)!r} for the content {blob}")
        at = end + 1 + int(header[2])
        found[blob] = [line for line in raw[end + 1 : at].splitlines() if line.strip()]
        at += 1
    return found


def edited_back(
    repo: Path, change: dict[str, Versions], commits: Sequence[Commit], named: Collection[tuple[str, str]]
) -> dict[str, list[str]]:
    """For each commit, its files that the change edits and where that commit's lines, which main still has, are undone.
    ``named``: the files, each with a commit, that are not looked at because they went back whole."""
    asked = []
    for commit in commits:
        for path, (old, new) in commit.files.items():
            states = (old, new, *change[path]) if path in change and (commit.sha, path) not in named else (ABSENT,)
            if old.blob != new.blob and not any(state == ABSENT or state.mode == SUBMODULE for state in states):
                asked.append((commit, path, [state.blob for state in states]))
    lines = _lines(repo, {blob for _, _, blobs in asked for blob in blobs})
    found: dict[str, list[str]] = defaultdict(list)
    for commit, path, blobs in asked:
        old_lines, new_lines, main, mine = (set(lines[blob]) for blob in blobs)
        added, removed = new_lines - old_lines, old_lines - new_lines
        undone_in = [not added & held and removed <= held for held in (main, mine)]
        if undone_in == [False, True]:
            found[commit.label].append(path)
    for path in dict.fromkeys(path for _, path, _ in asked):
        rows = [(commit, blobs) for commit, name, blobs in asked if name == path]
        number = undone_in_a_row([lines[blobs[0]] for _, blobs in rows], *(lines[blob] for blob in rows[0][1][2:]))
        for commit, _ in without_cycles(rows[:number]):
            if path not in found[commit.label]:
                found[commit.label].append(path)
    return found


def pull_text(repo: Path, strict: bool) -> str:
    """The text of the branch's open pull request, "" when there is none. ``strict``: first the one this push brings."""
    if strict and (brought := os.environ.get(BODY_FILE_ENV)):
        return Path(brought).read_text(encoding="utf-8").replace("\r\n", "\n")
    rows = open_pulls(repo, current_branch(repo))
    return "\n".join(str(row.get("body") or "") for row in rows if isinstance(row, dict)).replace("\r\n", "\n")


def undeclared(whole: Sequence[Undone], text: str, strict: bool) -> tuple[list[Undone], str]:
    """The undone commits that ``text`` does not name, and what is wrong with it. ``strict``: with a reason only."""
    named = [line or reverts for line, reverts in UNDOES.findall(text) if line or not strict]
    other = [name for name in named if not any(item.commit.sha.startswith(name) for item in whole)]
    left = [item for item in whole if not any(item.commit.sha.startswith(name) for name in named)]
    return left, f"the text names {', '.join(other)}, which this change does not undo whole" if other else ""


def left_unsaid(repo: Path, since: str, head: str, whole: Sequence[Undone], strict: bool) -> tuple[list[Undone], str]:
    """:func:`undeclared` over the commit messages, and over the pull request's text when they leave a commit out.
    ``strict``: over that text alone."""
    text = "" if strict else _git(repo, "log", "--format=%B", f"{since}..{head}")
    left, wrong = undeclared(whole, text, strict)
    return undeclared(whole, f"{text}\n{pull_text(repo, strict)}", strict) if left else (left, wrong)


def text_alone_counts(repo: Path, base: str) -> tuple[bool, str]:
    """``pr_push.undo_declared_in`` as the base has it: no change can widen for itself where its undo may be said."""
    held = _git(repo, "ls-tree", "--name-only", "--full-tree", base, "--", ".hstack.yaml").strip()
    return only_the_text(_git(repo, "show", f"{base}:.hstack.yaml") if held else "", base)


def told(
    repo: Path, change: dict[str, Versions], moved: dict[str, str], commits: Sequence[Commit], found: Sequence[Undone]
) -> Iterator[str]:
    """What the push loses, or may lose, and is not refused for. The caller puts ``WARN`` before each line."""
    for item in found:
        how = "whole, as the change says" if item.whole else "in part, not refused"
        yield f"PUT BACK {how}: {item.commit.label}: {first(item.back)}"
    named = {(item.commit.sha, path) for item in found for path in item.back}
    own = sorted(_moved_on(moved, _went_back(change, commits), commits) - {path for _, path in named})
    if own:
        gone = first([f"{old} (git reads it as moved to {moved[old]})" for old in own])
        yield (
            f"PUT BACK or MOVED, not refused: main's {gone}: gone from its place. If the new file is another one, "
            "restore main's"
        )
    try:
        for label, paths in edited_back(repo, change, commits, named).items():
            yield (
                f"PUT BACK inside an edited file, not refused: {label}: {first(paths)} (none of the lines it added "
                "there; all those it removed, but for lines a commit named here had added)"
            )
    except UnreadableError as exc:
        yield f"NOT JUDGED {CHECK}, what the push undoes inside the files it edits: {' '.join(str(exc).split())}"


def judge(repo: Path, base: str, head: str, but: Sequence[str] | None) -> int:
    """``but``: only list the files, without those of the commits it names."""
    since = _git(repo, "merge-base", base, head).strip()
    listing = _git(repo, "diff-tree", "-r", "--raw", "-z", "--no-abbrev", MOVED, since, head)
    (change, moved), commits = changed_files(listing), history(repo, since)
    found = undone(repo, change, moved, commits)
    whole = [item for item in found if item.whole]
    if but is not None:
        print("\0".join(gone_back([item for item in whole if not item.commit.sha.startswith(tuple(but))])), end="")
        return 0
    strict, doubt = text_alone_counts(repo, base) if whole else (False, "")
    try:
        left, wrong = left_unsaid(repo, since, head, whole, strict)
    except (BaseUnreadable, OSError, ValueError) as exc:
        print(unread(whole, exc, strict) + (f" ({doubt})" if doubt else ""), file=sys.stderr)
        return 1
    if left:
        wrong = "; ".join(said for said in (doubt, wrong) if said)
        print(refusal(left, [item for item in whole if item not in left], since, wrong, strict), file=sys.stderr)
        return 1
    print(
        "\n".join(f"WARN {line}" for line in [*filter(None, [doubt]), *told(repo, change, moved, commits, found)])
        or f"{CHECK}: no file went back to an older version of main's last {WINDOW_DAYS} days"
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or CHECK).splitlines()[0])
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--base", required=True, help="the base ref of the pull request")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument(
        "--files", action="store_true", help="only list the files that undo whole commits, a NUL between them"
    )
    parser.add_argument(
        "--but",
        action="append",
        default=[],
        metavar="COMMIT",
        help="with --files: leave out the files of this undone commit",
    )
    args = parser.parse_args(argv)
    try:
        return judge(args.repo_root, args.base, args.head, args.but if args.files else None)
    except UnreadableError as exc:
        if args.files:
            print(f"{CHECK}: no file listed: {exc}", file=sys.stderr)
            return 2
        print(f"WARN NOT JUDGED {CHECK}, the push goes on without this check: {' '.join(str(exc).split())}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
