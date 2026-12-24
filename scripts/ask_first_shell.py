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
    ShellReadError,
    command_words,
    read_pieces,
    redirections,
    resolve_dir,
    simple_commands,
    strip_heredocs,
    words_of,
)

HERE, REMOTE, CONTAINER = "", "remote", "container"
_MAX_DEPTH = 4
_SHELLS = frozenset({"bash", "sh", "zsh"})
_SSH_WITH_VALUE = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
_CONTAINER_WITH_VALUE = frozenset({"-e", "--env", "-u", "--user", "-w", "--workdir", "--env-file", "--index"})
_XARGS_WITH_VALUE = frozenset({"-I", "-n", "-P", "-L", "-s", "-d", "-E", "-J", "-R"})
# The shared reader takes an option's value for the command (`sudo -u postgres dropdb x` reads `postgres dropdb x`).
_VALUE_READ_AS_COMMAND = re.compile(r"\b(?:sudo|env|nice|timeout)\s+(?:\S+\s+)?-")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_ASSIGNED = re.compile(r"(?:^|[\s;&(])([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"`]*\"|'[^']*'|[^\s;&|`\"'()]+)")
_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


@dataclass(frozen=True)
class Run:
    """One command: its words (the program by its bare name), the folder it runs in and where: here, on another
    computer or in a container."""

    words: tuple[str, ...]
    cwd: str
    place: str = HERE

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
    runs = _runs(command, cwd, home, HERE, 0)
    for head, body in fed:
        runs += _fed_runs(head, body, cwd, home)
    written, opened = _followed(command, cwd, home)
    # One folder per heredoc, in order; a count that differs leaves the folder the call starts in.
    folders = opened if len(opened) == len(fed) else [cwd] * len(fed)
    return Line(command, tuple(dict.fromkeys(runs)), tuple(written),
                tuple((head, body, folder) for (head, body), folder in zip(fed, folders)))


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


def _runs(command: str, cwd: str, home: str, place: str, depth: int) -> list[Run]:
    found: list[Run] = []
    shifted = _VALUE_READ_AS_COMMAND.search(command) is not None
    for simple in simple_commands(command, cwd, home):
        found += _handed_on(simple.words, simple.cwd, home, place, depth)
        if shifted and len(simple.words) > 1:
            found += _handed_on(simple.words[1:], simple.cwd, home, place, depth)
    return found


def _handed_on(words: tuple[str, ...], cwd: str, home: str, place: str, depth: int) -> list[Run]:
    """The command itself, then the ones it runs elsewhere or for each of its inputs."""
    words = (os.path.basename(words[0]), *words[1:])
    found = [Run(words, cwd, place)]
    if depth >= _MAX_DEPTH:
        return found
    program = words[0]
    if program == "ssh":
        script = _ssh_script(words)
        return found + (_runs(script, "/", home, REMOTE, depth + 1) if script else [])
    if program in ("docker", "podman", "docker-compose", "kubectl") and "exec" in words:
        inner = _in_container(words)
        return found + (_handed_on(inner, "/", home, CONTAINER, depth + 1) if inner else [])
    if program == "xargs":
        inner = _after_options(words[1:], _XARGS_WITH_VALUE)
        return found + (_handed_on(inner, cwd, home, place, depth + 1) if inner else [])
    if program == "find":
        for at, word in enumerate(words[:-1]):
            if word in ("-exec", "-execdir", "-ok"):
                found += _handed_on(words[at + 1:], cwd, home, place, depth + 1)
    return found


def _ssh_script(words: tuple[str, ...]) -> str:
    """What ``ssh`` runs on the other computer: the words after its options and the host, joined as ssh sends them."""
    i = 1
    while i < len(words) and words[i].startswith("-") and len(words[i]) > 1:
        i += 2 if len(words[i]) == 2 and words[i][1] in _SSH_WITH_VALUE else 1
    return " ".join(words[i + 1:])


def _after_options(words: tuple[str, ...], with_value: frozenset[str]) -> tuple[str, ...]:
    i = 0
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in with_value else 1
    return words[i:]


def _in_container(words: tuple[str, ...]) -> tuple[str, ...]:
    rest = _after_options(words[words.index("exec") + 1:], _CONTAINER_WITH_VALUE)[1:]
    return rest[1:] if rest[:1] == ("--",) else rest


def _fed_runs(head: str, body: str, cwd: str, home: str) -> list[Run]:
    """The commands of a heredoc that a shell runs, here, through ``ssh`` or in a container."""
    opener = head.split("<<")[0]
    try:
        runs = _runs(opener, cwd, home, HERE, 0)
    except ShellReadError:  # the heredoc of a substitution inside quotes, `-m "$(cat <<E`: text, not commands
        return []
    if not runs:
        return []
    last = runs[-1]
    if last.words[0] == "ssh" and not _ssh_script(last.words):
        return _runs(body, "/", home, REMOTE, 1)
    if last.words[0] not in _SHELLS or any(not word.startswith("-") for word in last.words[1:]):
        return []
    return _runs(body, last.cwd, home, last.place, 1)
