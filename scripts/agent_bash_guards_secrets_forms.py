"""The command forms the secret-output guard (``agent_bash_guards_secrets``) knows print an environment.

One simple command's words in, a kind out:

* ``NONE``: prints no environment;
* ``PRINTS``: prints one to its standard output in a form the redactor parses (NUL-framed ``env -0`` or
  ``/proc/<pid>/environ``, JSON), so the trusted redactor right after it in the pipeline makes it safe;
* ``FILE``: any read of an env file (``.env``, ``.env.*``, ``*.env``, ``.envrc``): env files are never readable by
  agents, not even their key names through the redactor, since shell quoting and line continuations cannot be bounded
  safely (OPERATOR DECISION 2026-12-11 on hstack#6211, round 9; secrets reach agents through the broker of
  hstack#6212);
* ``UNFRAMED``: prints records whose boundaries the redactor cannot see, so no redactor can mask them safely: an
  environment dumped one variable per LINE, where a multi-line secret (a private key) cannot be told from the next
  variable (OPERATOR DECISION 2026-12-11 on hstack#6211: only the NUL-framed ``env -0`` / ``printenv -0`` dumps may go
  through the redactor), a partial or decorated read of a process environment (``tail``, ``grep``, ``cat -n``: only
  a plain ``cat`` keeps every record whole), and a ``docker inspect`` template that renders the environment as Go text
  (``{{.Config.Env}}`` joins the entries with spaces; ``{{json .Config.Env}}`` is framed);
* ``KEYLESS``: prints a value without its key (``printenv NAME``), which no redactor can classify;
* ``LEAKS``: sends it where no redactor can follow, or holds a part this guard cannot read.

The forms (hstack#6210):

* ``env`` wrapping no command (``env``, ``env -u X``, ``env FOO=1``; ``env -0`` / ``--null`` is the framed form) and
  ``printenv`` (``-0`` framed; with a variable name, keyless);
* ``set`` with no argument, and ``export`` / ``declare`` / ``typeset`` with nothing but options (not ``-f`` / ``-F``),
  all unframed;
* ``docker`` / ``podman`` / ``nerdctl`` ``inspect`` without a ``--format`` template that leaves out the environment
  (``{{.State.Status}}`` passes; ``.Config``, any ``Env``, ``{{.}}`` and ``{{json .}}`` do not);
* a reader (``cat``, ``less``, ``head``, ``tail``, ``grep``, ...) of an env file: ``.env``, ``.env.*``, ``*.env``,
  ``.envrc`` or a ``/proc/<pid>/environ``; a template (``.env.example``, ``.sample``, ``.template``, ``.dist``) passes;
* each of these run through ``sudo`` / ``doas``, the shared reader's transparent wrappers, ``bash -c`` (any shell),
  ``eval``, ``ssh <host> <command>``, or ``docker`` / ``podman`` / ``nerdctl`` / ``docker-compose`` / ``kubectl`` /
  ``oc`` ``exec`` / ``run`` / ``debug`` (any later word may start the command it runs there), or
  ``hstack secret run <name>... --`` (hstack#6212), which starts its command with secrets in the environment.

A word holding a command substitution (``$(...)``, a backtick) whose text names one of these forms is unreadable here,
so it counts as ``LEAKS``: the guard fails closed.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Sequence

from agent_bash_guards_search import GREP_FAMILY, grep_reads_env_file
from agent_bash_guards_shell import command_words, inner_script, resolve_dir

NONE, PRINTS, FILE, UNFRAMED, KEYLESS, LEAKS = 0, 1, 2, 3, 4, 5
# Any text naming a form above; also the fast path and the fail-closed test for text this guard cannot read.
SECRET_WORDS = re.compile(
    r"(?<![\w-])(?:env|printenv|set|export|declare|typeset|readonly|inspect|environ)(?![\w-])|\.env")
REDACTOR = "redact_env.py"
CONTAINER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)*)?")
_HSTACK = re.compile(r"(?:-[A-Za-z]*m)?hstack(?:\.cli)?")
_SYSTEM_BIN = frozenset({"/usr/bin", "/usr/local/bin", "/opt/homebrew/bin"})
_ABSOLUTE = ("/", "~", "$HOME", "${HOME}")
_PYTHON_FLAGS = frozenset({"-I", "-u", "-B", "-E", "-s", "-S", "-O", "-OO", "-P"})
_KEEP = frozenset({"env", "sudo", "doas"})
_NUL_FLAGS = frozenset({"-0", "--null"})
_ENV_VALUE_OPTIONS = frozenset({"-u", "-C", "-P", "--unset", "--chdir"})
_SUDO_VALUE_OPTIONS = frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "--user", "--group"})
_SSH_VALUE_LETTERS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
_DUMPERS = frozenset({"export", "declare", "typeset", "readonly"})
_INSPECTORS = frozenset({"docker", "podman", "nerdctl"})
_RUNNERS = {"docker": {"exec", "run"}, "podman": {"exec", "run"}, "nerdctl": {"exec", "run"},
            "docker-compose": {"exec", "run"}, "kubectl": {"exec", "run", "debug"},
            "oc": {"exec", "rsh", "run", "debug"}}
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_READERS = frozenset({"cat", "less", "more", "head", "tail", "grep", "egrep", "fgrep", "zgrep", "rg", "ag", "bat",
                      "batcat", "tac", "nl", "strings", "xxd", "od", "hexdump", "awk", "gawk", "sed", "cut", "sort",
                      "uniq", "column", "diff", "base64", "jq", "yq"})
# Readers whose first operand is a pattern or a program, not a file.
_PATTERN_FIRST = frozenset({"grep", "egrep", "fgrep", "zgrep", "rg", "ag", "awk", "gawk", "sed", "jq", "yq"})
_TEMPLATE_SUFFIXES =(".example", ".sample", ".template", ".dist")
# A template field that reaches the environment: `.Config` / `.ContainerConfig` whole, the root `.` or `$` whole.
# A template whose only action renders JSON (``{{json .Config.Env}}``): its strings are framed.
_JSON_ONLY = re.compile(r"\s*\{\{-?\s*json\s+[^{}]*?-?\}\}\s*")
_WHOLE_OBJECT = re.compile(r"\.(?:Config|ContainerConfig)(?![\w.])|(?<![\w\])$])\.(?![\w])|\$(?![\w.])")

# Reads a nested script; the flag says it runs on another host (``ssh``, a container), where no local redactor counts.
ScriptKind = Callable[[str, bool], int]


def name_of(words: Sequence[str]) -> str:
    """The command's basename; ``env>x`` (a redirection glued to the name) reads as ``env``."""
    return os.path.basename(re.split(r"[<>]", words[0], maxsplit=1)[0]) if words else ""


