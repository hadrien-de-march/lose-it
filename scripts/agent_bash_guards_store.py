"""Secret-store guard (hstack#6212, row 3 of the agent-secrets plan): an agent never types a command that reads a value
out of the host's secret store.

The store is what ``hstack secret run NAME -- <command>`` reads: the login Keychain on macOS, and one file per secret in
``$HSTACK_SECRETS_DIR`` (default ``~/.config/hstack/secrets``). That launcher hands the value to one command and prints
it nowhere; a value that an agent reads itself stays in its transcript for good.

REFUSED, by whatever wrapper, assignment, substitution or nested shell the text shows:

* ``find-generic-password`` / ``find-internet-password`` with ``-w`` or ``-g``, and ``dump-keychain -d``;
* a command that names the folder or a file in it, unless it shows names only; a ``<`` from one of its files; the code
  of an interpreter (``python3 -c``, a heredoc) that names it; a recursive read (``grep -r``, ``tar``) of a parent of
  the folder, when the folder exists. A relative path, a ``cd``, a variable set in the same command, a wildcard and a
  link on the disk are followed. What a subshell sets ends with it, where the text shows its end (:func:`_scoped`).

ALLOWED: ``hstack secret run``, whose command is read like any other; the same ``security`` commands without ``-w`` and
``-g``, which show attributes and no value; ``ls`` of the folder; a search for these words in other files.

There is no override line: the launcher covers every use a command can have for a value, and a person who wants to see
one uses a terminal of their own. A command that cannot be read is refused when it names one of these reads.

This reads the command's TEXT. What a program or a script file does inside is not seen, so hstack's own Keychain readers
keep working, and neither is a name built at run time. It stops accidents, not a hostile agent: the broker (row 8 of the
plan) is the boundary.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

import agent_bash_guards_secrets_forms as FORMS
import agent_bash_guards_store_forms as READS
from agent_bash_guards_secrets import label_of, piped_stages
from agent_bash_guards_shell import (
    HEREDOC,
    SUBSTITUTED_WORD,
    ShellReadError,
    inner_script,
    redirections,
    resolve_dir,
    split_pieces,
    strip_heredocs,
    substitution_close,
    words_of,
)

_MAX_DEPTH = 6
_VARIABLE = re.compile(r"\$(?:\{(\w+)\}|(\w+))|(\x01\d+\x01)")
_ASSIGNED = re.compile(r"([A-Za-z_]\w*)=(.*)", re.DOTALL)
_LIFTED = re.compile(r"HSTACK_HEREDOC_(\d+)")
# A numbered substitution: between control characters, so that it never joins the name of a variable before it.
_NUMBERED = re.compile(r"\x01(\d+)\x01")
# What the search for substitutions stops at: an escaped character, a quote, an opener.
_STOPS = re.compile(r"\\[\s\S]|['\"]|[$<>]\(|`")
# Words that may stand before an assignment that lasts.
_DECLARERS = frozenset({"export", "local", "declare", "typeset", "readonly", "do", "then", "else", "{"})
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
# Commands that run a string they are given; the sentences any other command is given are left alone.
_RUNS_A_STRING = frozenset({"watch", "su", "tmux", "screen", "script", "env", "parallel", "trap", "alias", "xargs",
                            "flock", "docker", "podman", "nerdctl", "docker-compose", "kubectl", "oc"})
# What ends a compound command whose output may go on into a pipe.
_ENDS_A_GROUP = frozenset({"}", "done", "fi", "esac"})
_UNREADABLE = "a command this guard cannot read, which names the store"


class StoreRead(Exception):
    """A read of the store was found; the message is the command, as a refusal may quote it."""


@dataclass(frozen=True)
class _Substitution:
    """A command whose output stands in another command: its text, its opener, whether double quotes hold it."""

    text: str
    opener: str
    quoted: bool


@dataclass
class _Script:
    """What reading one script remembers from one command to the next."""

    text: str
    store: READS.Store
    depth: int = 0
    heredocs: list[tuple[bool, str]] = field(default_factory=list)  # (its word is quoted, its body), as lifted
    values: dict[str, str] = field(default_factory=dict)  # of the variables set, and of the numbered substitutions
    pipeline: list[tuple[list[str], list[str]]] = field(default_factory=list)  # (words, the bodies fed to them)

    def expanded(self, word: str) -> str:
        """``word`` with the variables this script has set and what stands for its substitutions."""
        return _VARIABLE.sub(lambda m: self.values.get(m[1] or m[2] or m[3], m[0]), word)

    def nested(self, text: str) -> None:
        """Check a script that a command of this one runs in a process of its own."""
        _check_script(replace(self, text=text, depth=self.depth + 1, values={}, pipeline=[]))


def _nested_scripts(name: str, words: list[str]) -> Iterator[str]:
    """The scripts these words run: ``bash -c``, ``eval``, ``ssh``, and the strings of ``_RUNS_A_STRING``."""
    if name in _SHELLS:
        yield inner_script(words) or ""
    elif name == "eval":
        yield " ".join(words[1:])
    elif name == "ssh":
        yield FORMS.ssh_script(words[1:])
    elif name in _RUNS_A_STRING:
        yield from (word for word in words[1:] if re.search(r"\s", word))


def _check_words(raw: list[str], script: _Script) -> None:
    """Raise for one command, given its words with their assignments and wrappers."""
    words, _dump = FORMS.peel(raw)
    if not words:
        return
    if launched := FORMS.secret_run_command(words):
        _check_words(launched, script)
        return
    name, args = FORMS.name_of(words), words[1:]
    runs_script = name in ("eval", "ssh") or (name in _SHELLS and inner_script(words) is not None)
    # A file of the folder in the place of a command is run, or is what a `case` in a substitution cut off its reader.
    if (("/" in words[0] and script.store.holds(words[0]))
            or (name not in READS.TEXT_ONLY and READS.keychain_read(words))
            or (not runs_script and READS.folder_read(name, args, script.store))
            or READS.code_read(name, args, script.store)):
        raise StoreRead(label_of(raw))
    for text in _nested_scripts(name, words):
        script.nested(text)


def _check_input(raw: list[str], script: _Script) -> None:
    """Raise when a command runs what it is fed (a heredoc, a here-string, a pipe) and that reads the store: a shell
    or ``ssh`` runs commands, ``security -i`` its own, an interpreter code, ``xargs`` a command on each name an earlier
    command lists."""
    words, _dump = FORMS.peel(raw)
    if not words:
        return
    name, args, earlier = FORMS.name_of(words), words[1:], script.pipeline[:-1]
    fed = [body for _stage, bodies in script.pipeline for body in bodies]
    texts = [*fed, *(" ".join(stage[1:]) for stage, _bodies in earlier)]
    if FORMS.interprets_stdin(raw):
        for text in texts:
            script.nested(text)
    if name == "security" and any(re.match(r"-[a-z]*i", a) for a in args) and any(map(READS.READ_TEXT.search, texts)):
        raise StoreRead(label_of(raw))
    program = next((a for a in args if (not a.startswith("-") or a == "-") and a not in fed), "-")
    if READS.CODE.fullmatch(name) and program == "-" and any(map(script.store.in_text, fed)):
        raise StoreRead(label_of(raw))
    if name == "xargs" and not any(READS.shows_names_only(os.path.basename(a), args) for a in args):
        if any(READS.names_folder(stage, script.store) for stage, _bodies in earlier):
            raise StoreRead(label_of(raw))


def _remember(raw: list[str], script: _Script) -> None:
    """Keep what a command sets for those after it: its variables, a ``for`` loop's, the directory of a ``cd``."""
    for word in raw:
        found = _ASSIGNED.fullmatch(word)
        if found is not None:
            script.values[found[1]] = found[2]
        elif word not in _DECLARERS and not word.startswith("-"):
            break
    words, _dump = FORMS.peel(raw)
    if words[:1] in (["for"], ["select"]) and words[2:3] == ["in"]:
        script.values[words[1]] = next(filter(script.store.reads, words[3:]), "")
    if words[:1] in (["cd"], ["pushd"]):
        target = next((w for w in words[1:] if not w.startswith("-")), "~")
        script.store = replace(script.store, cwd=resolve_dir(target, script.store.cwd, script.store.home))


