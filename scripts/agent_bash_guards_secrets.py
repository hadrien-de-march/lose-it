"""Secret-output guard (hstack#6210): refuse a command that prints an environment, except a few exact templates.

On 2026-12-10 and 2026-12-11 a consumer's agent twice printed a live secret into its own transcript while reading an
environment: once from ``docker inspect`` output on a runner box, once from ``env | grep <word>`` inside a backend
container. Both secrets had to be rotated; briefs that said "never print a token" stopped neither.

THREAT MODEL (OPERATOR DECISIONS 2026-12-11 on hstack#6211: accidental leaks first, then hostile agents too): this
guard stops accidental output and cheap evasions (``e''nv``, a planted ``python3`` or redactor reached through a
``cd`` it cannot follow); a determined hostile agent is answered by the broker redesign of hstack#6212 (agents never
hold secret values), because no command filter can stop ``python3 -c`` printing ``os.environ``.

ALLOWED: exactly these commands (round 10 of hstack#6211, DECIDED comment 7618884708), each matched on the WHOLE
shell-normalised command, with nothing added (no other word, stage, redirection, assignment prefix or comment):

* ``env -0 | python3 scripts/redact_env.py``
* ``printenv -0 | python3 scripts/redact_env.py``
* ``docker exec <name> env -0 | python3 scripts/redact_env.py``
* ``docker inspect --format '{{json .Config.Env}}' <name> | python3 scripts/redact_env.py``

each optionally ending in ``--keys-only``, the redactor named ``scripts/redact_env.py`` from the repository root or
by its trusted absolute path. A command holding any character outside a small set (``#``, ``$``, a backtick, ``;``,
``&``, ``<``, ``>``, a backslash, a newline, ...) is never a template, so a comment or an expansion cannot hide in one.
Any other command that prints an environment is REFUSED, whatever follows it (round-9 findings: a commented pipe, a
``PATH=`` prefix on the redactor, a key-stripping JSON template, a redirection into the redactor). An env file
(``.env``) is never readable by agents, in any form, not even its key names through the redactor (OPERATOR DECISION
2026-12-11 on hstack#6211, round 9): shell quoting and line continuations cannot be bounded safely, and secrets reach
agents through the broker of hstack#6212.

Detected (a deny-list, so a further way around it is a follow-up, not a hole in the templates): every form
``agent_bash_guards_secrets_forms`` lists (``env``, ``printenv``, ``set``, ``declare -p`` and its kin, ``docker
inspect`` without an env-free ``--format``, a container ``exec`` of those, any read of an env file, ``sed`` included).
The trusted redactor is the ``redact_env.py`` shipped beside this guard (the repository's ``scripts/redact_env.py``).
An environment DUMP passes only NUL-framed (OPERATOR DECISION 2026-12-11 on hstack#6211: ``env -0`` into the
redactor, nothing else), because one variable per line cannot tell a multi-line secret from the next variable.

Unlike the other Bash guards this one is a leak guard, so it FAILS CLOSED: a command it cannot read (an unbalanced
quote, a command substitution, a heredoc fed to a shell) that names one of these forms is refused. The override line is
``Secret-output override: <reason>`` in the Bash call's description (logged).
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
from collections.abc import Iterator
from dataclasses import dataclass, replace

import agent_bash_guards_secrets_forms as FORMS
from agent_bash_guards_shell import (
    ShellReadError,
    command_words,
    reading_passes,
    redirections,
    strip_heredocs,
    words_of,
)

OVERRIDE_KEY = "Secret-output override:"
REDACT = "python3 scripts/redact_env.py"
DUMP = f"env -0 | {REDACT}"
TRUSTED_REDACTOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), FORMS.REDACTOR)
_MAX_DEPTH = 4
# What ``_operand_after_case`` looks for, each after the one before it: a substitution closed by a parenthesis, the
# word ``case``, and an operand that makes the command around the substitution print secrets.
_CASE_THEN_OPERAND = (re.compile(r"[$<>]\("), re.compile(r"(?<![\w-])case(?![\w-])"),
                      re.compile(r"\.env|(?<![\w-])(?:environ|inspect)(?![\w-])"))
_QUOTING = re.compile(r"\\\n|['\"\\]")  # a line continuation, a quote, an escape
_LABEL_CHARS = 80
_LOGGED_CHARS = 500
Finding = tuple[int, str]
# The only characters a template may hold: no comment, expansion, redirection, list operator or escape can be built.
_TEMPLATE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _-./|'\"{}")
_ANY_NAME = ""
# Where the ``python3`` a template runs may really live (round 11 of hstack#6211, DECIDED under the operator's
# delegation): the bare name is resolved on the hook's PATH, then through its symlinks, and must land under one of
# these system or package-manager roots, so a ``python3`` planted earlier on PATH never receives the raw dump.
# Homebrew links ``/opt/homebrew/bin/python3`` into its Cellar, so the Cellar roots count with the bin roots.
SYSTEM_PYTHON_ROOTS = ("/usr/bin", "/usr/local/bin", "/opt/homebrew/bin", "/Library/Frameworks/Python.framework",
                       "/opt/homebrew/Cellar", "/usr/local/Cellar")
# The sources a template may pipe into the redactor; ``_ANY_NAME`` stands for one container name.
_SOURCES = (("env", "-0"), ("printenv", "-0"), ("docker", "exec", _ANY_NAME, "env", "-0"),
            ("docker", "inspect", "--format", "{{json .Config.Env}}", _ANY_NAME))


@dataclass(frozen=True)
class Where:
    """Where a script runs: its directory (None on another host, where no local redactor counts), HOME, the redactor."""

    cwd: str | None
    home: str
    trusted: str


def mentions(command: str) -> bool:
    """Whether ``command`` names any env-printing form (the fast path, and the fail-closed test)."""
    return FORMS.SECRET_WORDS.search(command) is not None


def _stdout_away(redirects: list[tuple[str, str]]) -> bool:
    """Whether standard output is redirected away from the pipe (a file, stderr); ``2>&1`` and ``/dev/null`` are not."""
    for operator, target in redirects:
        fd = operator[:len(operator) - len(operator.lstrip("0123456789"))]
        if ">" in operator and fd in ("", "1") and target not in ("&1", "/dev/null"):
            return True
    return False


def _stdin_env_files(redirects: list[tuple[str, str]]) -> list[str]:
    """The env files a piece opens for reading: ``< file`` and the read-write ``<>`` / ``1<>`` (any descriptor)."""
    return [target for op, target in redirects
            if op.lstrip("0123456789") in ("<", "<>") and FORMS.env_file(target)]


def _plain_cat(raw: list[str]) -> bool:
    """A ``cat`` with no option and no operand (its stdin is the whole file): the only reader besides the redactor
    that keeps every record of an env file whole."""
    words = command_words(list(raw))
    return bool(words) and FORMS.name_of(words) == "cat" and len(words) == 1


def _classify(raw: list[str], piece: str, where: Where, depth: int, heredoc_names: bool) -> int:
    """The kind of one piece: what its words print, what an env file on its stdin prints, a heredoc it runs."""
    if heredoc_names and FORMS.interprets_stdin(raw):
        return FORMS.LEAKS

    def nested(script: str, remote: bool) -> int:
        return script_finding(script, replace(where, cwd=None) if remote else where, depth + 1)[0]

    kind = FORMS.stage_kind(raw, nested, where.cwd is None)
    files = _stdin_env_files(redirections(piece))
    if kind != FORMS.NONE or not files:
        return kind
    return FORMS.env_read_kind(files, _plain_cat(raw))


def label_of(raw: list[str], limit: int = _LABEL_CHARS) -> str:
    """The refused command as the refusal quotes it, never echoing a value: every word holding ``=`` keeps only what
    comes before its first ``=`` (``API_TOKEN=<redacted>``, ``--env=<redacted>``), since an assignment, an ``-e NAME=``
    value or a quoted remote script may carry a secret; at most ``limit`` characters."""
    words = [w.split("=", 1)[0] + "=<redacted>" if "=" in w else w for w in raw]
    return " ".join(words)[:limit]


def logged_command(command: str) -> str:
    """What the override log keeps of an overridden ``command``: its masked label (``label_of``) over every word, never
    the raw text (round 10's HIGH: ``API_TOKEN=x env`` must not reach the log with ``x``)."""
    try:
        return label_of(shlex.split(command), _LOGGED_CHARS)
    except ValueError:
        return "<a command this guard could not read; not logged>"


def _worse(current: Finding, kind: int, label: str) -> Finding:
    return (kind, label) if kind > current[0] else current


def piped_stages(reading: list[tuple[str, str, bool]]) -> Iterator[tuple[str, str, list[str]]]:
    """``(operator before it, piece, words)`` per piece of one reading pass (``reading_passes``); a newline right after
    ``|`` continues the pipeline, so the empty piece between them is dropped and the next piece reads as piped."""
    piped = False
    for before, piece, _alternate in reading:
        raw, _fed = words_of(piece)
        if piped and before == "\n" and not raw:
            continue
        if piped and before == "\n":
            before = "|"
        piped = before == "|" and not raw
        if not piped:
            yield before, piece, raw


def _stages(script: str) -> Iterator[tuple[str, str, list[str]]]:
    """``piped_stages`` of every reading pass of ``script``, one after the other (hstack#6755)."""
    for reading in reading_passes(script):
        yield from piped_stages(reading)


def _operand_after_case(script: str) -> bool:
    """Whether a secret operand follows a ``case`` inside a substitution (``cat $(case x in a) echo;; esac) .env``).

    The lone ``)`` of a ``case`` pattern reads as the substitution's end, which cuts the operands after it off their
    command. Telling the two apart takes the shell's whole grammar (three review rounds of #7263 each found one more
    form), so this looks at the text alone, quoting removed, and errs closed. A command NAME there (``env``) needs no
    such test: the floor pass of ``reading_passes`` reads it."""
    text, at = _QUOTING.sub("", script), 0
    for wanted in _CASE_THEN_OPERAND:
        found = wanted.search(text, at)
        if found is None:
            return False
        at = found.end()
    return True


def _pipelines(script: str, where: Where, depth: int) -> Finding:
    """The worst finding of ``script``: every piece that prints an environment is refused (only a whole command that
    is an exact template passes, before this runs); one whose output is sent away (``> file``) reads ``LEAKS``."""
    stripped = strip_heredocs(script)
    heredoc_names = len(FORMS.SECRET_WORDS.findall(script)) > len(FORMS.SECRET_WORDS.findall(stripped))
    worst: Finding = (FORMS.NONE, "")
    for _before, piece, raw in _stages(stripped):
        kind = _classify(raw, piece, where, depth, heredoc_names)
        if kind == FORMS.PRINTS and _stdout_away(redirections(piece)):
            kind = FORMS.LEAKS
        worst = _worse(worst, kind, label_of(raw))
    if worst[0] == FORMS.NONE and _operand_after_case(stripped):
        return FORMS.LEAKS, "a command this guard cannot read (a `case` in a substitution, then a secret operand)"
    return worst


def _source_matches(words: list[str]) -> bool:
    return any(len(words) == len(source) and all(
        FORMS.CONTAINER_NAME.fullmatch(word) if part == _ANY_NAME else word == part
        for word, part in zip(words, source)) for source in _SOURCES)


def _redactor_matches(words: list[str], where: Where) -> bool:
    """``python3 <redactor> [--keys-only]``: the redactor named ``scripts/redact_env.py`` resolving to the trusted
    one from ``where.cwd``, or by the trusted absolute path."""
    if words[-1:] == ["--keys-only"]:
        words = words[:-1]
    return (len(words) == 2 and words[0] == "python3" and words[1] in (f"scripts/{FORMS.REDACTOR}", where.trusted)
            and FORMS.is_redactor(words, where.cwd, where.home, where.trusted))


def python3_refusal() -> str | None:
    """Why the ``python3`` the hook's PATH resolves is not a system one (its real path is outside every
    ``SYSTEM_PYTHON_ROOTS``), or None."""
    found = shutil.which("python3")
    if found is None:
        return "`python3` is not on the hook's PATH, so no template can run the redactor"
    real = os.path.realpath(found)
    if any(real == root or real.startswith(root.rstrip("/") + "/") for root in SYSTEM_PYTHON_ROOTS):
        return None
    return (f"`python3` resolves to {real} (through {found}), outside the system roots "
            f"({', '.join(SYSTEM_PYTHON_ROOTS)}), so it may be a planted interpreter that would receive the raw dump")


def is_template(command: str, where: Where) -> bool:
    """Whether ``command`` is, whole, one of the allowed templates (module docstring). Only the template characters
    may appear, so Bash can read no comment, expansion, redirection or second command in it, and the words come from
    ``shlex`` in POSIX mode, which then splits exactly as Bash does."""
    if not set(command) <= _TEMPLATE_CHARS or command.count("|") != 1:
        return False
    source, redactor = command.split("|")
    try:
        return _source_matches(shlex.split(source)) and _redactor_matches(shlex.split(redactor), where)
    except ValueError:
        return False


def script_finding(script: str, where: Where, depth: int = 0) -> Finding:
    """``(kind, the offending command)`` for a whole script; what cannot be read and names a form ``LEAKS``."""
    if depth > _MAX_DEPTH:
        return (FORMS.LEAKS, "a command nested too deep to read") if mentions(script) else (FORMS.NONE, "")
    try:
        return _pipelines(script, where, depth)
    except ShellReadError as exc:
        if mentions(script):
            return FORMS.LEAKS, f"a command this guard cannot read ({exc})"
        return FORMS.NONE, ""


def _what(kind: int, label: str) -> str:
    if kind == FORMS.PRINTS:
        return (f"`{label}` prints an environment into the transcript, and any secret in it (a "
                "token, a password) is leaked for good")
    if kind == FORMS.FILE:
        return (f"`{label}` reads an env file, and env files are never readable by agents, in any form, not even "
                "their key names through the redactor (shell quoting and line continuations cannot be bounded "
                "safely; OPERATOR DECISION on hstack#6211); a command that needs a secret is started with "
                "`hstack secret run <name> -- <command>` (hstack#6212)")
    if kind == FORMS.UNFRAMED:
        return (f"`{label}` prints environment records whose boundaries no redactor can see (a dump one variable per "
                "line, where a multi-line secret such as a private key cannot be told from the next variable; a "
                "partial or numbered read of a process environment; a Go-text `docker inspect` template), so not "
                "even the "
                "redactor can mask it safely; only a NUL-framed dump (`env -0`, `printenv -0`) or a JSON rendering "
                "may go through it")
    if kind == FORMS.KEYLESS:
        return (f"`{label}` prints a value without its key, so no redactor can tell whether it is a secret; dump "
                "the whole environment keyed instead, with `printenv -0 | python3 scripts/redact_env.py` (nothing "
                "may follow the redactor)")
    return (f"`{label}` sends an environment (or an env file) where no trusted redactor can follow it (a redirection, "
            "a heredoc run by a shell, a redactor on another host) or could not be read, so this guard fails closed")


def refusal(command: str, cwd: str, home: str, trusted: str = TRUSTED_REDACTOR) -> str | None:
    """Why ``command`` (run in ``cwd``) is refused as printing an environment unredacted, or None. Every command is
    read: the forms are matched on its normalised words, never on its raw text."""
    where = Where(cwd, home, trusted)
    if is_template(command, where):
        planted = python3_refusal()
        return None if planted is None else (
            f"{planted}: the template (`{DUMP}` and its kin) runs only with a system `python3` first on PATH. A "
            f"deliberate exception: a line `{OVERRIDE_KEY} <reason>` in the Bash call's description (logged).")
    kind, label = script_finding(command, where)
    if kind == FORMS.NONE:
        return None
    return (f"{_what(kind, label)}: two live secrets leaked this way on 2026-12-10/11 (hstack#6210). Dump an "
            f"environment ONLY with one of these exact commands, nothing added (no other stage, redirection, "
            f"prefix or comment), run from the repository root or naming {trusted}: `{DUMP}`, "
            f"`printenv -0 | {REDACT}`, `docker exec <name> env -0 | {REDACT}`, "
            f"`docker inspect --format '{{{{json .Config.Env}}}}' <name> | {REDACT}`, each optionally ending in "
            "`--keys-only`. The redactor masks the values of keys naming TOKEN, SECRET, PASSWORD, PASSWD, KEY, "
            "CREDENTIAL, PRIVATE, AUTH or COOKIE in NUL-framed records and parsed JSON, and prints nothing for any "
            "other format; env files are never readable by agents (hstack#6212). A deliberate exception: a "
            f"line `{OVERRIDE_KEY} <reason>` in the Bash call's description (logged).")
