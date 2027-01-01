"""The ask-first rules that a pattern on the command cannot express (``ask_first.py``), one function per ``check`` name
of ``ask_first_rules.json``. Each returns what the call touches, for the question, or ``""``: this rule does not ask.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import ask_first_browser
import ask_first_production
import ask_first_refused
from agent_bash_guards_shell import resolve_dir
from ask_first_places import checkout_of, guard_file, guards_taken, inside, private_place, scratch_folders
from ask_first_production import SQL_CLIENT
from ask_first_shell import CONTAINER, HERE, REMOTE, Line, Run
from ask_first_table import Production


@dataclass(frozen=True)
class Call:
    """One tool call as the rules see it; ``line`` is None when it is no shell command."""

    tool: str
    data: dict[str, object]
    cwd: str
    home: str
    line: Line | None = None
    transcript: str = ""
    folders: tuple[str, ...] = field(default=())
    production: Production = Production()
    #: What a check could not read, for the question or the session to say.
    notes: list[str] = field(default_factory=list)
    #: The live guards the call touches, for the look after it (``ask_first_kept.py``).
    guards: list[str] = field(default_factory=list)


_LAST_IS_WRITTEN = frozenset({"cp", "install", "ln", "rsync", "scp"})
_ALL_ARE_WRITTEN = frozenset({"mv", "rm", "unlink", "tee", "chmod", "truncate", "touch", "chflags", "trash"})
_INTERPRETER = re.compile(r"(?:python[\d.]*|node|ruby|perl)")
_WRITES = re.compile(r"write_text|write_bytes|open\((?:[^\n]*?,\s*)?(?:mode=)?['\"][wax][bt+]*['\"]|json\.dump\(|"
                     r"os\.(?:replace|rename|remove|unlink)|\.unlink\(|shutil\.(?:copy|move)|writeFile|\.rename\(")
_DELETES = re.compile(r"rmtree\(|os\.(?:remove|unlink|removedirs)\(|\.unlink\(|\.rmdir\(|send2trash|rmSync|unlinkSync")
# The home folder in a program, each spelling read as the string '~', then the calls and signs that join a path. A comma
# joins only between the arguments of a join: in `open('x', 'w')` the second one is no part of the path.
_AS_WRITTEN = ((re.compile(r"os\.path\.expanduser\((['\"][^'\"()]*['\"])\)"), r"\1"),
               (re.compile(r"\.expanduser\(\)"), ""),
               (re.compile(r"(?:pathlib\.)?Path\.home\(\)|os\.environ\[['\"]HOME['\"]\]|"
                           r"os\.(?:getenv|environ\.get)\(['\"]HOME['\"]\)"), "'~'"),
               (re.compile(r"\{'~'\}"), "~"))
_JOIN_CALL = re.compile(r"\b(?:join|joinpath|Path)\([^()]*\)")
_COMMA_JOINS = re.compile(r"['\"]\s*,\s*['\"]")
_JOINS_IN_CODE = re.compile(r"['\"]\)?(?:\s*/\s*|\.joinpath\(\s*)['\"]")
# A file that is only read, and the file a copy is made from: naming a guard there changes nothing.
_ONLY_READ = re.compile(r"\bopen\(\s*['\"][^'\"]*['\"]\s*(?:,\s*(?:mode=)?['\"]r[bt]*['\"]\s*)?\)|"
                        r"['\"][^'\"]*['\"]\)\.read_(?:text|bytes)\(|\bshutil\.copy\w*\(\s*['\"][^'\"]*['\"]\s*,")
# A string that is a path and nothing else: a path named in a sentence is no file of the program.
_PATH_IN_CODE = re.compile(r"['\"(]((?:~|/)[^'\"\n()]*|[\w.@+-]*(?:/[\w.@+-]+)+)['\"]")
_DROP = re.compile(r"\bdrop\s+(database|schema|table)\s+(?!if\s+exists\s+(?:pg_temp|temp|tmp)_?)(?:if\s+exists\s+)?"
                   r"([\w.\"$-]+)", re.IGNORECASE)
_REMOTE_SCRATCH = ("/tmp", "/var/tmp", "/dev/shm", "/run")
# What a server keeps, by the place or the name of a folder. Any other folder there is mostly the output of a run: a
# rule on every remote delete asked about ten times a day, all of them clean-ups of the session's own runs.
_KEPT_ON_SERVER = re.compile(
    r"^/(?:etc|var/lib|var/backups|boot|usr|opt)(?:/|$)|^/(?:srv|home|root|data|mnt|var)/?\*?$|"
    r"(?:^|/)(?:data|database|db|pgdata|postgres(?:ql)?|volumes|backups?|dumps?|inputs?|uploads?|media|private|"
    r"secrets?|prod(?:uction)?)(?:/|$)", re.IGNORECASE)
_MESSAGE_APP = re.compile(r"\b(Mail|Messages|WhatsApp|Signal|Telegram)\b")
_SENDS_IN_SCRIPT = re.compile(r"\bsend\b(?!er)", re.IGNORECASE)


def _operands(words: tuple[str, ...]) -> list[str]:
    """What a command is given beside its options. An empty word names no file: joined to the folder the command runs in
    it would read as that folder, and ``sed -i ''`` is how a Mac edits a file in place."""
    after_marker = words.index("--") if "--" in words else len(words)
    return [word for at, word in enumerate(words)
            if at and word and word != "--" and (at > after_marker or word[:1] != "-")]


def _code(call: Call) -> Iterator[tuple[str, str]]:
    """``(folder, text)`` of each program text given to an interpreter in the call, inline or by heredoc."""
    if call.line is None:
        return
    for run in call.line.runs:
        if run.place == HERE and _INTERPRETER.fullmatch(run.words[0]):
            for flag, text in zip(run.words[1:], run.words[2:]):
                if flag in ("-c", "-e"):
                    yield run.cwd, text
    for head, body, folder in call.line.fed:
        if re.search(r"\b(?:python[\d.]*|node|ruby)\b", head) and not re.search(r"\bssh\b", head):
            yield folder, body


def _paths_in(text: str, folder: str, home: str) -> list[str]:
    """The paths a program text spells and does not only read, ``Path.home() / ".claude" / "x"`` joined first."""
    for spelling, plain in _AS_WRITTEN:
        text = spelling.sub(plain, text)
    text = _JOIN_CALL.sub(lambda call: _COMMA_JOINS.sub("/", call[0]), text)
    joined = _ONLY_READ.sub("", _JOINS_IN_CODE.sub("/", text))
    return [resolve_dir(found, folder, home) for found in dict.fromkeys(_PATH_IN_CODE.findall(joined))]


def guard_files(call: Call) -> str:
    """The first live guard the call writes, moves or deletes, or the folder that goes with the guards in it."""
    if call.line is None:
        path = call.data.get("file_path") or call.data.get("notebook_path")
        live = resolve_dir(path, call.cwd, call.home) if isinstance(path, str) else ""
        return guard_file(live, call.home, call.notes) if live else ""
    written = list(call.line.written)
    for run in call.line.runs:
        if run.place == HERE:
            written += [resolve_dir(name, run.cwd, call.home) for name in _written_by(run)]
    for folder, text in _code(call):
        if _WRITES.search(text):
            written += _paths_in(text, folder, call.home)
    call.guards.extend(filter(None, (guard_file(path, call.home, call.notes) for path in dict.fromkeys(written))))
    taken = {path: guards_taken(path, whole, call.home, call.notes) for path, whole in _taken_by(call)}
    first = next(iter(call.guards), "")
    call.guards.extend(guard for guards in taken.values() for guard in guards)
    return first or next((f"{path}, with {guards[0]}" if guards[0] != path else path
                          for path, guards in taken.items() if guards), "")


def _taken_by(call: Call) -> Iterator[tuple[str, bool]]:
    """``(path, whether a folder goes with all it holds)`` of each plain ``rm``, ``mv``, ``trash`` and ``rimraf``."""
    for run in call.line.runs if call.line else ():
        names = _operands(run.words)
        if run.place == HERE and run.words[0] in ("rm", "mv", "trash", "rimraf"):
            whole = run.words[0] != "rm" or any(re.match(r"-\w*[rR]|--recursive", word) for word in run.words[1:])
            for name in names[:-1] if run.words[0] == "mv" else names:
                yield resolve_dir(name, run.cwd, call.home), whole


def _written_by(run: Run) -> list[str]:
    program, names = run.words[0], _operands(run.words)
    if program in _LAST_IS_WRITTEN:
        target = names[-1:]
        return target + [os.path.join(folder, os.path.basename(name)) for folder in target for name in names[:-1]]
    if program in _ALL_ARE_WRITTEN:
        return names
    if program in ("sed", "perl", "gsed") and any(re.match(r"-\w*i|--in-place", word) for word in run.words[1:]):
        return names
    if program == "dd":
        return [word[3:] for word in run.words if word.startswith("of=")]
    if program == "git" and ("restore" in run.words or "checkout" in run.words and "--" in run.words):
        return names[1:]
    return []


def _deleted(run: Run, line: Line) -> list[str]:
    """What the command deletes: folders with all they hold, or everything a pattern matches."""
    names = _operands(run.words)
    if run.words[0] == "rm":
        recursive = any(re.match(r"-\w*[rR]|--recursive", word) for word in run.words[1:])
        if not names:  # fed by `find ... | xargs rm`
            return [root for other in line.runs if other.words[0] == "find" for root in _find_roots(other)]
        return [name for name in names if recursive or "*" in name]
    if run.words[0] == "find" and "-delete" in run.words:
        return _find_roots(run)
    return []


def _find_roots(run: Run) -> list[str]:
    roots = []
    for word in run.words[1:]:
        if word[:1] in "-(!":
            break
        roots.append(word)
    return [root if root[:1] in "/~$" else os.path.join(run.cwd, root) for root in roots or ["."]]


def _before_pattern(path: str) -> str:
    """The folder a pattern or an unknown variable is searched in: ``~/Documents/x/*.pdf`` reads ``~/Documents/x``."""
    parts = path.split("/")
    known = next((at for at, part in enumerate(parts) if re.search(r"[*?\[$`]", part)), len(parts))
    return "/".join(parts[:known]) or ("/" if path.startswith("/") else ".")


def private_files(call: Call) -> str:
    """The first folder of files that git does not hold and that the call deletes, on this computer."""
    if call.line is None:
        return ""
    declared = tuple(resolve_dir(folder, "/", call.home) for folder in call.folders)
    for run in call.line.runs:
        if run.place != HERE:
            continue
        if (cleaned := _git_clean(run, call)):
            return cleaned
        every = _operands(run.words) if run.words[0] in ("rm", "unlink", "trash") else []
        wide = _deleted(run, call.line)
        for name in dict.fromkeys([*wide, *every]):
            if name.startswith("$"):
                continue  # the place is only known when it runs
            path = resolve_dir(_before_pattern(name), run.cwd, call.home)
            if private_place(path, call.home, declared, call.notes) and (name in wide or inside(path, declared)):
                return path
    texts = [found for folder, text in _code(call) if _DELETES.search(text)
             for found in _paths_in(text, folder, call.home)]
    return next((path for path in texts if private_place(path, call.home, declared, call.notes)), "")


def _git_clean(run: Run, call: Call) -> str:
    """``git clean -x`` outside a linked worktree: it deletes every ignored file, the private ones included."""
    if run.words[0] != "git" or "clean" not in run.words:
        return ""
    at = run.words.index("clean")
    flags = "".join(word[1:] for word in run.words[at + 1:] if re.fullmatch(r"-[a-zA-Z]+", word))
    if not set("xX") & set(flags) or "n" in flags or "--dry-run" in run.words:
        return ""
    before = run.words[1:at]
    folder = before[before.index("-C") + 1] if "-C" in before[:-1] else "."
    path = resolve_dir(folder, run.cwd, call.home)
    root, linked = checkout_of(path)
    return "" if linked or not root or inside(os.path.realpath(root), scratch_folders()) else f"ignored files in {root}"


def server_files(call: Call) -> str:
    """What the call deletes on another computer that the computer keeps: by its place or its name
    (``_KEPT_ON_SERVER``), or in a folder the repository declares."""
    if call.line is None:
        return ""
    for run in call.line.runs:
        if run.place != REMOTE:
            continue
        paths = [name if name[:1] in "/~$" else os.path.join(run.cwd, name) for name in _deleted(run, call.line)]
        kept = [path for path in paths if not inside(path, _REMOTE_SCRATCH)
                and (_KEPT_ON_SERVER.search(path) or inside(path, call.folders))]
        if kept:
            return ", ".join(kept[:3])
    return ""


def database_drop(call: Call) -> str:
    """The database, schema or table that a database client is told to drop, inline, piped or by heredoc."""
    if call.line is None:
        return ""
    for run in call.line.runs:
        if run.words[0] == "dropdb" and "--help" not in run.words:
            return " ".join(_operands(run.words)[-1:]) or "a database"
    if not any(run.words[0] in SQL_CLIENT for run in call.line.runs):
        return ""
    said = ask_first_production.sql_said(call.line)
    found = next(filter(None, map(_DROP.search, said)), None)
    return f"{found[1].lower()} {found[2]}" if found else ""


def database_write(call: Call) -> str:
    return ask_first_production.rows_written(call.line, call.production, call.notes) if call.line else ""


def production_stop(call: Call) -> str:
    found = ask_first_production.stops(call.line, call.production) if call.line else []
    return "; ".join(f"{stop.program} on {stop.server}" for stop in found)


def python_kill(call: Call) -> str:
    return ask_first_refused.python_kill(call.line) if call.line else ""


def web_script(call: Call) -> str:
    return ask_first_refused.web_script(call.line) if call.line else ""


def message_script(call: Call) -> str:
    """The messaging program an AppleScript is told to send through."""
    if call.line is None or not any(run.words[0] == "osascript" and run.place != CONTAINER for run in call.line.runs):
        return ""
    texts = [run.text for run in call.line.runs if run.words[0] == "osascript"]
    texts += [body for head, body, _folder in call.line.fed if "osascript" in head]
    for text in texts:
        app = _MESSAGE_APP.search(text)
        if app and _SENDS_IN_SCRIPT.search(text):
            return app[1]
    return ""


def mail_recipients(call: Call) -> str:
    """Who a mail call writes to; a reply that names nobody answers its thread."""
    named = [call.data.get(key) for key in ("to", "cc", "bcc", "recipients")]
    flat = [str(one) for value in named if value for one in (value if isinstance(value, list) else [value])]
    return ", ".join(flat[:4]) + (f" and {len(flat) - 4} more" if len(flat) > 4 else "") or "the people of its thread"


def browser_commit(call: Call) -> str:
    return ask_first_browser.commits(call.tool, call.data, call.transcript, call.notes)


CHECKS: dict[str, Callable[[Call], str]] = {
    "guard_files": guard_files, "private_files": private_files, "server_files": server_files,
    "database_drop": database_drop, "message_script": message_script, "mail_recipients": mail_recipients,
    "browser_commit": browser_commit, "database_write": database_write, "production_stop": production_stop,
    "python_kill": python_kill, "web_script": web_script,
}