def env_file(word: str) -> bool:
    """Whether ``word`` names an env file or a process environment (``/proc/<pid>/environ``)."""
    base = word.rstrip("/").rsplit("/", 1)[-1]
    if base == "environ":
        return True
    if not (base.startswith(".env") or base.endswith(".env")):
        return False
    return not base.endswith(_TEMPLATE_SUFFIXES)


def _is_trusted(path: str, cwd: str, home: str, trusted: str) -> bool:
    """Whether ``path`` (a file path, never a bare name looked up on PATH) resolves to the trusted redactor. ``cwd``
    ``''`` is a directory the guard could not follow (a ``cd`` in a subshell): only an absolute path counts then."""
    if "/" not in path or os.path.basename(path) != REDACTOR:
        return False
    if not cwd and not path.startswith(_ABSOLUTE):
        return False
    return os.path.realpath(resolve_dir(path, cwd or "/", home)) == os.path.realpath(trusted)


def _is_interpreter(word: str) -> bool:
    """A bare ``python3`` / ``python`` (looked up on PATH) or one under a standard system install directory, never
    one at another path (``/tmp/python3`` could be anything)."""
    if not _PYTHON.fullmatch(os.path.basename(word)):
        return False
    return "/" not in word or os.path.dirname(os.path.normpath(word)) in _SYSTEM_BIN


def is_redactor(raw: Sequence[str], cwd: str | None, home: str, trusted: str) -> bool:
    """Whether these words run the TRUSTED redactor alone (``[python3 [-I]] <path>/redact_env.py [--keys-only]``),
    resolved from ``cwd``. ``cwd`` None means the command runs on another host, where no file here proves what runs."""
    words = [w for w in command_words(list(raw)) if w != "--keys-only"]
    if not words or cwd is None:
        return False
    if os.path.basename(words[0]) == REDACTOR:
        return len(words) == 1 and _is_trusted(words[0], cwd, home, trusted)
    if not _is_interpreter(words[0]):
        return False
    rest = [w for w in words[1:] if w not in _PYTHON_FLAGS]
    return len(rest) == 1 and _is_trusted(rest[0], cwd, home, trusted)


