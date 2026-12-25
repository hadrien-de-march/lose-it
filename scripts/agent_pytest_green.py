#!/usr/bin/env python3
"""The exact-commit route's record of its green runs, so a push never re-runs tests already green at its commit.

Ported from the reference consumer's ``pytest_offload_green.py`` (loseit-reference-2026-12/n8). ``settle`` writes one file
per run, only after ``agent_pytest_remote`` read the sealed artifact and proved that it names this commit, with pytest's
exit 0. ``reusable`` accepts a record for a selection only when ALL of this holds:

- the same repository and the same full commit SHA (the route tests a clean HEAD, so the SHA is the content);
- both runs name whole test files of that commit: a node id (``x.py::test_a``) or a directory never counts;
- the same options, those that only change how tests run or print (NEUTRAL_*) left out;
- every file asked for is in the green run. With an option left (``-m``, ``-k``, ``-o`` ...) the two file lists are
  equal: a filter that matched something in one file may match nothing in another, which alone exits 5, not 0;
- it was recorded at most ``agent_pytest.reuse_green_hours`` ago.

Anything else, an unreadable record included, is a miss: the tests run. A run that is not green drops this host's
records of its commit in its repository, so an older green never hides a newer red. When they cannot all be listed and
removed, a mark beside the records' folder says so, and no record written before the mark is reused.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_pytest_argv import VALUE_OPTIONS, option_name, positional_indexes  # noqa: E402
from agent_pytest_github import RemoteRefusal, Result, checked, push_lock_path, say  # noqa: E402
from agent_pytest_slots import CappedRunner, push_destination  # noqa: E402
from agent_pytest_url import scrubbed  # noqa: E402

#: The records' folder; ``off`` neither writes nor reuses any. Unset, it is beside the host's scratch-push lock.
GREEN_DIR_ENV = "HSTACK_AGENT_PYTEST_GREEN_DIR"
#: The ceiling of ``agent_pytest.reuse_green_hours`` (tests/test_agent_pytest_knobs.py): an older record is removed.
KEEP_HOURS = 24
#: Valued options that change how tests run or print, never which ones.
NEUTRAL_VALUED = frozenset({"-n", "--numprocesses", "--dist", "-r", "--tb", "--durations", "--color"})
#: Flags of the same kind: short ones made only of these letters (``-q``, ``-vv``, ``-xq``), and these long ones. A run
#: that stops at its first failure ran everything when it exits 0.
NEUTRAL_SHORT = re.compile(r"-[qvslx]+")
NEUTRAL_FLAGS = frozenset({"--quiet", "--verbose", "--showlocals", "--exitfirst", "--no-header", "--no-summary"})


@dataclass(frozen=True)
class Selection:
    """What an argv runs: the options that may choose or judge tests, in order, and its files, sorted."""

    options: tuple[str, ...]
    files: tuple[str, ...]

    def covers(self, asked: Selection) -> bool:
        """Whether a green run of this selection proves ``asked`` green at the same commit."""
        if self.options != asked.options:
            return False
        return self.files == asked.files if self.options else set(asked.files) <= set(self.files)


def selection(argv: list[str]) -> Selection | None:
    """``argv``'s selection; None when it names no path, a node id (part of a file) or the whole repository (``.``,
    which git does not know as a path of a commit)."""
    positionals = positional_indexes(argv)
    files = tuple(sorted({argv[index] for index in positionals}))
    if not files or any("::" in path or path == "." for path in files):
        return None
    options: list[str] = []
    index = 0
    while index < len(argv):
        arg, name = argv[index], option_name(argv[index])
        index += 1
        if index - 1 in positionals:
            continue
        if name not in VALUE_OPTIONS:
            if arg not in NEUTRAL_FLAGS and not NEUTRAL_SHORT.fullmatch(arg):
                options.append(arg)
            continue
        value = arg[len(name):].removeprefix("=")
        if arg == name:  # the value is the next argument
            value = "".join(argv[index:index + 1])
            index += 1
        if name not in NEUTRAL_VALUED:
            options.append(f"{name}={value}")
    return Selection(tuple(options), files)


def default_root() -> Path:
    """The records' folder when GREEN_DIR_ENV names none."""
    return push_lock_path().parent / "agent-pytest-green"