def _lifted(text: str, heredocs: list[tuple[bool, str]]) -> str:
    """``text`` with each heredoc emptied and its word replaced by its place in ``heredocs``, where its body goes: a
    quote in a body would else be read as one of the command around it. One already lifted stays."""
    out = []
    lines = iter(text.split("\n"))
    for line in lines:
        ends = []
        for opening in HEREDOC.finditer(line):
            body = []
            while (following := next(lines, None)) is not None and following.strip() != opening[2]:
                body.append(following)
            if following is None:
                raise ShellReadError(f"heredoc {opening[2]!r} is not terminated")
            ends.append(opening[2])
            if body or not _LIFTED.fullmatch(opening[2]):
                heredocs.append((bool(opening[1]), "\n".join(body)))
                ends[-1] = f"HSTACK_HEREDOC_{len(heredocs) - 1}"
        names = iter(ends)
        out += [HEREDOC.sub(lambda m: m[0].replace(m[2], next(names)), line), *ends]
    return "\n".join(out)


def _numbered(text: str, quoting: bool = True) -> tuple[str, list[_Substitution]]:
    """``text`` with one numbered word for each substitution the shell runs, those in double quotes included, and the
    substitutions. In a heredoc (``quoting`` False) a quote is a character like any other."""
    out: list[str] = []
    found: list[_Substitution] = []
    quote, at = "", 0
    while (stop := _STOPS.search(text, at)) is not None:
        mark, end = stop[0], stop.end()
        out.append(text[at:stop.start()])
        if mark in ("'", '"'):
            if quoting and quote in ("", mark):
                quote = "" if quote else mark
        elif mark[0] == "\\" and quote == "'":
            mark, end = "\\", stop.start() + 1
        elif mark[0] != "\\" and quote != "'" and (mark in ("$(", "`") or (quoting and not quote)):
            close = substitution_close(text, end, mark)
            found.append(_Substitution(text[end:close], mark, bool(quote)))
            mark, end = f"\x01{len(found) - 1}\x01", close + 1
        out.append(mark)
        at = end
    return "".join([*out, text[at:]]), found


