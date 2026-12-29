"""``host`` row ``host_first_gh_wrapper``: is the ``gh`` wrapper that answers this host's programs a released one?

Every repository's ``.safety-hooks/bin`` stands on the PATH of the host's sessions, and the first one that holds a
``gh`` answers for all of them, whatever repository they work in. Each board checks its own checkout, and hstack's board
reads the pin of a consumer's remote main, so one forgotten checkout can serve the whole host unseen: on 2026-12-25 it
was three releases old with three files copied in by hand, and the reads a later release sends as the host's App were
still spent on the user's allowance.

A scheduled board runs on the system's PATH, which says nothing about the one the sessions use. It asks a fresh shell of
the user for its PATH then: an interactive login shell, as a terminal starts one, because a zsh that is not interactive
skips ``~/.zshrc``, where ``hstack shell-install`` writes unless it is told another file.

* UNMEASURED when no wrapper answers first in either PATH, though this checkout has one: a session may still put it
  there by itself, so the row asks for a run from a session;
* NA when it is an hstack checkout that is not behind (it runs ahead of its releases), or when the trusted hstack
  source does not know its release yet;
* WARN when a helper file (``*.py``: the same bytes in every repository) differs from the release its ``.hstack.yaml``
  pins, is missing, or is not in that release;
* WARN when the release after its pin (an hstack checkout's: after its last tag) is more than ``GRACE_HOURS`` old: a
  release reaches every checkout within hours;
* WARN instead of PASS or NA when the hstack source was not fetched lately: it cannot know the newest release;
* UNKNOWN when the pin, the last tag or the releases cannot be read; PASS otherwise.
"""

from __future__ import annotations

import hashlib
import os
import pwd
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Final

from check_platform.consumer_census import Hstack, git_text, read_hstack, trusted_hstack
from check_platform.consumers import local_pin, staled
from check_platform.context import Context, guarded, run_command
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION: Final = "host"
PLACE: Final = 50
ROW: Final = "host_first_gh_wrapper"
HOOKS: Final = Path(".safety-hooks/bin")
GRACE_HOURS: Final = 12
SHOWN: Final = 4
SHELL_SECONDS: Final = 20.0
TARGET: Final = ("the gh wrapper that answers first on PATH holds the files of its release, and no newer release is "
                 f"more than {GRACE_HOURS} h old")


def first_checkout(path: str | None = None) -> Path | None:
    """The checkout whose wrapper is the first ``gh`` on ``path`` (default: PATH); ``None`` when that is no wrapper."""
    found = shutil.which("gh", path=path)
    folder = Path(found).parent if found else None
    return folder.parent.parent if folder is not None and folder.parts[-2:] == HOOKS.parts else None


def shell_path() -> str:
    """The PATH a terminal's shell of this user starts with; its start files may print, so only the last line counts."""
    argv = [pwd.getpwuid(os.getuid()).pw_shell, "-lic", 'printf "\\n%s" "$PATH"']
    done = run_command(argv, timeout=SHELL_SECONDS)
    if done.returncode != 0:
        raise MeasureError(" ".join(argv), f"exit {done.returncode}: {done.stderr.strip()[:200]}")
    return done.stdout.rpartition("\n")[2]


def _releases(ctx: Context) -> Hstack:
    """hstack's releases: its own checkout on hstack's board (the one that lists consumers), else the trusted source."""
    now, limit = ctx.now.timestamp(), ctx.board.trusted_source_max_age_hours
    return read_hstack(ctx.repo_root, now, limit) if ctx.board.consumers else trusted_hstack(ctx.home, now, limit)


def _blob(path: Path) -> str:
    """The name git gives these bytes; empty for a file that is not there."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _helpers(folder: Path) -> set[str]:
    """The helper files ``folder`` holds; one that cannot be listed is a failure: ``Path.glob`` reads it as empty."""
    try:
        return {path.name for path in folder.iterdir() if path.suffix == ".py"}
    except OSError as exc:
        raise MeasureError(f"ls {folder}", f"{type(exc).__name__}: {exc}") from exc


def released(source: Path, tag: str) -> dict[str, str]:
    """``{helper file: blob}`` of ``tag``'s wrapper folder."""
    entries = (line.partition("\t") for line in git_text(source, "ls-tree", tag, f"{HOOKS}/").splitlines())
    files = {Path(name).name: meta.split()[2] for meta, _, name in entries if name.endswith(".py")}
    if not files:
        raise MeasureError(f"git -C {source} ls-tree {tag} {HOOKS}/", "the release holds no wrapper helper file")
    return files