def records_root() -> Path | None:
    """The folder of every repository's records, None when GREEN_DIR_ENV is ``off``."""
    named = os.environ.get(GREEN_DIR_ENV, "").strip()
    if named == "off":
        return None
    return Path(named) if named else default_root()


def commit_records(base: Path, sha: str) -> tuple[list[Path], list[OSError]]:
    """Every repository's records of ``sha`` under ``base``, and each folder that could not be listed. Only an absent
    folder is empty: ``glob`` would read an unlistable one as empty too, and hide a record that stays."""
    found: list[Path] = []
    errors: list[OSError] = []
    try:
        # A hidden file is one a desktop left there, never a repository's digest.
        homes = [home for home in base.iterdir() if not home.name.startswith(".")]
    except FileNotFoundError:
        return found, errors
    except OSError as exc:
        return found, [exc]
    for home in homes:
        try:
            found += [path for path in home.iterdir() if path.match(f"{sha}-*.json")]
        except OSError as exc:
            errors.append(exc)
    return found, errors


def red_mark(base: Path, sha: str, home: str) -> Path:
    """The file whose time is that of the last red run of ``sha`` whose older greens may still be under ``base``.
    ``home`` is the repository's folder name there; empty, the mark counts for every repository."""
    return base.parent / f".{base.name}-{sha}{home and '-' + home}.red"


def mark_red(base: Path, sha: str, home: str) -> None:
    """Set the mark now, and remove the marks older than any record a push can reuse."""
    red_mark(base, sha, home).touch()
    drop_expired(path for path in base.parent.iterdir()
                 if path.name.startswith(f".{base.name}-") and path.suffix == ".red")


def last_red(base: Path, sha: str, home: str) -> int:
    """The time (ns) of the newest mark that counts for this repository, -1 without one. A mark that cannot be read
    raises OSError: no record is then known to be newer."""
    times = [-1]
    for mark in (red_mark(base, sha, home), red_mark(base, sha, "")):
        try:
            times.append(mark.stat().st_mtime_ns)
        except FileNotFoundError:
            continue
    return max(times)


def drop_commit(run: CappedRunner, root: Path, base: Path, result: Result) -> None:
    """Remove this repository's records of ``result.sha`` from ``base`` and from the default folder, which the next push
    reads once GREEN_DIR_ENV is unset. What cannot be listed or removed is said, marked (:func:`mark_red`) and stops
    nothing else. When origin does not name the repository, every repository's records of the commit go."""
    for known in dict.fromkeys((base, default_root())):
        found, errors = commit_records(known, result.sha)
        if not found and not errors:
            continue
        home = ""
        try:
            home = folder(run, root, known).name
        except (RemoteRefusal, OSError) as exc:
            say(f"ERROR: run {result.run_id} drops every repository's green records of {result.sha}: {exc}")
        for older in found:
            try:
                if home in ("", older.parent.name):
                    older.unlink(missing_ok=True)
            except OSError as exc:
                errors.append(exc)
        try:
            if errors:
                mark_red(known, result.sha, home)
        except OSError as exc:
            errors.append(exc)
        for error in errors:
            say(f"ERROR: the records of green runs in {known} could not be updated after run {result.run_id} at "
                f"{result.sha}: {error}")


def folder(run: CappedRunner, root: Path, base: Path) -> Path:
    """This repository's records under ``base``, named by a digest of origin's push URL without its credential."""
    url = scrubbed(push_destination(run, root, "the records of green runs"))
    return base / hashlib.sha256(url.encode()).hexdigest()[:16]