def _run_substitution(inner: _Substitution, state: _Script) -> str:
    """The word that stands for a substitution once its commands were checked: the folder's path when it lists the
    folder, so ``cat $(ls <folder>)`` reads as ``cat <folder>``."""
    lists = _check_script(replace(state, text=inner.text, depth=state.depth + 1, pipeline=[],
                                  values=dict(state.values)))
    return state.store.folders[0] if lists and inner.opener in ("$(", "`") else SUBSTITUTED_WORD


def _bodies(piece: str, raw: list[str], state: _Script) -> list[str]:
    """What the heredocs and the here-string of one piece feed it; the substitutions in a heredoc are checked."""
    lifted = [state.heredocs[int(n)] for n in _LIFTED.findall(piece) if int(n) < len(state.heredocs)]
    for quoted, body in lifted:
        for inner in [] if quoted else _numbered(body, quoting=False)[1]:
            _run_substitution(inner, state)
    return [body for _quoted, body in lifted] + ([w for w in raw if re.search(r"\s", w)] if "<<<" in piece else [])


def _check_piece(before: str, piece: str, found: list[_Substitution], state: _Script) -> bool:
    """Raise when one command of a script reads the store; else whether it names the folder. An unquoted substitution
    may leave nothing, or a space, so the command is read those two ways as well."""
    empty = piece
    for number in map(int, _NUMBERED.findall(piece)):
        if number < len(found):
            state.values[f"\x01{number}\x01"] = _run_substitution(found[number], state)
            if not found[number].quoted:
                empty = empty.replace(f"\x01{number}\x01", "\0")
    readings = dict.fromkeys([piece, empty.replace("\0", ""), empty.replace("\0", " ")])
    named = False
    for reading in readings:
        raw = [state.expanded(word) for word in words_of(reading)[0]]
        for operator, target in redirections(reading):
            if operator.lstrip("0123456789") in ("<", "<>") and state.store.reads(state.expanded(target)):
                raise StoreRead(label_of([*raw, "<", "(a file of the store)"]))
        _check_words(raw, state)
        named = named or READS.names_folder(raw, state.store)
        if reading is piece:
            state.pipeline = [*(state.pipeline if before == "|" else []), (raw, _bodies(piece, raw, state))]
            _check_input(raw, state)
    _remember([state.expanded(word) for word in words_of(piece)[0]], state)
    return named