def _nul_flag(arg: str) -> bool:
    """``-0``, ``--null`` or a bundle of env's value-less flags holding ``0`` (``-i0``)."""
    return arg in _NUL_FLAGS or re.fullmatch(r"-[iv]*0[iv]*", arg) is not None


def _env_command(args: Sequence[str]) -> tuple[list[str], int]:
    """``(the command env <args> runs, NONE)``, or ``([], PRINTS / UNFRAMED)`` when it runs none and so dumps the
    environment, NUL-framed (``-0``) or not; an unreadable ``-S`` string counts as an unframed dump."""
    i, framed = 0, False
    while i < len(args) and args[i].startswith("-"):
        arg = args[i]
        if arg == "--":
            i += 1
            break
        if arg.startswith(("-S", "--split-string")):
            return [], UNFRAMED
        framed = framed or (arg not in _ENV_VALUE_OPTIONS and _nul_flag(arg))
        i += 2 if arg in _ENV_VALUE_OPTIONS else 1
    while i < len(args) and _ASSIGNMENT.fullmatch(args[i]):
        i += 1
    if i < len(args):
        return list(args[i:]), NONE
    return [], PRINTS if framed else UNFRAMED


def _after_options(args: Sequence[str], with_value: frozenset[str]) -> list[str]:
    """``args`` from the first one that is not an option (or its value); ``--`` ends the options."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--":
            return list(args[i + 1:])
        i += 2 if args[i] in with_value else 1
    return list(args[i:])


def peel(raw: Sequence[str]) -> tuple[list[str], int]:
    """``(the words that run, NONE)``, or ``(words, PRINTS / UNFRAMED)`` when an ``env`` with no command dumps."""
    words = list(raw)
    for _ in range(16):
        words = command_words(words, keep=_KEEP)
        name = name_of(words)
        if name == "env":
            rest, dump = _env_command(words[1:])
            if dump != NONE:
                return words, dump
            words = rest
        elif name in ("sudo", "doas"):
            words = _after_options(words[1:], _SUDO_VALUE_OPTIONS)
        else:
            return words, NONE
    return words, UNFRAMED


def _printenv_kind(args: Sequence[str]) -> int:
    """A named ``printenv`` prints values without keys; a bare one dumps, framed only with ``-0``."""
    if any(not a.startswith("-") for a in args):
        return KEYLESS
    return PRINTS if any(_nul_flag(a) for a in args) else UNFRAMED


def _dumps_variables(name: str, args: Sequence[str]) -> bool:
    """``set`` alone; ``export`` / ``declare`` / ``typeset`` / ``readonly`` alone, with only options (not the function
    listings), or with ``-p`` (``declare -p NAME`` prints that variable's value, keyed by its declaration)."""
    if not args:
        return name == "set" or name in _DUMPERS
    if name == "set":
        return False
    if any(a.startswith("-") and not a.startswith("--") and "p" in a for a in args):
        return True
    return all(a.startswith("-") and not set(a) & {"f", "F"} for a in args)


def _inspect_templates(args: Sequence[str]) -> list[str]:
    """Every ``--format`` / ``-f`` template given to ``docker inspect``."""
    found: list[str] = []
    for i, arg in enumerate(args):
        if arg in ("-f", "--format"):
            found.append(args[i + 1] if i + 1 < len(args) else "")
        elif arg.startswith(("--format=", "-f=")):
            found.append(arg.split("=", 1)[1])
        elif arg.startswith("-f") and not arg.startswith("--"):
            found.append(arg[2:])
    return found


def _template_kind(template: str) -> int:
    """``NONE`` for a template that leaves the environment out, ``PRINTS`` for a JSON rendering of it (``json`` or
    one ``{{json ...}}`` action), ``UNFRAMED`` for any other rendering (Go text joins the entries with spaces)."""
    if template == "json":
        return PRINTS
    if "{{" not in template:
        return UNFRAMED
    if not (re.search("env", template, re.I) or _WHOLE_OBJECT.search(template)):
        return NONE
    return PRINTS if _JSON_ONLY.fullmatch(template) else UNFRAMED


def _inspect_kind(args: Sequence[str]) -> int:
    templates = _inspect_templates(args)
    return max((_template_kind(t) for t in templates), default=PRINTS)


def environ_file(word: str) -> bool:
    """Whether ``word`` names a process environment (``/proc/<pid>/environ``): NUL-framed, unlike an env file."""
    return word.rstrip("/").rsplit("/", 1)[-1] == "environ"


def env_read_kind(files: Sequence[str], plain_cat: bool) -> int:
    """The kind of a read of these env files: ``FILE`` when any is an env file (never readable), else, for process
    environments (NUL-framed), ``PRINTS`` for a plain whole-file ``cat`` and ``UNFRAMED`` for any other reader."""
    if not all(environ_file(f) for f in files):
        return FILE
    return PRINTS if plain_cat else UNFRAMED


def _reads_env_file(name: str, args: Sequence[str]) -> bool:
    """Whether a file operand is an env file; the pattern or program operand (``grep '.env' notes.md``) is not one,
    unless an ``-e`` / ``-f`` option carries it, in which case every operand counts (a stray value fails closed)."""
    if name == "sed":
        return any(env_file(a) for a in args if not a.startswith("-"))
    if name in GREP_FAMILY:
        return grep_reads_env_file(args, env_file)  # a grep read word by word (hstack#6139 #6211)
    operands = [a for a in args if not a.startswith("-")]
    pattern_given = any(a.startswith(("-e", "-f", "--regexp", "--file", "--expression")) for a in args)
    if name in _PATTERN_FIRST and not pattern_given:
        operands = operands[1:]
    return any(env_file(a) for a in operands)


def _ssh_script(args: Sequence[str]) -> str:
    """The remote command of ``ssh <args>``: every word after the destination, joined as the remote shell reads it."""
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "--":
        letters = args[i][1:]
        hit = next((k for k, ch in enumerate(letters) if ch in _SSH_VALUE_LETTERS), None)
        i += 2 if hit is not None and hit == len(letters) - 1 else 1
    if i < len(args) and args[i] == "--":
        i += 1
    return " ".join(args[i + 1:])


def _unreadable_substitution(words: Sequence[str]) -> bool:
    return any(("$(" in w or "`" in w) and SECRET_WORDS.search(w) for w in words)


def _secret_run_command(words: Sequence[str]) -> list[str]:
    """The command ``hstack secret run <name>... -- <command>`` starts, else none. Python may run hstack too: as a
    module (``python3 -m hstack``, ``-mhstack``, ``-Im hstack.cli``) or by the path of its script."""
    name = name_of(words)
    if name != "hstack" and not _PYTHON.fullmatch(name):
        return []
    for i, word in enumerate(words):
        rest = list(words[i + 1:])
        if _HSTACK.fullmatch(os.path.basename(word)) and rest[:2] == ["secret", "run"] and "--" in rest:
            return rest[rest.index("--") + 1:]
    return []


def _wrapped_kind(name: str, words: list[str], script_kind: ScriptKind, remote: bool) -> int:
    """The kind of a command another command runs: a shell ``-c`` script, ``eval``, ``ssh``, a container exec or
    ``hstack secret run``."""
    if name in _SHELLS:
        script = inner_script(words)
        return script_kind(script, remote) if script is not None else NONE
    if name == "eval":
        return script_kind(" ".join(words[1:]), remote)
    if name == "ssh":
        return script_kind(_ssh_script(words[1:]), True)
    if name in _RUNNERS and _RUNNERS[name] & set(words[1:]):
        return max((stage_kind(words[i:], script_kind, True) for i in range(2, len(words))), default=NONE)
    launched = _secret_run_command(words)
    return stage_kind(launched, script_kind, remote) if launched else NONE


def stage_kind(raw: Sequence[str], script_kind: ScriptKind, remote: bool = False) -> int:
    """The kind of one simple command; ``script_kind`` reads a nested script, ``remote`` says it runs elsewhere."""
    if _unreadable_substitution(raw):
        return LEAKS
    words, dump = peel(raw)
    if dump != NONE:
        return dump
    name = name_of(words)
    if not name:
        return NONE
    args = words[1:]
    if name == "printenv":
        return _printenv_kind(args)
    if name in _DUMPERS | {"set"} and _dumps_variables(name, args):
        return UNFRAMED
    if name in _INSPECTORS and "inspect" in args:
        return _inspect_kind(args)
    if name in _READERS and _reads_env_file(name, args):
        plain_cat = name == "cat" and not any(a.startswith("-") for a in args)
        return env_read_kind([a for a in args if env_file(a)], plain_cat)
    return _wrapped_kind(name, words, script_kind, remote)


def interprets_stdin(raw: Sequence[str]) -> bool:
    """Whether this command runs its standard input as commands (a shell without ``-c``, ``ssh``, a container exec)."""
    words, _dump = peel(raw)
    name = name_of(words)
    if name in _SHELLS:
        return inner_script(words) is None
    launched = _secret_run_command(words)
    return interprets_stdin(launched) if launched else name == "ssh" or name in _RUNNERS
