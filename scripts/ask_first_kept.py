#!/usr/bin/env python3
"""A live guard that is gone after a command comes back, and the user is told (founders' decision, 2027-01-01,
hstack#9127).

Before each Bash call, in the process of the guards, ``keep`` holds a copy of every live guard of the home folder and of
the repository's main checkout in ``~/.hstack/guards-kept``. After the call, a few shell words in
``.claude/settings.json`` look whether each file of the list is still there, and start this program only if one is not;
from the copies, where no module it needs can be missing.
Nothing of a command's text is read for that, so it does not matter how the file went: by ``find -exec``, by a script,
or by a call of another session.

A file stays gone when the user was asked about it before this very call and let it run, when git took it away (a pull,
a checkout), and when its whole checkout is gone.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

FOLDER = Path(__file__).resolve().parent
sys.path.append(str(FOLDER))

from ask_first_places import checkout_of, live_guards, main_checkout  # noqa: E402 -- the sibling folder is added above

PREFIX = "hstack/ask-first"
KEPT = ".hstack/guards-kept"
LOCK_S = 5.0  # how long a call waits for another session that changes the list
_QUESTION_S = 600  # how long another session's question about a guard is waited for
_GIT_LOCK_S = 600  # a git that holds its lock for longer has died
_GIT_TIMEOUT_S = 5
_AGAIN_S = 0.5  # a program that replaces a file may delete it first
# The wait for the list, the look and the post (60 s): under the 180 s that `.claude/settings.json` gives this hook.
_LOOK_S = 30.0
_MOST_SHOWN, _WHY = 5, 200
STAYS, WAITS, BACK = "stays gone", "waits", "back"
_NOT_BACK = "NOT put back"
Json = dict[str, object]


class Store:
    """The copies, the list the shell reads (a guard, a tab, the checkout it lies in), and the questions asked."""

    def __init__(self, home: str) -> None:
        self.top = Path(home) / KEPT
        self.list, self.questions = self.top / "list", self.top / "asked.json"

    def copy_of(self, path: str) -> Path:
        return self.top / "files" / path.lstrip("/")

    def guards(self) -> dict[str, str]:
        text = self.list.read_text(encoding="utf-8") if self.list.exists() else ""
        rows = (line.partition("\t") for line in text.splitlines())
        return {path: root for path, _, root in rows}

    def asked(self) -> dict[str, list[str]]:
        """``{guard: [session, call, when]}`` of the last question about each."""
        known = json.loads(self.questions.read_text(encoding="utf-8")) if self.questions.exists() else {}
        return {str(path): [str(part) for part in row] for path, row in known.items()}

    def write(self, guards: dict[str, str], asked: dict[str, list[str]] | None = None) -> None:
        _write(self.list, "".join(f"{path}\t{root}\n" for path, root in sorted(guards.items())))
        if asked is not None:
            _write(self.questions, json.dumps(asked))

    @contextmanager
    def alone(self, wait_s: float) -> Iterator[None]:
        """Only one session at a time changes the list. Raises ``TimeoutError`` when another one holds it too long."""
        self.top.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.top / "lock").open("w") as handle:
            end = time.monotonic() + wait_s
            while not _locked(handle):
                if time.monotonic() > end:
                    raise TimeoutError(f"another session has held {self.top / 'lock'} for {wait_s:.0f} s")
                time.sleep(0.05)
            yield


def _locked(handle: TextIO) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _write(path: Path, text: str) -> None:
    beside = path.with_name(f"{path.name}.{os.getpid()}")
    beside.write_text(text, encoding="utf-8")
    beside.replace(path)


def _copy(source: Path, target: Path) -> None:
    """A whole file or none: it is moved into its place when it is complete. Its time and its rights go with it."""
    target.parent.mkdir(parents=True, exist_ok=True)
    beside = target.with_name(f".{target.name}.{os.getpid()}")
    shutil.copy2(source, beside)
    beside.replace(target)


def _same(path: str, copy: Path) -> bool:
    if not copy.exists():
        return False
    live, kept = os.stat(path), copy.stat()
    return (live.st_mtime_ns, live.st_size) == (kept.st_mtime_ns, kept.st_size)


def _there(path: str) -> bool:
    return os.path.isfile(path) and os.path.getsize(path) > 0


def keep(cwd: str, home: str) -> str:
    """Hold a copy of each live guard there is; what is said when some could not be found or copied."""
    notes: list[str] = []
    store = Store(home)
    bases = dict.fromkeys(("", main_checkout(cwd), main_checkout(str(FOLDER))))
    guards = [path for base in bases for path in live_guards(base, home, notes)]
    store.top.mkdir(parents=True, exist_ok=True, mode=0o700)
    for path in guards:
        try:
            if not _same(path, store.copy_of(path)):
                _copy(Path(path), store.copy_of(path))
        except OSError as exc:
            notes.append(f"No copy of the live guard {path} was made ({type(exc).__name__}: {exc}).")
    known = store.guards()
    if any(path not in known for path in guards):
        with store.alone(LOCK_S):
            store.write({**store.guards(), **{path: checkout_of(os.path.dirname(path))[0] for path in guards}})
    return " ".join(dict.fromkeys(notes))


def note_question(guards: list[str], payload: Json, home: str) -> None:
    """The user is asked about these guards: gone after this very call, they stay gone."""
    store = Store(home)
    with store.alone(LOCK_S):
        row = [str(payload.get("session_id")), str(payload.get("tool_use_id") or ""), str(time.time())]
        store.write(store.guards(), {**store.asked(), **{guard: row for guard in guards}})


def look(payload: Json, home: str) -> dict[str, str]:
    """``{guard: what became of it}`` of each that is gone; any other text than the three says what went wrong.

    One that is still gone leaves the list, unless it waits: it is told once. A later ``keep`` that finds it there
    takes it up again."""
    store = Store(home)
    with store.alone(_LOOK_S):
        guards, asked = store.guards(), store.asked()
        if all(map(_there, guards)):
            return {}
        time.sleep(_AGAIN_S)
        end = time.monotonic() + _LOOK_S
        fates = {path: _fate(path, guards[path], asked.get(path), payload, store) if time.monotonic() < end else WAITS
                 for path in guards if not _there(path)}
        # One without a fate was there when it was looked at: gone since, it is for the next look.
        left = {path: root for path, root in guards.items() if fates.get(path, WAITS) == WAITS or _there(path)}
        if len(left) < len(guards):
            store.write(left, {path: row for path, row in asked.items() if path in left})
    return fates


def _fate(path: str, root: str, question: list[str] | None, payload: Json, store: Store) -> str:
    if question and question[1] and question[1] == payload.get("tool_use_id"):
        return STAYS
    if question and question[0] != payload.get("session_id") and time.time() - float(question[2]) < _QUESTION_S:
        return WAITS  # the session that asked looks after its own call
    copy, silent = store.copy_of(path), ""
    try:
        if root and (fate := _by_git(path, root, copy)):
            return fate
    except (OSError, subprocess.SubprocessError) as exc:
        silent = f"Put back from the copy, because git gave no answer: {_reason(exc)}"
    try:
        _copy(copy, Path(path))
    except OSError as exc:
        return f"{_NOT_BACK}: {_reason(exc)}"
    return silent or BACK


def _reason(exc: OSError | subprocess.SubprocessError) -> str:
    """The fault and what the system or git says about it, without the path: the files of one folder share it."""
    said = exc.strerror if isinstance(exc, OSError) else getattr(exc, "stderr", None)
    return f"{type(exc).__name__}: {' '.join(str(said or exc).split())[-_WHY:]}"


def _by_git(path: str, root: str, copy: Path) -> str:
    """What git decides about a guard of a checkout, or ``""``: the copy goes back, for its text is not in git or the
    file is still wanted. Raises when git gives no answer.

    Git took the file away when it knows the text of the copy, and has the file neither staged, nor in the commit, nor
    on its list of ignored files."""
    if not os.path.exists(os.path.join(root, ".git")):
        return STAYS
    if _git_is_at_work(root):
        return WAITS
    inner = os.path.relpath(path, root)
    text = _git(root, "hash-object", "--no-filters", str(copy)) if copy.exists() else ""
    if text and not _says_yes(root, "cat-file", "-e", text):
        return ""
    if _says_yes(root, "ls-files", "--error-unmatch", "--", inner):
        _git(root, "checkout-index", "-f", "--", inner)
        return BACK if _there(path) else STAYS  # git's own version is an empty file
    if _git(root, "ls-tree", "--name-only", "HEAD", "--", inner) or _says_yes(root, "check-ignore", "-q", inner):
        return ""
    return STAYS if text else ""


def _run_git(root: str, *command: str) -> subprocess.CompletedProcess[str]:
    """Git itself: the wrapper of a checkout is a guard too, and may be what is gone."""
    folders = os.environ.get("PATH", os.defpath).split(os.pathsep)
    path = os.pathsep.join(folder for folder in folders if "/.safety-hooks" not in folder)
    return subprocess.run(["git", "-C", root, *command], capture_output=True, text=True, check=False,
                          timeout=_GIT_TIMEOUT_S, env={**os.environ, "PATH": path})


def _git(root: str, *command: str) -> str:
    done = _run_git(root, *command)
    done.check_returncode()
    return done.stdout.strip()


def _says_yes(root: str, *command: str) -> bool:
    """The answer of a command that ends with 0 for yes and 1 for no; any other end is no answer."""
    done = _run_git(root, *command)
    if done.returncode != 1:
        done.check_returncode()
    return done.returncode == 0


def _git_is_at_work(root: str) -> bool:
    """Whether a git command is changing the files right now: between its steps a file can be gone for a moment."""
    lock = Path(root, _git(root, "rev-parse", "--git-path", "index.lock"))
    return lock.is_file() and time.time() - lock.stat().st_mtime < _GIT_LOCK_S


def message(fates: dict[str, str], why: str, now: str) -> str:
    """A headline, then one short paragraph for each folder. What went wrong comes first, with every name."""
    groups: dict[tuple[str, str], list[str]] = {}
    for path, fate in fates.items():
        groups.setdefault((os.path.dirname(path), fate), []).append(os.path.basename(path))
    wrong = [f"{'🔴' if fate.startswith(_NOT_BACK) else '🟠'} {folder}\n{', '.join(names)}\n{fate}"
             for (folder, fate), names in groups.items() if fate != BACK]
    back = [f"✅ {folder}\nPut back: {', '.join(names[:_MOST_SHOWN])}"
            + (f" and {len(names) - _MOST_SHOWN} more" if names[_MOST_SHOWN:] else "")
            for (folder, fate), names in groups.items() if fate == BACK]
    more = [f"And {len(back) - _MOST_SHOWN} more folders, all put back."] if back[_MOST_SHOWN:] else []
    said = "Some are NOT back" if any(fate.startswith(_NOT_BACK) for fate in fates.values()) else "They are back"
    return "\n\n".join([f"🔴 Safety guards were deleted. {said} · {now}", *wrong, *back[:_MOST_SHOWN], *more,
                        f"Noticed after: {why}\nAnother session may have deleted them at the same moment.",
                        "Deleted on purpose? Tell a session to remove it: it asks you first, then it stays gone."])


def report(payload: Json) -> Json | None:
    """Look, put back, tell the user; the hook's output for the session, ``None`` when every missing file is meant."""
    home = os.path.normpath(os.environ.get("HOME") or str(Path.home()))
    fates = {path: fate for path, fate in look(payload, home).items() if fate not in (STAYS, WAITS)}
    if not fates:
        return None
    from ask_first_report import TIMEZONE, send  # after the look: they may have been among the missing
    from ask_first_secrets import hidden_text

    data = payload.get("tool_input")
    described = str(data.get("description") or "") if isinstance(data, dict) else ""
    why = " ".join(hidden_text(described or "a command without a description").split())[:_WHY]
    now = f"{datetime.now(ZoneInfo(TIMEZONE)).strftime('%H:%M')} {TIMEZONE.rpartition('/')[2]}"
    text = message({path: hidden_text(fate) for path, fate in fates.items()}, why, now).replace(home + "/", "~/")
    sent = send(text, str(payload.get("cwd") or os.getcwd()), Path(home), "this")
    told = (f"{PREFIX}: {text}\n\nEvery session runs these files. To remove one for good, name it in a plain `rm`, "
            f"which asks the user first. Other files of the same folder are NOT put back: look with `git status`. "
            f"{sent[:1].upper()}{sent[1:]}")
    return {"systemMessage": told, "hookSpecificOutput": {
        "hookEventName": str(payload.get("hook_event_name") or "PostToolUse"), "additionalContext": told}}


def main() -> int:
    """Read one hook input; a fault is said to the session: the command has run already."""
    try:
        payload = json.loads(sys.stdin.read())
        output = report(payload if isinstance(payload, dict) else {})
    except Exception as exc:
        output = {"systemMessage": f"{PREFIX}: live guards are gone and could not be put back ({type(exc).__name__}: "
                                   f"{exc}). Their copies are in ~/{KEPT}/files."}
    if output:
        print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