def _scoped(text: str, pieces: list[tuple[str, str]]) -> bool:
    """Whether each parenthesis outside quotes opens or closes a subshell, and no group of commands feeds a pipe. If
    not, a ``cd`` in a subshell counts for the commands after it too, which errs closed: a lone parenthesis may belong
    to a ``case`` pattern or a comment, and a group may hand paths into the folder on to a reader."""
    depth = 0
    for (before, piece), (following, _piece) in zip(pieces, [*pieces[1:], ("", "")]):
        depth += (before == "(") - (before == ")")
        ends_group = before == ")" or bool(_ENDS_A_GROUP.intersection(piece.split()[:1]))
        if depth < 0 or (ends_group and following == "|"):
            return False
    return depth == 0 and not re.search(r"(?:^|\s)#", text)


def _check_pieces(text: str, found: list[_Substitution], script: _Script) -> bool:
    """:func:`_check_piece` for each command of ``text``, in order; whether one names the folder."""
    pieces = split_pieces(text)
    scoped, outer, named = _scoped(text, pieces), [], False
    for before, piece, _raw in piped_stages([(before, piece, False) for before, piece in pieces]):
        if scoped and before == "(":
            outer.append((script.store, dict(script.values)))
        elif scoped and before == ")":
            script.store, script.values = outer.pop()
        named = _check_piece(before, piece, found, script) or named
    return named


def _check_script(script: _Script) -> bool:
    """Raise :class:`StoreRead` when ``script`` reads the store, or cannot be read and names it; else whether one of
    its commands names the folder, so that its output may be a path into it."""
    text = re.sub(r"\\\n|[\x00\x01]", "", script.text)
    try:
        if script.depth > _MAX_DEPTH:
            raise ShellReadError("nested too deep")
        plain, found = _numbered(_lifted(text, script.heredocs))
        return _check_pieces(strip_heredocs(plain), found, script)
    except ShellReadError:
        if script.store.in_text(text):
            raise StoreRead(_UNREADABLE) from None
        return False


def refusal(command: str, cwd: str, home: str) -> str | None:
    """Why ``command`` (run in ``cwd``) is refused as reading the host's secret store, or None."""
    try:
        _check_script(_Script(command, READS.store_of(cwd, home, os.environ.get(READS.FOLDER_ENV))))
    except StoreRead as found:
        return (f"`{found}` reads a value out of this host's secret store, and it would stay in the transcript for "
                "good. Start the command that needs it with `hstack secret run NAME -- <command>`: it finds the "
                "value in its variable NAME, and nothing prints it. No override line allows the read; names alone "
                "may be shown (`ls` of the folder, `security find-generic-password` without -w and -g), and a text "
                "about these commands is written with the Write or Edit tool (hstack#6212).")
    return None
