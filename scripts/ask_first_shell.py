"""The commands a Bash call runs, as the ask-first rules read them (``ask_first.py``): the simple commands of
``agent_bash_guards_shell``, plus what a command hands to another one.

Followed: ``bash -c`` (by the shared reader), ``ssh <host> <script>``, ``docker exec`` and ``docker compose exec``,
``xargs``, ``find -exec``, a heredoc fed to a shell, to ``ssh`` or to a container. Not followed: a script file, a
substitution inside double quotes, a program name built from variables.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from agent_bash_guards_shell import (
    ENTER,
    LEAVE,
    ShellReadError,
    command_words,
    inner_script,
    read_pieces,
    redirections,
    resolve_dir,
    simple_commands,
    strip_heredocs,
    words_of,
)

HERE, REMOTE, CONTAINER = "", "remote", "container"
_MAX_DEPTH = 4
# The place, the computer as `ssh` names it, and the words of the `ssh` command of this computer that leads there.
Where = tuple[str, str, tuple[str, ...]]
_HERE: Where = (HERE, "", ())
_SHELLS = frozenset({"bash", "sh", "zsh"})
_SSH_WITH_VALUE = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
_CONTAINER_WITH_VALUE = frozenset({"-e", "--env", "-u", "--user", "-w", "--workdir", "--env-file", "--index"})
_XARGS_WITH_VALUE = frozenset({"-I", "-n", "-P", "-L", "-s", "-d", "-E", "-J", "-R"})
# The shared reader takes an option's value for the command (`sudo -u postgres dropdb x` reads `postgres dropdb x`).
VALUE_READ_AS_COMMAND = re.compile(r"\b(?:sudo|env|nice|timeout)\s+(?:\S+\s+)?-")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_ASSIGNED = re.compile(r"(?:^|[\s;&(])([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"`]*\"|'[^']*'|[^\s;&|`\"'()]+)")
_VARIABLE = re.compile(r"\$(?:\{=?([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


@dataclass(frozen=True)
class Run:
    """One command: its words (the program by its bare name), the folder it runs in and where: here, on another
    computer or in a container."""

    words: tuple[str, ...]
    cwd: str
    place: str = HERE
    #: The other computer as the command names it (`user@name`), also for a container on it.
    host: str = ""
    #: The words of the `ssh` command that leads there; none from another computer, whose names are its own.
    ssh: tuple[str, ...] = ()

    @property
    def where(self) -> Where:
        return self.place, self.host, self.ssh

    @property
    def text(self) -> str:
        return " ".join(" ".join(self.words).split())


@dataclass(frozen=True)
class Line:
    """A whole Bash call: its commands, the files its redirections write, and the text it feeds by heredoc."""

    command: str
    runs: tuple[Run, ...]
    written: tuple[str, ...]
    #: ``(line that opens it, body, folder it runs in)`` of each heredoc.
    fed: tuple[tuple[str, str, str], ...]
    #: The heredoc bodies that a shell runs, here or elsewhere.
    scripts: tuple[str, ...] = ()
    #: Where each of ``scripts`` runs.
    scripts_at: tuple[Where, ...] = ()


def with_values(command: str) -> str:
    """``command`` with each variable it sets itself to a plain value replaced by that value (``D=~/x; rm -r "$D"``)."""
    known: dict[str, str] = {}
    for name, value in _ASSIGNED.findall(command):
        plain = value.strip("\"'")
        known[name] = _VARIABLE.sub(lambda m: known.get(m[1] or m[2], m[0]), plain)
    return _VARIABLE.sub(lambda m: known.get(m[1] or m[2], m[0]), command) if known else command


def heredocs(command: str) -> tuple[tuple[str, str], ...]:
    """``(line that opens it, body)`` of each heredoc; one that is not closed runs to the end."""
    found: list[tuple[str, str]] = []
    lines, i = command.split("\n"), 0
    while i < len(lines):
        head, i = lines[i], i + 1
        for match in _HEREDOC.finditer(head):
            start = i
            while i < len(lines) and lines[i].strip() != match[2]:
                i += 1
            found.append((head, "\n".join(lines[start:i])))
            i += 1
    return tuple(found)


def read_line(command: str, cwd: str, home: str) -> Line:
    """The whole call; raises ``ShellReadError`` when the shell text cannot be read."""
    command = with_values(command)
    fed = heredocs(command)
    runs, scripts, places = _runs(command, cwd, home, _HERE, 0), [], []
    for head, body in fed:
        shell = _shell_fed(head, cwd, home)
        if shell and (ran := _runs(body, shell[0], home, shell[1], 1)):
            runs += ran
            scripts.append(body)
            places.append(shell[1])
    written, opened = _followed(command, cwd, home)
    # One folder per heredoc, in order; a count that differs leaves the folder the call starts in.
    folders = opened if len(opened) == len(fed) else [cwd] * len(fed)
    return Line(command, tuple(dict.fromkeys(runs)), tuple(written),
                tuple((head, body, folder) for (head, body), folder in zip(fed, folders)),
                tuple(scripts), tuple(places))


def _followed(command: str, cwd: str, home: str) -> tuple[list[str], list[str]]:
    """``(the files the redirections write, the folder each heredoc is opened in)``, each ``cd`` before it followed."""
    written, opened = [], []
    for _before, piece, alternate in read_pieces(strip_heredocs(command)):
        if alternate:
            continue
        for operator, target in redirections(piece):
            if operator.endswith("<<"):
                opened.append(cwd)
            elif ">" in operator and target and target[0] != "&":
                written.append(resolve_dir(target, cwd, home))
        words = command_words(words_of(piece)[0])
        if words[:1] in (["cd"], ["pushd"]):
            cwd = resolve_dir(words[1] if len(words) > 1 else home, cwd, home)
    return written, opened


def _runs(command: str, cwd: str, home: str, where: Where, depth: int) -> list[Run]:
    found: list[Run] = []
    shifted = VALUE_READ_AS_COMMAND.search(command) is not None
    for simple in simple_commands(command, cwd, home):
        found += _handed_on(simple.words, simple.cwd, home, where, depth)
        if shifted and len(simple.words) > 1:
            found += _handed_on(simple.words[1:], simple.cwd, home, where, depth)
    return found


def _handed_on(words: tuple[str, ...], cwd: str, home: str, where: Where, depth: int) -> list[Run]:
    """The command itself, then the ones it runs elsewhere or for each of its inputs."""
    words = (os.path.basename(words[0]), *words[1:])
    found = [Run(words, cwd, *where)]
    if depth >= _MAX_DEPTH:
        return found
    program = words[0]
    if program == "ssh":
        script = ssh_script(words)
        return found + (_runs(script, "/", home, _through(found[0]), depth + 1) if script else [])
    if program in ("docker", "podman", "docker-compose", "kubectl") and "exec" in words:
        inner = in_container(words)
        return found + (_handed_on(inner, "/", home, (CONTAINER, *where[1:]), depth + 1) if inner else [])
    if program == "xargs":
        inner = _after_options(words[1:], _XARGS_WITH_VALUE)
        return found + (_handed_on(inner, cwd, home, where, depth + 1) if inner else [])
    if program == "find":
        for at, word in enumerate(words[:-1]):
            if word in ("-exec", "-execdir", "-ok"):
                found += _handed_on(words[at + 1:], cwd, home, where, depth + 1)
    return found


def _through(run: Run) -> Where:
    """Where the script of an ``ssh`` command runs."""
    return REMOTE, ssh_host(run.words), run.words if run.place == HERE else ()


def ssh_options(words: tuple[str, ...]) -> tuple[list[tuple[str, str]], int]:
    """``([(letter, value)], where the computer stands)`` of an ``ssh`` command; one word may hold several (``-qp2223``)."""
    found, i = [], 1
    while i < len(words) and words[i].startswith("-") and len(words[i]) > 1:
        word, i = words[i], i + 1
        at = next((n for n, letter in enumerate(word) if n and letter in _SSH_WITH_VALUE), 0)
        if at and at + 1 < len(word):
            found.append((word[at], word[at + 1:]))
        elif at:
            found.append((word[at], "".join(words[i:i + 1])))
            i += 1
    return found, i


def ssh_host_at(words: tuple[str, ...]) -> int:
    """Where the computer stands in an ``ssh`` command: its first word after the options."""
    return ssh_options(words)[1]


def ssh_host(words: tuple[str, ...]) -> str:
    """The computer ``ssh`` goes to, as the command names it."""
    return "".join(words[ssh_host_at(words):][:1])


def ssh_script(words: tuple[str, ...]) -> str:
    """What ``ssh`` runs on the other computer: the words after its options and the host, joined as ssh sends them."""
    return " ".join(words[ssh_host_at(words) + 1:])


def _after_options(words: tuple[str, ...], with_value: frozenset[str]) -> tuple[str, ...]:
    i = 0
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in with_value else 1
    return words[i:]


def in_container(words: tuple[str, ...]) -> tuple[str, ...]:
    rest = _after_options(words[words.index("exec") + 1:], _CONTAINER_WITH_VALUE)[1:]
    return rest[1:] if rest[:1] == ("--",) else rest


def _shell_fed(head: str, cwd: str, home: str) -> tuple[str, Where] | None:
    """``(folder, place)`` of the shell that runs a heredoc: here, through ``ssh`` or in a container."""
    opener = head.split("<<")[0]
    try:
        runs = _runs(opener, cwd, home, _HERE, 0)
    except ShellReadError:  # why: the heredoc of a substitution inside quotes, `-m "$(cat <<E`: text, not commands
        return None
    if not runs:
        return None
    last = runs[-1]
    if last.words[0] == "ssh" and not ssh_script(last.words):
        return "/", _through(last)
    if last.words[0] not in _SHELLS or any(not word.startswith("-") for word in last.words[1:]):
        return None
    return last.cwd, last.where


def _which(text: str, where: Where, passed: list[tuple[str, Where]]) -> str:
    """How a note names one of the scripts ``passed`` as arguments: by its place in the call among those that run in the
    same ``where`` (equal ones count once), never by its text."""
    same = list(dict.fromkeys(script for script, at in passed if at == where))
    if len(same) < 2 or text not in same:
        return "a script"
    return f"script {same.index(text) + 1} of the {len(same)} given as arguments"


def inputs(line: Line, notes: list[str]) -> list[tuple[str, tuple[Run, ...]]]:
    """``(text, the commands that can read it)`` of each text printed into a pipe and of each heredoc: of the call, and
    of every script in it that ``ssh`` or a shell runs. A script that cannot be read is said in ``notes``, and the
    others are read all the same."""
    passed: list[tuple[str, Where]] = []
    for run in line.runs:
        if run.words[0] == "ssh":
            passed.append((ssh_script(run.words), _through(run)))
        elif script := inner_script(list(run.words)):
            passed.append((script, run.where))
    found: list[tuple[str, tuple[Run, ...]]] = []
    for text, where in [(line.command, _HERE), *zip(line.scripts, line.scripts_at), *passed]:
        try:
            found += _printed(text, where) + _fed_text(text, where)
        except ShellReadError as exc:  # why: a script in a container, which `read_line` does not open
            place = "in a container on" if where[0] == CONTAINER else "on"
            notes.append(f"Not checked: what {_which(text, where, passed)} {place} {where[1] or 'this computer'} gives "
                         f"to a database client, its text cannot be read ({exc}).")
    return found


def _pipelines(text: str) -> list[list[str]]:
    """The pieces of each pipeline of ``text``; a group in parentheses stays with the pipe after it."""
    found: list[list[str]] = []
    opened: list[list[str]] = [[]]
    for before, piece, alternate in read_pieces(text, scoped=True):
        if before == ENTER:
            opened.append([])
        elif before == LEAVE:
            found.append(opened.pop())
        elif not alternate:
            if before not in ("|", ")"):
                found.append(opened[-1])
                opened[-1] = []
            opened[-1].append(piece)
    return found + opened


def _printed(text: str, where: Where) -> list[tuple[str, tuple[Run, ...]]]:
    """What ``echo`` or ``printf`` prints, with the commands behind it in its own pipeline, and each here-string."""
    found = []
    for pipeline in _pipelines(strip_heredocs(text)):
        said: list[str] = []
        for piece in pipeline:
            given = [target[1:] for sign, target in redirections(piece) if sign == "<<" and target[:1] == "<"]
            if said or any(given):
                found.append((" ".join([*said, *given]), tuple(_runs(piece, "/", "/", where, 1))))
            words = command_words(words_of(piece)[0])
            if words[:1] in (["echo"], ["printf"]):
                said += words[1:]
    return found


def _fed_text(text: str, where: Where) -> list[tuple[str, tuple[Run, ...]]]:
    """Each heredoc body, with the commands of the pipeline that opens it."""
    found, fed = [], list(heredocs(text))
    while fed:
        head = fed[0][0]
        count = len(_HEREDOC.findall(head))
        bodies, fed = [body for _head, body in fed[:count]], fed[count:]
        try:
            pipelines = _pipelines(head)
        except ShellReadError:  # why: opened inside quotes: text, not a command's input
            continue
        readers = [tuple(run for piece in pipeline for run in _runs(_HEREDOC.sub("", piece), "/", "/", where, 1))
                   for pipeline in pipelines for _mark in _HEREDOC.findall("\n".join(pipeline))]
        found += list(zip(bodies, readers))
    return found