def _overdue(hstack: Hstack, pin: tuple[int, ...], now: float) -> str:
    """The release after ``pin`` and its age, once it is older than the grace; empty before that."""
    later = [version for version in hstack.versions if version > pin]
    if not later:
        return ""
    tag = "v" + ".".join(map(str, later[0]))
    made = git_text(hstack.source.root, "for-each-ref", "--format=%(creatordate:unix)", f"refs/tags/{tag}").strip()
    hours = (now - int(made)) / 3600
    return f"{len(later)} release(s) behind: {tag} is {hours:.0f} h old" if hours > GRACE_HOURS else ""


def _last_tag(root: Path) -> str:
    """The newest release an hstack checkout's commit contains; none is a failure that names the checkout."""
    try:
        return git_text(root, "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*.[0-9]*.[0-9]*", "HEAD").strip()
    except MeasureError as exc:
        raise MeasureError(exc.command, f"{root} has no readable release tag: {exc.detail}") from exc


def _own_checkout(root: Path, hstack: Hstack, now: float) -> Row:
    """An hstack checkout answers first: it has no pin and runs ahead of its releases, unless it was forgotten."""
    tag = _last_tag(root)
    try:
        held = tuple(int(part) for part in tag.removeprefix("v").split("."))
    except ValueError as exc:
        raise MeasureError(f"git -C {root} describe --tags", f"{tag} is no v<major>.<minor>.<patch> tag") from exc
    late = _overdue(hstack, held, now)
    value = f"gh answers from hstack's own checkout {root}, last release {tag}{late and '; ' + late}"
    if not late:
        return Row(ROW, SECTION, Status.NA, value[:VALUE_CHARS], TARGET, (str(root),))
    return Row(ROW, SECTION, Status.WARN, value[:VALUE_CHARS], TARGET, (str(root),),
               f"every program of this host runs this copy: bring {root} up to its main (`git pull --ff-only`), or "
               f"take {root / HOOKS} off the PATH")


def _pinned_checkout(root: Path, hstack: Hstack, now: float) -> Row:
    """A consumer's checkout answers first: its helper files and its pin against hstack's releases."""
    pin = local_pin(root)
    tag = "v" + ".".join(map(str, pin))
    if pin not in hstack.versions:
        return Row(ROW, SECTION, Status.NA, f"gh answers from {root}: {tag} is not among the releases "
                   f"{hstack.source.root} has fetched", TARGET, (str(root),))
    files = released(hstack.source.root, tag)
    names = files.keys() | _helpers(root / HOOKS)
    other = sorted(name for name in names if _blob(root / HOOKS / name) != files.get(name))
    more = f" (+{len(other) - SHOWN} more)" if len(other) > SHOWN else ""
    edited = f"{len(other)} of {len(names)} helper files are not that release's: {', '.join(other[:SHOWN])}{more}"
    faults = [text for text in (edited if other else "", _overdue(hstack, pin, now)) if text]
    value = f"gh answers from {root}, hstack {tag}: {'; '.join(faults) or f'its {len(files)} helper files as released'}"
    if not faults:
        return Row(ROW, SECTION, Status.PASS, value[:VALUE_CHARS], TARGET, (str(root),))
    return Row(ROW, SECTION, Status.WARN, value[:VALUE_CHARS], TARGET, (str(root),),
               f"every program of this host runs this copy: in {root}, read `git status --short -- .safety-hooks`, "
               "keep what is original there, then `git pull --ff-only`; run `hstack sync` when its main is behind too")


def row(ctx: Context) -> Row:
    root, seen = first_checkout(), ()
    if root is None and not (ctx.repo_root / HOOKS / "gh").is_file():
        return Row(ROW, SECTION, Status.NA, "no .safety-hooks wrapper: neither first on PATH nor in this checkout",
                   TARGET)
    if root is None:
        root, seen = first_checkout(shell_path()), ("read from the PATH of a fresh shell of this user",)
    if root is None:
        return Row(ROW, SECTION, Status.UNMEASURED, "the first gh is no .safety-hooks wrapper, neither on this board's "
                   "PATH nor on that of a fresh shell; the PATH of the sessions was not read", TARGET,
                   (str(ctx.repo_root / HOOKS),),
                   "run `scripts/check-platform --section host` from a session, whose PATH holds the wrappers")
    hstack = _releases(ctx)
    read = _own_checkout if (root / "templates/safety-hooks").is_dir() else _pinned_checkout
    graded = staled(read(root, hstack, ctx.now.timestamp()), hstack)
    graded = replace(graded, evidence=(*graded.evidence, *seen))
    ungraded = graded.status is Status.NA and hstack.stale_note is not None
    return replace(graded, status=Status.WARN) if ungraded else graded


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: row(ctx))
