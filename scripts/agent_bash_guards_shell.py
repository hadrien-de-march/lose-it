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
_OPERATORS = ("&&", "||", ";", "|", "&", "\n", "(", ")")
# The operators as read before hstack#6755, a substitution's edges included: the floor pass of ``reading_passes``.
_FLOOR_OPERATORS = ("&&", "||", "$(", ";", "|", "&", "\n", "(", ")", "`")
# Unquoted openers of a substitution, whose inner text is its own command list (hstack#6755).
_SUBSTITUTIONS = ("$(", "<(", ">(", "`")
# The one word a substitution leaves in the command around it: the path bash gives a process substitution.
SUBSTITUTED_WORD = "/dev/fd/63"
# Openers whose output is unknown text, which may be nothing: an empty unquoted expansion leaves no word at all.
_COMMAND_SUBSTITUTIONS = ("$(", "`")
# Marker pieces around a substitution's own pieces (``scoped=True``): its ``cd`` stays inside its subshell.
ENTER, LEAVE = "<substitution>", "</substitution>"
# Readings of one piece past which it is not read: each command substitution in it multiplies them by up to three.
_MAX_READINGS = 128
# Nesting depth past which a command is not read (a guard against runaway recursion, never a real script).
_MAX_NESTING = 16
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
# Reserved words that may precede a command in the same simple-command slot (`until ! pgrep ...; do ...`).
_KEYWORDS = frozenset({"if", "then", "elif", "else", "while", "until", "do", "!", "{", "}"})
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
_REDIRECT = re.compile(r"\d*(?:<>|<<?|>>?|&>>?|>&|<&)(.*)", re.DOTALL)
_RAW_REDIRECT = re.compile(r"\d*(?:<>|<<?|>>?|&>>?|>&|<&)")  # the same operator in the RAW text (``_scan``)
# A redirection glued to the word before it (``cat<.env``); a quoted ``<`` / ``>`` reads the same, which errs closed.
_GLUED = re.compile(r"(?<=[^\s\d<>&])(\d*(?:&>>?|<>|<<?|>>?|>&|<&))(.*)", re.DOTALL)
# Wrapper -> how many plain arguments it takes before the wrapped command.
_WRAPPERS = {"env": 0, "command": 0, "nohup": 0, "time": 0, "nice": 0, "exec": 0, "sudo": 0, "timeout": 1}


# One piece: the operator before it and its readings, the first with every substitution as ``SUBSTITUTED_WORD``.
_Piece = tuple[str, list[str]]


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


def _operator_at(command: str, i: int, operators: tuple[str, ...] = _OPERATORS) -> str:
    """The control operator starting at ``i``, or ''; the ``&`` of ``2>&1``, ``&>`` and ``<&`` is a redirection."""
    op = next((o for o in operators if command.startswith(o, i)), "")
    if op == "&" and ((i > 0 and command[i - 1] in "<>") or command.startswith(">", i + 1)):
        return ""
    return op