def committed_files(run: CappedRunner, root: Path, sha: str, paths: tuple[str, ...]) -> bool:
    """Whether each of ``paths`` is a file, not a directory, in commit ``sha``."""
    return all(checked(run, ["git", "cat-file", "-t", f"{sha}:{path}"], root, f"reading {path} at {sha}").strip()
               == "blob" for path in paths)


def settle(run: CappedRunner, root: Path, repo: str, argv: list[str], result: Result, now: float) -> None:
    """Record a green ``result`` of ``argv``, or drop its repository's records of its commit when it is not green. The
    caller has proven ``result.sha``. A record that cannot be written or removed is said and changes no result."""
    base = records_root()
    if result.rc != 0:
        drop_commit(run, root, base or default_root(), result)
        return
    if base is None:
        return
    try:
        ran = selection(argv)
        if ran is None or not committed_files(run, root, result.sha, ran.files):
            return
        record = {"sha": result.sha, "rc": result.rc, "options": ran.options, "files": ran.files, "recorded": now,
                  "url": f"https://github.com/{repo}/actions/runs/{result.run_id}"}
        home = folder(run, root, base)
        home.mkdir(parents=True, exist_ok=True)
        write_whole(home / f"{result.sha}-{result.run_id}.json", json.dumps(record))
        drop_expired(home.iterdir())
    except (RemoteRefusal, OSError) as exc:
        say(f"ERROR: the records of green runs in {base} could not be updated after run {result.run_id} at "
            f"{result.sha}: {exc}")


def write_whole(path: Path, text: str) -> None:
    """``text`` at ``path`` by rename, so a reader never sees half a record."""
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def drop_expired(paths: Iterable[Path]) -> None:
    """Remove those of ``paths`` that are too old to matter to any push."""
    for path in paths:
        try:
            expired = time.time() - path.stat().st_mtime > KEEP_HOURS * 3600
        except FileNotFoundError:  # another run removed the same expired file first, which is what this wants
            continue
        if expired:
            path.unlink(missing_ok=True)


def _strings(record: dict[str, object], key: str) -> tuple[str, ...]:
    value = record.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"its {key} {value!r} are not a list of strings")
    return tuple(value)


def read_record(path: Path, sha: str, since: float, now: float) -> tuple[Selection, str]:
    """A record's selection and run URL; raises ValueError naming what makes it no proof for ``sha`` at ``now``."""
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("it is not a JSON object")
    rc, url, recorded = record.get("rc"), record.get("url"), record.get("recorded")
    if record.get("sha") != sha or type(rc) is not int or rc != 0:
        raise ValueError(f"it names commit {record.get('sha')!r} with pytest exit {rc!r}")
    if not isinstance(url, str) or not url or isinstance(recorded, bool) or not isinstance(recorded, int | float):
        raise ValueError(f"its url {url!r} or its time {recorded!r} is not readable")
    if not since <= recorded <= now:
        raise ValueError(f"it was recorded at {recorded}, outside {since:.0f} to {now:.0f}")
    return Selection(_strings(record, "options"), _strings(record, "files")), url


def reusable(run: CappedRunner, root: Path, sha: str, argv: list[str], max_age_hours: int, now: float) -> str:
    """The URL of a recorded run that proves ``argv`` green at ``sha``, or an empty string. A record that proves nothing
    is said and skipped. Raises RemoteRefusal or OSError when git or the folder cannot be read."""
    base, asked = records_root(), selection(argv)
    if base is None or asked is None or max_age_hours <= 0:
        return ""
    records, errors = commit_records(base, sha)
    if errors:
        raise errors[0]
    if not records:
        return ""  # the usual case, answered without a git command
    home = folder(run, root, base)
    red = last_red(base, sha, home.name)
    for path in sorted(path for path in records if path.parent == home):
        try:
            if path.stat().st_mtime_ns <= red:
                raise ValueError("a later run of its commit was not green")
            ran, url = read_record(path, sha, now - max_age_hours * 3600, now)
        except (OSError, ValueError) as exc:
            say(f"green record {path} is not used: {exc}")
            continue
        if ran.covers(asked):
            return url
    return ""
