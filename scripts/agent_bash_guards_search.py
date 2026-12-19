"""Search guard (hstack#5070): refuse a recursive search of the whole disk, the whole home or a configured heavy root.

On 2026-11-26 three agent sessions on a shared Mac ran ``ugrep -rn <name> ~/.cache/<research cache>`` (28 min before
it was killed), ``find / -name test.pkl -mmin -10`` and ``find /`` to look for one file, and starved the research
jobs running there. Refused here:

* ``find`` / ``bfs`` rooted at ``/`` or ``$HOME`` (``~``, ``$HOME``, ``${HOME}``, the home path itself), including no
  path while the working directory is one of them; ``-maxdepth`` makes it narrow enough;
* ``grep -r`` / ``-R`` / ``--recursive``, ``ugrep -r`` / ``-R``, ``rg`` and ``ag`` whose search root is ``/``, ``$HOME``
  or a configured heavy root (``agent_hooks.search_heavy_roots``), or a parent of one, with no narrower path given; a
  depth limit (``rg --max-depth``, ``ag --depth``) passes, and so does an ``rg`` / ``ag`` reading a pipe (never an
  ``rg --files``, which lists a tree and reads no input); ``find -f <path>`` (BSD) counts its value as a root.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence

from agent_bash_guards_shell import Simple, resolve_dir

OVERRIDE_KEY = "Search scope override:"
# find options that may come before the paths; -D (GNU) and -f (BSD) take a value.
_FIND_LEADING = frozenset({"-H", "-L", "-P", "-E", "-X", "-s", "-x", "-d", "-D", "-f"})
_FIND_LEADING_WITH_VALUE = frozenset({"-D", "-f"})
# Expression primaries spelled like a bundle of leading options (``-follow`` is not ``-f ollow``).
_FIND_F_PRIMARIES = ("-follow", "-fstype", "-false", "-fprint", "-fprint0", "-fprintf", "-fls", "-files0-from",
                     "-flags")
# Per tool family: the options that take a separate value (never a path to search) and those that limit the depth.
_LONG_VALUES = frozenset({
    "--regexp", "--file", "--max-count", "--after-context", "--before-context", "--context", "--glob", "--iglob",
    "--type", "--type-not", "--threads", "--max-columns", "--encoding", "--include", "--exclude", "--exclude-dir",
    "--ignore", "--ignore-dir", "--file-search-regex", "--max-depth", "--maxdepth", "--depth", "--replace", "--pre",
    "--sort", "--sortr", "--color", "--colors", "--label", "--binary-files", "--devices", "--directories",
})
# ripgrep's own long options that take a separate value (hstack#5233): ``rg --files --ignore-file /dev/null`` walks
# the working directory, and ``rg --files --path-separator / scripts`` lists only ``scripts``.
_RG_LONG_VALUES = frozenset({
    "--ignore-file", "--max-filesize", "--path-separator", "--pre-glob", "--context-separator", "--dfa-size-limit",
    "--regex-size-limit", "--engine", "--field-context-separator", "--field-match-separator", "--hostname-bin",
    "--hyperlink-format", "--type-add", "--type-clear", "--generate",
})
# ripgrep's mode (measured on ripgrep 15.2): a help or version flag wins wherever it stands; otherwise the LAST mode
# flag does, so ``rg --files --type-list`` prints the types and walks nothing, while ``rg --type-list --files`` lists
# the tree, ``rg --type-list --count x`` searches it and ``rg --files -l x`` searches for ``x``.
_RG_EXITS = frozenset({"--help", "-h", "--version", "-V", "--pcre2-version"})
_RG_PRINT_MODES = frozenset({"--generate", "--type-list"})
_RG_MODES = _RG_PRINT_MODES | frozenset({"--files", "-c", "--count", "--count-matches", "-l", "--files-with-matches",
                                         "--files-without-match", "--json"})
_VALUE_OPTIONS = {
    "grep": frozenset({"-e", "-f", "-m", "-A", "-B", "-C", "-d", "-D"}) | _LONG_VALUES,
    "rg": frozenset({"-e", "-f", "-m", "-A", "-B", "-C", "-g", "-t", "-T", "-j", "-M", "-E", "-r", "-d"}) | _LONG_VALUES
    | _RG_LONG_VALUES,
    "ag": frozenset({"-A", "-B", "-C", "-G", "-g", "-m"}) | _LONG_VALUES,
}
_DEPTH_LIMITS = {"find": frozenset({"-maxdepth"}), "grep": frozenset(),
                 "rg": frozenset({"-d", "--max-depth", "--maxdepth"}), "ag": frozenset({"--depth"})}
_FAMILY = {"find": "find", "bfs": "find", "gfind": "find", "grep": "grep", "ggrep": "grep", "egrep": "grep",
           "fgrep": "grep", "ugrep": "grep", "rg": "rg", "ag": "ag"}
ALTERNATIVE = ("search the repository or a named subdirectory instead (`rg <pattern> <repo>/src`), use `mdfind -name "
               "<file>` on macOS (Spotlight's index, no disk walk), or limit the depth (`find ~ -maxdepth 2 ...`)")


def _wide(root: str, home: str, heavy: Sequence[str]) -> str | None:
    """Why ``root`` is too wide to search whole, or None."""
    if root == "/":
        return "the whole disk (`/`)"
    if root == home:
        return f"the whole home directory ({home})"
    for heavy_root in heavy:
        if heavy_root == root or heavy_root.startswith(root.rstrip("/") + "/"):
            return f"the configured heavy root {heavy_root} (`agent_hooks.search_heavy_roots`)"
    return None


def _find_leading(words: Sequence[str]) -> tuple[int, list[str]]:
    """``(index of the first word after the leading options, the BSD -f roots)``. ``-f`` may stand alone, carry its
    value (``-f/``) or close a bundle (``-Lf /``); a GNU ``-D`` value is never a root, and an expression primary that
    merely starts with ``-f`` (``-follow``) ends the options."""
    i, roots = 1, []
    while i < len(words) and words[i].startswith("-") and words[i] not in ("-", "--") + _FIND_F_PRIMARIES:
        word = words[i]
        if word.startswith("-O"):
            i += 1
            continue
        flags, consumed = _option_flags(word, _FIND_LEADING_WITH_VALUE)
        if any(flag not in _FIND_LEADING for flag in flags):
            break
        if flags[-1] == "-f" and consumed == 1:
            roots.append(word[len(flags) + 1:])
        elif flags[-1] == "-f" and i + 1 < len(words):
            roots.append(words[i + 1])
        i += consumed
    return i, roots


def _find_roots(words: Sequence[str]) -> tuple[list[str], bool]:
    """``(paths, depth limited)`` of a find / bfs command; a BSD ``-f <path>`` is a root, a GNU ``-D`` value never."""
    i, roots = _find_leading(words)
    if i < len(words) and words[i] == "--":
        i += 1
    while i < len(words) and not words[i].startswith("-") and words[i] not in ("(", "!", ","):
        roots.append(words[i])
        i += 1
    return roots, any(w in _DEPTH_LIMITS["find"] for w in words[i:])


def _is_recursive_grep(options: Sequence[str]) -> bool:
    for option in options:
        if option in ("--recursive", "--dereference-recursive") or option.startswith("--directories=recurse"):
            return True
        if not option.startswith("--") and any(flag in option[1:] for flag in "rR"):
            return True
    return False


def _option_flags(word: str, value_options: frozenset[str]) -> tuple[list[str], int]:
    """``(the flags of one option word, the argv words it consumes)``. A short word is split into one flag per letter
    up to the first that takes a value: ``-rne`` is ``-r -n -e`` plus the next word, ``-eneedle`` is ``-e`` with
    ``needle`` attached, ``-d2`` is ``-d 2``; the letters of an attached value are never read as flags."""
    if word.startswith("--"):
        return [word], 2 if word in value_options else 1
    flags: list[str] = []
    for index, char in enumerate(word[1:], start=1):
        flags.append(f"-{char}")
        if flags[-1] in value_options:
            return flags, 2 if index == len(word) - 1 else 1
    return flags, 1


def _grep_parts(words: Sequence[str], family: str) -> tuple[list[str], list[str]]:
    """``(options, operands)`` of a grep / rg / ag command; an operand after ``--`` is never an option."""
    options: list[str] = []
    operands: list[str] = []
    i = 1
    while i < len(words):
        word = words[i]
        if word == "--":
            operands.extend(words[i + 1:])
            break
        if word.startswith("-") and word != "-":
            flags, consumed = _option_flags(word, _VALUE_OPTIONS[family])
            options.extend(flags)
            if family == "grep" and flags[-1] in ("-d", "--directories"):
                options.append(_grep_directories(words, i, len(flags), consumed))
            i += consumed
            continue
        operands.append(word)
        i += 1
    return options, operands


def _grep_directories(words: Sequence[str], i: int, flag_count: int, consumed: int) -> str:
    """grep's ``-d`` / ``--directories`` ACTION spelled ``--directories=<action>``, whether it is attached
    (``-drecurse``, ``-rdrecurse``) or the next word (``-d recurse``, ``--directories recurse``)."""
    if consumed == 1:
        return "--directories=" + words[i][flag_count + 1:]
    return "--directories=" + (words[i + 1] if i + 1 < len(words) else "")


def _pattern_given(options: Sequence[str]) -> bool:
    return any(o in ("-e", "-f", "--regexp", "--file") or o.startswith(("--regexp=", "--file=")) for o in options)


def _rg_mode(options: Sequence[str]) -> str | None:
    """The mode flag ripgrep obeys (``--help`` for any help or version flag), or None for a plain search."""
    flags = [option.split("=", 1)[0] for option in options]
    if _RG_EXITS.intersection(flags):
        return "--help"
    return next((flag for flag in reversed(flags) if flag in _RG_MODES), None)


def _grep_roots(cmd: Simple, family: str) -> list[str] | None:
    """The roots a grep / rg / ag command searches recursively, or None when it does not search a whole tree."""
    options, operands = _grep_parts(cmd.words, family)
    mode = _rg_mode(options) if family == "rg" else None
    if mode == "--help" or mode in _RG_PRINT_MODES:
        return None
    if family == "grep" and not _is_recursive_grep(options):
        return None
    if any(o.split("=", 1)[0] in _DEPTH_LIMITS[family] for o in options):
        return None
    # `rg --files` takes no pattern: every operand is a root, and it walks the working directory even from a pipe.
    files_mode = mode == "--files"
    paths = operands if files_mode or _pattern_given(options) else operands[1:]
    if not paths:
        return None if cmd.piped and family != "grep" and not files_mode else ["."]
    return paths


def _roots(cmd: Simple) -> tuple[list[str], bool] | None:
    """``(the roots searched, whether heavy roots apply)``, or None when this is no tree search to judge."""
    family = _FAMILY.get(os.path.basename(cmd.words[0]))
    if family == "find":
        roots, limited = _find_roots(cmd.words)
        return None if limited else (roots or ["."], False)
    if family is None:
        return None
    found = _grep_roots(cmd, family)
    return None if found is None else (found, True)


def refusal(cmd: Simple, home: str, heavy: Sequence[str]) -> str | None:
    """Why this simple command searches too wide a tree, or None."""
    judged = _roots(cmd)
    if judged is None:
        return None
    roots, heavy_applies = judged
    for root in roots:
        why = _wide(resolve_dir(root, cmd.cwd, home), home, heavy if heavy_applies else ())
        if why is not None:
            return (f"`{' '.join(cmd.words)[:160]}` searches {why}: one such search ran 28 minutes on 2026-11-26 and "
                    f"starved the jobs sharing the host. Instead, {ALTERNATIVE}. A deliberate exception: a line "
                    f"`{OVERRIDE_KEY} <reason>` in the Bash call's description (logged).")
    return None


# How a grep reads its words, for the env-file read guard (agent_bash_guards_secrets_forms; hstack#6139 #6211).
# The one thing this reader allows that a strict reading refuses: a -e / --regexp value that spells an env file is
# the pattern, never a file (`grep -rn -e '.env' scripts/` reads scripts/). Every other option value is checked as
# a possible file (-f .env, --exclude-from=.env, a --label value). Greps disagree on options: GNU, BSD and ugrep
# give -J, -M, -O, -X and some long options different arities, BSD takes -C and --context values only attached,
# GNU stops reading options at the first operand under POSIXLY_CORRECT, and `--binary` is a flag that prefixes
# `--binary-files`. So the reader trusts only what every grep agrees on, and once it is unsure, it exempts nothing:
# - only an EXACT long name it lists is known; a prefix or an unlisted word is unknown (it may take a value, so its
#   attached value, or else the next word, is checked as a file: `grep --exclude-fr=.env TOKEN scripts/`);
# - an unknown option, or a value taken from the NEXT word (it may have taken the pattern or the `--`), makes the
#   reader unsure: no later -e value is exempt and no operand is skipped as the pattern;
# - after the first operand no -e value is exempt either (it may be a file: `POSIXLY_CORRECT=1 grep TOKEN -e .env`).
# A wrong reading therefore only refuses more (`grep --context TOKEN .env`, `grep -e T --binary -- -e .env`).

GREP_FAMILY = frozenset({"grep", "egrep", "fgrep", "zgrep"})
# Short options taking a value in GNU, BSD and ugrep: the rest of the word, or the next word.
_VALUE_SHORT = frozenset("ABCDdefm")
# Short options taking none in GNU, BSD and ugrep, and a context count such as ``-5``.
_FLAG_SHORT = frozenset("EFGHILPRSTUVZabchilnopqrsuvwxyz0123456789")
# Long options taking a value, by their exact names.
_VALUE_LONG = frozenset({"--after-context", "--before-context", "--binary-files", "--context", "--devices",
                         "--directories", "--exclude", "--exclude-dir", "--exclude-from", "--file",
                         "--group-separator", "--include", "--include-dir", "--label", "--max-count", "--regexp"})
# Long options taking none (``--color`` takes its value only after ``=``), by their exact names.
_FLAG_LONG = frozenset({"--basic-regexp", "--binary", "--byte-offset", "--color", "--colour", "--count",
                        "--dereference-recursive", "--extended-regexp", "--files-with-matches",
                        "--files-without-match", "--fixed-strings", "--ignore-case", "--invert-match",
                        "--line-buffered", "--line-number", "--line-regexp", "--no-filename", "--no-messages",
                        "--null", "--only-matching", "--quiet", "--recursive", "--silent", "--text",
                        "--with-filename", "--word-regexp"})
_KINDS = {"e": "pattern", "f": "patterns", "--regexp": "pattern", "--file": "patterns"}


def _long(word: str, following: str) -> tuple[str, str, int]:
    """``(kind, value, words used)`` of a long option: a listed value option, a listed flag, or unknown."""
    name, equals, value = word.partition("=")
    if name in _FLAG_LONG:
        return "flag", "", 1
    if name not in _VALUE_LONG:
        return "unknown", value if equals else following, 1  # its value, attached or next, may be a file
    kind = _KINDS.get(name, "value")
    return (kind, value, 1) if equals else (kind, following, 2)


def _short(word: str, following: str) -> tuple[str, str, int]:
    """``(kind, value, words used)`` of a cluster of short options; unknown at a letter not every grep agrees on."""
    letters = word[1:]
    for index, letter in enumerate(letters):
        if letter in _VALUE_SHORT:
            rest = letters[index + 1:]
            kind = _KINDS.get(letter, "value")
            return (kind, rest, 1) if rest else (kind, following, 2)
        if letter not in _FLAG_SHORT:
            return "unknown", letters[index + 1:] or following, 1  # its value, attached or next, may be a file
    return "flag", "", 1


def _word(word: str, following: str) -> tuple[str, str, int]:
    if not word.startswith("-") or word == "-":
        return "operand", word, 1
    return _long(word, following) if word.startswith("--") else _short(word, following)


def grep_reads_env_file(args: Sequence[str], env_file: Callable[[str], bool]) -> bool:
    """Whether a grep may read an env file: a file operand or an option value that names one. A -e value is exempt
    only while the reader is sure it is a pattern (see above), and only when the grep names an operand to read: with
    none, ``grep -r -e .env`` searches the working directory, its env files included."""
    operands: list[str] = []
    checked: list[str] = []
    exempted: list[str] = []
    given, unsure, index = False, False, 0
    while index < len(args):
        if args[index] == "--":
            operands.extend(args[index + 1:])
            break
        kind, value, used = _word(args[index], args[index + 1] if index + 1 < len(args) else "")
        if kind == "operand":
            operands.append(value)
        elif kind == "unknown":
            unsure = True
            checked.append(value)
        elif kind != "flag":
            exempt = kind == "pattern" and not operands and not unsure
            (exempted if exempt else checked).append(value)
            given = given or kind in ("pattern", "patterns")
            unsure = unsure or (kind == "value" and used == 2)
        index += used
    read = checked + (operands if given or unsure else operands[1:]) + ([] if operands else exempted)
    return any(env_file(word) for word in read)