def _substitution_close(command: str, i: int, opener: str) -> int:
    """Index of the character that closes the substitution whose inner text starts at ``i``: the next unescaped
    backtick for a backtick, else the ``)`` that balances it, quotes, escapes and nested parentheses respected."""
    depth, quote = 1, ""
    while i < len(command):
        ch = command[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if opener == "`" and ch == "`":
            return i
        if opener != "`" and not quote and ch in "()":
            depth += 1 if ch == "(" else -1
            if depth == 0:
                return i
        quote = "" if opener == "`" else _quote_step(ch, quote)
        i += 1
    raise ShellReadError(f"the {opener!r} substitution is not closed")


def _substitution(command: str, i: int, opener: str, depth: int, scoped: bool) -> tuple[list[_Piece], int]:
    """The pieces of the substitution opening at ``i`` (its own first command tagged with ``opener``, between ENTER
    and LEAVE markers when scoped) and the index just past its closing character."""
    if depth >= _MAX_NESTING:
        raise ShellReadError(f"substitutions nested over {_MAX_NESTING} deep")
    start = i + len(opener)
    close = _substitution_close(command, start, opener)
    inner = _split(command[start:close], depth + 1, opener, scoped)
    return ([(ENTER, [""]), *inner, (LEAVE, [""])] if scoped else inner), close + 1


def _extend(readings: list[str], opener: str) -> list[str]:
    """``readings`` after a substitution: each with ``SUBSTITUTED_WORD``, then, for a command substitution, each with
    nothing (an empty unquoted expansion leaves no word) and each with a space (an expansion that is or ends a word
    break: ``command$(printf ' ')cat .env`` runs ``command cat .env``; only after a word, where it differs from
    nothing); duplicates dropped, at most ``_MAX_READINGS``."""
    grown = [text + SUBSTITUTED_WORD for text in readings]
    if opener in _COMMAND_SUBSTITUTIONS:
        grown += readings + [text + " " for text in readings if text and not text[-1].isspace()]
    grown = list(dict.fromkeys(grown))
    if len(grown) > _MAX_READINGS:
        raise ShellReadError(f"one command holds more substitutions than its {_MAX_READINGS} readings cover")
    return grown


def _split(command: str, depth: int, first: str, scoped: bool) -> list[_Piece]:
    """``(operator before it, readings)`` per piece; see ``split_pieces`` and ``read_pieces``."""
    pieces: list[_Piece] = []
    before, texts, quote, i = first, [""], "", 0
    while i < len(command):
        ch = command[i]
        step = command[i:i + 2] if ch == "\\" and quote != "'" else ch
        opener = "" if quote else next((o for o in _SUBSTITUTIONS if command.startswith(o, i)), "")
        op = "" if quote or opener or len(step) == 2 else _operator_at(command, i)
        if opener:
            inner, i = _substitution(command, i, opener, depth, scoped)
            pieces.extend(inner)
            texts = _extend(texts, opener)
        elif op:
            pieces.append((before, texts))
            before, texts, i = op, [""], i + len(op)
        else:
            quote = quote if len(step) == 2 else _quote_step(ch, quote)
            texts, i = [text + step for text in texts], i + len(step)
    if quote:
        raise ShellReadError(f"unbalanced {quote} quote")
    pieces.append((before, texts))
    return pieces


def split_pieces(command: str, scoped: bool = False) -> list[tuple[str, str]]:
    """``(operator before it, piece)`` for each piece between unquoted control operators.

    An unquoted substitution (``$(...)``, a backtick pair, ``<(...)``, ``>(...)``) does not end its command: its inner
    text becomes pieces of their own (listed first, its first command tagged with the opener), and the command around
    it keeps ONE word in its place, ``SUBSTITUTED_WORD``, so ``cat <(true) .env`` still reads ``.env`` (hstack#6755).
    Before, ``(`` and ``)`` ended the command there and ``.env`` read as a new command name. With ``scoped``, each
    substitution's pieces sit between an ``(ENTER, "")`` and a ``(LEAVE, "")`` piece. ``read_pieces`` adds the
    readings where a command substitution expands to nothing."""
    return [(before, texts[0]) for before, texts in _split(command, 0, "", scoped)]


def floor_pieces(command: str) -> list[tuple[str, str]]:
    """``(operator before it, piece)`` as the guards read ``command`` before hstack#6755: every ``(``, ``)``, ``$(``
    and backtick ends a command, so the text after a substitution reads as a command of its own."""
    pieces: list[tuple[str, str]] = []
    before, start, quote, i = "", 0, "", 0
    while i < len(command):
        ch = command[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        op = "" if quote else _operator_at(command, i, _FLOOR_OPERATORS)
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


def reading_passes(command: str, scoped: bool = False) -> list[list[tuple[str, str, bool]]]:
    """The readings of ``command`` as passes, each read in order on its own: ``read_pieces``, then, when ``command``
    holds a substitution, ``floor_pieces``. The floor reads a substitution's output as a command break (the text after
    it a new command), so the guards never allow what they refused before hstack#6755."""
    passes = [read_pieces(command, scoped)]
    if any(opener in command for opener in _SUBSTITUTIONS):
        passes.append([(before, piece, False) for before, piece in floor_pieces(command)])
    return passes


def read_pieces(command: str, scoped: bool = False) -> list[tuple[str, str, bool]]:
    """``(operator before it, piece, alternate)``: each piece of ``split_pieces`` (``alternate`` False), followed by
    its other readings (``alternate`` True), one per combination of each of its command substitutions being a word,
    nothing or a word break.

    Bash drops an empty unquoted expansion, so ``cat .env$(true)`` and ``$(true) cat .env`` run ``cat .env``, while
    a non-empty one is a word (``grep -e $(echo T) .env`` reads ``.env``), and each substitution of one command goes
    its own way (``grep $(echo .) .env$(true)`` runs ``grep . .env``): a guard checks every reading."""
    return [(before, text, n > 0) for before, texts in _split(command, 0, "", scoped) for n, text in enumerate(texts)]


def _scan(piece: str) -> tuple[list[bool], list[str]]:
    """``(redirects, tokens)`` of one piece: its ``shlex`` words, every bare ``#`` inside a word escaped first (shlex
    would start a comment there, the shell reads a character: ``git stash push -m task#42``; hstack#6754), and per
    word whether its raw text starts with a redirection operator written bare, no quote or backslash up to the
    operator's end: ``grep -e '>|TOKEN' .env`` passes a pattern, ``2>&1`` and ``>"out"`` redirect (#6723)."""
    starts: list[bool] = []
    out: list[str] = []
    quote, in_word, i = "", False, 0
    while i < len(piece):
        ch, step = piece[i], 1
        if quote:
            quote = "" if ch == quote else quote
            step = 2 if ch == "\\" and quote == '"' else 1
        elif ch == "#" and not in_word:
            end = piece.find("\n", i)
            step = (len(piece) if end < 0 else end) - i  # a comment: kept for shlex to drop
        elif ch in " \t\r\n":
            in_word = False
        else:
            if not in_word:
                starts.append(_RAW_REDIRECT.match(piece, i) is not None)
                in_word = True
            out.append("\\" if ch == "#" else "")
            quote = ch if ch in "'\"" else ""
            step = 2 if ch == "\\" else 1
        out.append(piece[i:i + step])
        i += step
    try:
        return starts, shlex.split("".join(out), comments=True)
    except ValueError as exc:
        raise ShellReadError(str(exc)) from exc


def words_of(piece: str) -> tuple[list[str], bool]:
    """The shell words of one piece, redirections removed, and whether a ``<`` redirection feeds its stdin; a quoted
    or escaped operator is a word, never a redirection, and a ``#`` inside a word stays in it (:func:`_scan`)."""
    bare, tokens = _scan(piece)
    if len(bare) != len(tokens):
        raise ShellReadError(f"cannot tell its quoted words apart ({len(tokens)} words, {len(bare)} starts)")
    words: list[str] = []
    skip, fed = False, False
    for token, unquoted in zip(tokens, bare):
        if skip:
            skip = False
            continue
        redirect = _REDIRECT.fullmatch(token) if unquoted else None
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
    glued to a word (``cat<.env``); a ``#`` inside a word stays in it (:func:`_scan`)."""
    _redirects, tokens = _scan(piece)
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
    """Every simple command of ``command``, in order, descending into shell ``-c`` scripts (four levels at most): the
    commands of each pass of ``reading_passes``, each pass following ``cd`` from ``cwd`` on its own."""
    found: list[Simple] = []
    for pieces in reading_passes(strip_heredocs(command), scoped=True):
        found.extend(_pass_commands(pieces, cwd, home, depth))
    return found


def _pass_commands(pieces: list[tuple[str, str, bool]], cwd: str, home: str, depth: int) -> list[Simple]:
    """The simple commands of one reading pass. A ``cd`` inside a substitution moves only that substitution's later
    commands (it runs in a subshell); an alternate reading runs from the directory its primary reading ran from."""
    found: list[Simple] = []
    outer: list[str] = []
    prior = cwd
    for before, piece, alternate in pieces:
        if before in (ENTER, LEAVE):
            cwd = _scope_cwd(before, cwd, outer)
            continue
        here = prior if alternate else cwd
        prior = here
        raw, fed = words_of(piece)
        words = command_words(raw)
        if not words:
            continue
        found.append(Simple(tuple(words), here, fed or before in ("|", ">(")))
        script = inner_script(words)
        if script is not None and depth < 4:
            found.extend(simple_commands(script, here, home, depth + 1))
        cwd = _next_cwd(words, here, home)
    return found


def _scope_cwd(marker: str, cwd: str, outer: list[str]) -> str:
    """The directory after a substitution marker: ENTER saves ``cwd`` on ``outer``, LEAVE restores the saved one."""
    if marker == ENTER:
        outer.append(cwd)
        return cwd
    return outer.pop()
