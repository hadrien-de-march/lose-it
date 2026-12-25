"""The two commands the ask-first hook refuses instead of asking about them (``ask_first_checks.py``; founders'
decision, 2026-12-23, hstack#7339): one that ends every Python program of a computer, and one that hands a script from
the web to a shell unread. Each has a safe spelling that does the same work, so nothing is lost by a refusal.
"""

from __future__ import annotations

import os
import re

from agent_bash_guards_shell import (
    ENTER,
    LEAVE,
    SUBSTITUTED_WORD,
    ShellReadError,
    command_words,
    inner_script,
    read_pieces,
    strip_heredocs,
    words_of,
)
from ask_first_shell import VALUE_READ_AS_COMMAND, Line, in_container, ssh_script

# The name of the interpreter alone, however a pattern spells it. A pattern that names a script goes on.
_EVERY_PYTHON = re.compile(r"(?:\^|\.\*|\S*/)?(?:\[[pP]{1,2}\]|[pP])ython[\d.]*(?:\.?\*|\$|\\b| )*")
# Nothing is ended, or only the children of one process.
_NO_KILL = frozenset({"-0", "-l", "-L", "-P", "--parent", "--list", "--signal=0", "--help", "-V", "--version"})
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_INTERPRETER = re.compile(r"python[\d.]*|node|ruby|perl")
_FETCH = frozenset({"curl", "wget"})
_THIS_COMPUTER = re.compile(r"(?:https?://)?(?:localhost|127\.0\.0\.1|\[::1\])(?:[:/]|$)")
_WEB_NAME = re.compile(r"[\w-]+(?:\.[\w-]+)+(?:/|$)")
_FETCH_IN_WORD = re.compile(r"(?:\$\(|`|<\()\s*(?:sudo\s+)?(?:curl|wget)\s([^)`]*)")
_PGREP_IN_WORD = re.compile(r"(?:\$\(|`)\s*(pgrep\s[^)`]*)")
_MAX_DEPTH = 4
Words = tuple[str, ...]


def _names_every_python(words: Words) -> bool:
    return any(_EVERY_PYTHON.fullmatch(word) for word in words[1:]) and not _NO_KILL & set(words)


def python_kill(line: Line) -> str:
    """The command that ends every Python program: by name, or through a list of all of them."""
    named = [run for run in line.runs if _names_every_python(run.words)]
    for run in line.runs:
        quoted = _PGREP_IN_WORD.search(run.text) if run.words[0] == "kill" else None
        if (run in named and run.words[0] in ("pkill", "killall")
                or quoted and _names_every_python(tuple(quoted[1].split()))):
            return run.text
    listed = [run for run in named if run.words[0] == "pgrep"]
    greps = [run for run in line.runs if run.words[0] == "grep"
             and not any(re.match(r"-\w*v", word) for word in run.words[1:])]
    if greps and all(run in named for run in greps) and any(run.words[0] == "ps" for run in line.runs):
        listed += greps  # one more filter, and the list holds the caller's own programs only
    if not listed:
        return ""
    by_input = any(run.words[0] == "xargs" and "kill" in run.words for run in line.runs)
    by_word = any(run.words[0] == "kill" and re.search(rf"\$|`|{SUBSTITUTED_WORD}", run.text) for run in line.runs)
    return f"{listed[0].text}, then kill" if by_input or by_word else ""


def web_script(line: Line) -> str:
    """The address whose content a shell or an interpreter runs unread."""
    texts = [(line.command, 0), *((text, 1) for text in line.scripts)]
    while texts:
        text, depth = texts.pop()
        for pipeline, fetched in _pipelines(text):
            if found := _fed_from_web(pipeline) or _handed_from_web(pipeline[-1], fetched):
                return found
            inner = inner_script(list(pipeline[-1])) or (ssh_script(pipeline[-1]) if pipeline[-1][0] == "ssh" else "")
            if inner and depth < _MAX_DEPTH:
                texts.append((inner, depth + 1))
    return ""


def _pipelines(text: str) -> list[tuple[list[Words], str]]:
    """Each command with the ones that feed it by pipes, last, and the web address a substitution in it reads."""
    try:
        pieces = read_pieces(strip_heredocs(text), scoped=True)
    except ShellReadError:  # an inner text that is no shell: the call itself was read before
        return []
    found: list[tuple[list[Words], str]] = []
    outer: list[list[Words]] = []
    current: list[Words] = []
    fetched = ""  # what the substitutions of the command being read fetch
    for before, piece, alternate in pieces:
        if before == ENTER:
            outer.append(current)
            current = []
        elif before == LEAVE:
            fetched = fetched or next(filter(None, map(_address, current)), "")
            current = outer.pop()
        elif not alternate:
            words = _words(piece)
            current = [*(current if before == "|" else []), *([words] if words else [])]
            if words:
                found.append((current, "" if outer else fetched))
            fetched = fetched if outer else ""
    return found


def _words(piece: str) -> Words:
    words = command_words(words_of(piece)[0])
    if len(words) > 1 and words[0] not in _SHELLS | _FETCH and VALUE_READ_AS_COMMAND.search(piece):
        words = words[1:]  # `sudo -u root bash` reads `root bash`
    return (os.path.basename(words[0]), *words[1:]) if words else ()


def _address(words: Words) -> str:
    """The web address a fetch reads; ``""`` when it is no fetch, or reads this computer."""
    if words[0] not in _FETCH:
        return ""
    named = [word for word in words[1:] if "://" in word or word[:1] == "$" or _THIS_COMPUTER.match(word)
             or _WEB_NAME.match(word)]
    if named and all(map(_THIS_COMPUTER.match, named)):
        return ""
    return named[0] if named else "a web address"


def _runs_its_input(words: Words) -> bool:
    """Whether the program runs, as code, what a pipe gives it."""
    if not words:
        return False
    program, rest = os.path.basename(words[0]), words[1:]
    if program == "ssh":
        return _runs_its_input(tuple(ssh_script(words).split()))
    if program in ("docker", "podman", "docker-compose", "kubectl") and "exec" in words:
        return _runs_its_input(in_container(words))
    if program == "sudo":
        return _runs_its_input(rest)
    if program in _SHELLS:
        if any(re.fullmatch(r"-\w*c", word) for word in rest):
            return False
        plain = [word for word in rest if word[:1] != "-"]
        return not plain or plain[0] == "/dev/stdin" or any(re.fullmatch(r"-\w*s", word) for word in rest)
    return _INTERPRETER.fullmatch(program) is not None and (not rest or rest[0] == "-")


def _fed_from_web(pipeline: list[Words]) -> str:
    """The address, when the last command runs what a fetch before it in the pipe printed."""
    return next(filter(None, map(_address, pipeline[:-1])), "") if _runs_its_input(pipeline[-1]) else ""


def _handed_from_web(words: Words, fetched: str) -> str:
    """The address, when the command runs a substitution of a fetch: ``bash <(...)``, ``bash -c "$(...)"``, ``eval``."""
    program, rest = words[0], words[1:]
    if program == "eval":
        code = list(rest)
    elif program in ("source", "."):
        code = list(rest[:1])
    elif program in _SHELLS:
        code = [inner_script(list(words)) or next((word for word in rest if word[:1] != "-"), "")]
    else:
        return ""
    if fetched and any(word.startswith(SUBSTITUTED_WORD) for word in code):
        return fetched
    # Between double quotes the reader leaves the substitution as text. In the middle of a script it is only data.
    for word in code:
        if (inner := _FETCH_IN_WORD.match(word.strip())) and (address := _address(("curl", *inner[1].split()))):
            return address
    return ""
