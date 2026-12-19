"""Shell reading for the agent Bash guards (``agent_bash_guards.py``): segments, words, wrappers, heredocs.

This is a reader, not a shell. It splits a Bash tool command into simple commands at the unquoted control operators,
descends into ``bash -c`` / ``sh -c`` / ``zsh -c`` scripts, drops heredoc bodies (text, not commands), skips leading
``VAR=value`` assignments and a few transparent wrappers (``env``, ``command``, ``nohup``, ``time``, ``nice``,
``timeout``, ``exec``, ``sudo``), and follows ``cd`` so a later command knows its directory. What it cannot read
raises ``ShellReadError``; the guards then ALLOW the command, because they protect the host from slow or racy
commands and are not a security boundary.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass

# Control operators that end a simple command, longest first.
_OPERATORS = ("&&", "||", "$(", ";", "|", "&", "\n", "(", ")", "`")
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
# Reserved words that may precede a command in the same simple-command slot (`until ! pgrep ...; do ...`).
_KEYWORDS = frozenset({"if", "then", "elif", "else", "while", "until", "do", "!", "{", "}"})
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
_REDIRECT = re.compile(r"\d*(?:<>|<<?|>>?|&>>?|>&|<&)(.*)", re.DOTALL)
# A redirection glued to the word before it (``cat<.env``); a quoted ``<`` / ``>`` reads the same, which errs closed.
_GLUED = re.compile(r"(?<=[^\s\d<>&])(\d*(?:&>>?|<>|<<?|>>?|>&|<&))(.*)", re.DOTALL)
# Wrapper -> how many plain arguments it takes before the wrapped command.
_WRAPPERS = {"env": 0, "command": 0, "nohup": 0, "time": 0, "nice": 0, "exec": 0, "sudo": 0, "timeout": 1}


class ShellReadError(ValueError):
    """The command could not be read (unbalanced quotes, an unterminated heredoc)."""


@dataclass(frozen=True)
class Simple:
    """One simple command: its words (assignments and wrappers removed), where it runs, and what it reads."""

    words: tuple[str, ...]
    cwd: str
    piped: bool


def strip_heredocs(command: str) -> str:
    """``command`` without the body lines of each heredoc; the ``<<WORD`` line itself is kept."""
    out: list[str] = []
    ending: list[str] = []
    for line in command.split("\n"):
        if ending:
            if line.strip() == ending[0]:
                ending.pop(0)
            continue
        out.append(line)
        ending = [m.group(2) for m in _HEREDOC.finditer(line)]
    if ending:
        raise ShellReadError(f"heredoc {ending[0]!r} is not terminated")
    return "\n".join(out)


def _quote_step(ch: str, quote: str) -> str:
    """The quote state after ``ch``: '' outside quotes, otherwise the open quote character."""
    if quote:
        return "" if ch == quote else quote
    return ch if ch in "'\"" else ""


def _operator_at(command: str, i: int) -> str:
    """The control operator starting at ``i``, or ''; the ``&`` of ``2>&1``, ``&>`` and ``<&`` is a redirection."""
    op = next((o for o in _OPERATORS if command.startswith(o, i)), "")
    if op == "&" and ((i > 0 and command[i - 1] in "<>") or command.startswith(">", i + 1)):
        return ""
    return op


def split_pieces(command: str) -> list[tuple[str, str]]:
    """``(operator before it, piece)`` for each piece between unquoted control operators."""
    pieces: list[tuple[str, str]] = []
    before, start, quote, i = "", 0, "", 0
    while i < len(command):
        ch = command[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if not quote:
            op = _operator_at(command, i)
            if op:
                pieces.append((before, command[start:i]))
                before, i = op, i + len(op)
                start = i
                continue
        quote = _quote_step(ch, quote)
        i += 1
    if quote:
        raise ShellReadError(f"unbalanced {quote} quote")
    pieces.append((before, command[start:]))
    return pieces


def words_of(piece: str) -> tuple[list[str], bool]:
    """The shell words of one piece, redirections removed, and whether a ``<`` redirection feeds its stdin."""
    try:
        tokens = shlex.split(piece, comments=True)
    except ValueError as exc:
        raise ShellReadError(str(exc)) from exc
    words: list[str] = []
    skip, fed = False, False
    for token in tokens:
        if skip:
            skip = False
            continue
        redirect = _REDIRECT.fullmatch(token)
        if redirect:
            skip = redirect.group(1) == ""
            fed = fed or token.lstrip("0123456789").startswith("<")
            continue
        words.append(token)
    return words, fed


def _split_redirect(token: str) -> tuple[str, str] | None:
    """``(operator, target)`` of a token that is or holds a redirection (``2>&1``, ``cat<.env``), else None."""
    full = _REDIRECT.fullmatch(token)
    if full is not None:
        return token[:len(token) - len(full.group(1))], full.group(1)
    glued = _GLUED.search(token)
    return (glued.group(1), glued.group(2)) if glued is not None else None


def redirections(piece: str) -> list[tuple[str, str]]:
    """``(operator, target)`` per redirection of one piece, in order: ``('2>', '&1')``, ``('<', '.env')``, also one
    glued to a word (``cat<.env``)."""
    try:
        tokens = shlex.split(piece, comments=True)
    except ValueError as exc:
        raise ShellReadError(str(exc)) from exc
    found: list[tuple[str, str]] = []
    skip = False
    for i, token in enumerate(tokens):
        redirect = None if skip else _split_redirect(token)
        skip = False
        if redirect is None:
            continue
        operator, target = redirect
        if not target:
            target, skip = (tokens[i + 1] if i + 1 < len(tokens) else ""), True
        found.append((operator, target))
    return found


def _unwrap_once(words: list[str]) -> list[str] | None:
    """``words`` without one leading wrapper (and its options and arguments), or None if it starts with none."""
    name = os.path.basename(words[0])
    if name not in _WRAPPERS:
        return None
    rest = words[1:]
    while rest and (rest[0].startswith("-") or (name == "env" and _ASSIGNMENT.fullmatch(rest[0]))):
        rest = rest[1:]
    return rest[_WRAPPERS[name]:]


def command_words(words: list[str], keep: frozenset[str] = frozenset()) -> list[str]:
    """The words of the command that actually runs: leading assignments and transparent wrappers removed.

    A wrapper named in ``keep`` stays: the secret-output guard keeps ``env``, which prints the environment when it
    wraps nothing."""
    while words:
        if _ASSIGNMENT.fullmatch(words[0]) or words[0] in _KEYWORDS:
            words = words[1:]
            continue
        if os.path.basename(words[0]) in keep:
            return words
        unwrapped = _unwrap_once(words)
        if unwrapped is None:
            return words
        words = unwrapped
    return words


def inner_script(words: list[str]) -> str | None:
    """The script of ``bash -c <script>`` (any listed shell), else None."""
    if not words or os.path.basename(words[0]) not in _SHELLS:
        return None
    for i, word in enumerate(words[1:-1], start=1):
        if word.startswith("-") and not word.startswith("--") and "c" in word[1:]:
            return words[i + 1]
    return None


def resolve_dir(target: str, cwd: str, home: str) -> str:
    """``target`` as an absolute, normalised path: ``~``, ``$HOME`` and ``${HOME}`` expanded, relative to ``cwd``."""
    for spelling in ("${HOME}", "$HOME", "~"):
        if target == spelling or target.startswith(spelling + "/"):
            target = home + target[len(spelling):]
            break
    return os.path.normpath(os.path.join(cwd, target))


def _next_cwd(words: list[str], cwd: str, home: str) -> str:
    """The working directory after ``words`` ran: changed by ``cd`` / ``pushd``, else ``cwd``."""
    if not words or words[0] not in ("cd", "pushd"):
        return cwd
    args = [w for w in words[1:] if not w.startswith("-")]
    if not args:
        return home
    return resolve_dir(args[0], cwd, home)


def simple_commands(command: str, cwd: str, home: str, depth: int = 0) -> list[Simple]:
    """Every simple command of ``command``, in order, descending into shell ``-c`` scripts (four levels at most)."""
    found: list[Simple] = []
    for before, piece in split_pieces(strip_heredocs(command)):
        raw, fed = words_of(piece)
        words = command_words(raw)
        if not words:
            continue
        found.append(Simple(tuple(words), cwd, fed or before == "|"))
        script = inner_script(words)
        if script is not None and depth < 4:
            found.extend(simple_commands(script, cwd, home, depth + 1))
        cwd = _next_cwd(words, cwd, home)
    return found
