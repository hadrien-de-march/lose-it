"""The words the secret-store guard (``agent_bash_guards_store``) knows as a read of the host's secret store.

One command's words in, a yes or no out: a Keychain command that shows a value (:func:`keychain_read`), a command that
opens the folder of secret files (:func:`folder_read`), interpreter code that names either (:func:`code_read`). The
folder is ``$HSTACK_SECRETS_DIR``, else ``~/.config/hstack/secrets``: what ``hstack secret run`` reads on Linux.

An unknown command that names the folder counts as a reader: ``_NAMES_ONLY`` lists those that show names only.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import cache
from itertools import dropwhile

import agent_bash_guards_secrets_forms as FORMS
from agent_bash_guards_search import GREP_FAMILY, grep_parts, grep_reads_env_file, pattern_given
from agent_bash_guards_shell import SUBSTITUTED_WORD, resolve_dir

FOLDER_ENV, DEFAULT_FOLDER = "HSTACK_SECRETS_DIR", "~/.config/hstack/secrets"
_LONGEST_PATH = 4096
_FIND_ITEM = ("find-generic-password", "find-internet-password")
_DUMP = "dump-keychain"
# The options of the two find commands whose value is the rest of the word, so ``-swork`` holds no ``-w``.
_VALUE_LETTERS = frozenset("aCcDdGjlPprst")
_COMPUTED = ("$", "`", SUBSTITUTED_WORD)
# The same reads inside code, or in a text that cannot be split into words.
READ_TEXT = re.compile(r"find-(?:generic|internet)-password\b[\s\S]*?(?<![\w-])-h?[gw]+\b"
                       r"|dump-keychain\b[\s\S]*?(?<![\w-])-[air]*d")
_FOLDER_TEXT = re.compile(rf"\.config\W+hstack\W+secrets(?![\w-])|{FOLDER_ENV}")
_FOLDER_VARIABLE = re.compile(rf"\$(?:{FOLDER_ENV}(?!\w)|\{{{FOLDER_ENV}(?!\w))\S*")
# The default folder under any home: another user's, a container's, that of a host reached over ssh.
_ANY_HOME = re.compile(r"(?:\S*/)?\.config/hstack/secrets(?:/|$)")
_BRACES = re.compile(r"\{[^{}]*,[^{}]*\}")
_WILDCARD = re.compile(r"[*?[]")
# Commands that show names, sizes or modes, or only change the folder: none prints what a file holds.
_NAMES_ONLY = frozenset({
    "ls", "stat", "test", "[", "[[", "echo", "printf", "mkdir", "rmdir", "rm", "unlink", "chmod", "chown", "chgrp",
    "touch", "cd", "pushd", "du", "basename", "dirname", "realpath", "readlink", "tree", "export", "local", "declare",
    "typeset", "readonly", "for", "select", "case", "man", "true", ":"})
_SEARCHERS = GREP_FAMILY | {"rg", "ag"}
# Commands for which the words of a Keychain read are text to print, to search or to record.
TEXT_ONLY = _SEARCHERS | {"echo", "printf", "git", "gh", "man", "sed"}
_PATTERN_FIRST = frozenset({"awk", "gawk", "mawk", "sed", "jq", "yq"})
_FIND_RUNS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
CODE = re.compile(r"python[\d.]*|perl|ruby|node|deno|bun|php|osascript|lua|[gm]?awk")
_CODE_OPTION = re.compile(r"-[A-Za-z]*[ceEpr]|--eval|--print")
_COUNTS = re.compile(r"-[clmwL]+")  # the options of ``wc``, which else read as files of the directory
_TREE_READERS = frozenset({"rg", "ag", "tar", "zip", "rsync", "ditto"})
_WITH_RECURSION = GREP_FAMILY | {"cp", "scp"}
_RECURSIVE = re.compile(r"-[A-Za-z]*[rRa][A-Za-z]*|--recursive|--archive|--dereference-recursive")


@dataclass(frozen=True)
class Store:
    """Where the store's folder is, and the directory a path is read from."""

    cwd: str
    home: str
    folders: tuple[str, ...]

    def holds(self, word: str, above: bool = False) -> bool:
        """Whether ``word`` is a path to the folder or into it; with ``above``, also one to a parent of a folder that
        exists. Links on the disk are followed. A word with a space outside the home's own name is a sentence: no item
        of the store has one."""
        if not word or len(word) > _LONGEST_PATH or re.search(r"[\s\0]", word.replace(self.home, "")):
            return False
        if _FOLDER_VARIABLE.fullmatch(word) or _ANY_HOME.match(os.path.normpath(word)):
            return True
        path = resolve_dir(_BRACES.sub("*", word), self.cwd, self.home)
        return any(_inside(found, folder) or (above and _inside(folder, found) and os.path.isdir(folder))
                   for found in {path, _real(path)} for folder in self.folders)

    def reads(self, word: str, above: bool = False) -> bool:
        """``holds`` for a word or a path inside it: ``-Xpath``, ``if=path``, ``@path``, ``host:path``, ``a:b``."""
        attached = word[2:] if re.match(r"-[A-Za-z]", word) else ""
        return any(self.holds(part, above) for part in {word, attached, *re.split(r"[=:@,]", word)})

    def in_text(self, text: str) -> bool:
        """Whether ``text`` (code, or a command that cannot be read) names the folder or spells a Keychain read."""
        return bool(_FOLDER_TEXT.search(text) or READ_TEXT.search(text)) or any(f in text for f in self.folders)


_exists = cache(os.path.exists)  # under macOS's ``/home`` each lookup asks the automounter: about 0.1 s


@cache
def _real(path: str) -> str:
    """``path`` without the links of its deepest part that exists: the file named may be missing, or a wildcard."""
    found = path
    while found and not _exists(found):
        found = os.path.dirname(found)
    if not found:
        return path
    return os.path.normpath(os.path.join(os.path.realpath(found), path[len(found):].lstrip("/")))


def _inside(path: str, folder: str) -> bool:
    """Whether ``path`` (its wildcards read as such) is ``folder`` or below it, whatever the case of the letters."""
    parts, wanted = path.lower().rstrip("/").split("/"), folder.lower().rstrip("/").split("/")
    return len(parts) >= len(wanted) and all(
        p == w or (_WILDCARD.search(p) is not None and fnmatchcase(w, p)) for p, w in zip(parts, wanted))


def store_of(cwd: str, home: str, configured: str | None) -> Store:
    """The store as the launcher finds it, seen from ``cwd``; ``configured`` is ``$HSTACK_SECRETS_DIR``, which the
    launcher refuses when it is relative. The default folder counts beside it."""
    named = [resolve_dir(DEFAULT_FOLDER, "/", home)]
    if configured and configured.startswith(("/", "~")):
        named.append(resolve_dir(configured, "/", home))
    return Store(cwd, home, tuple(dict.fromkeys([*named, *map(os.path.realpath, named)])))


def _shows_value(option: str) -> bool:
    """Whether an option word of a find command holds ``-w`` or ``-g``, alone or joined with others; a letter the
    text does not show counts as one."""
    if not option.startswith("-"):
        return False
    for letter in option[1:]:
        if letter in "gw$`/":
            return True
        if letter in _VALUE_LETTERS:
            return False
    return False


def _reads_item(command: str, options: Sequence[str]) -> bool:
    if command == _DUMP:
        return any(re.match(r"-[air]*d", option) for option in options)
    return any(map(_shows_value, options))


def keychain_read(words: Sequence[str]) -> bool:
    """Whether these words run a Keychain read that shows a value. The sub-command counts wherever it stands, so no
    wrapper has to be known; after ``security`` a shortened or a computed one counts too."""
    for position, word in enumerate(words):
        rest = words[position + 1:]
        if word in (*_FIND_ITEM, _DUMP) and _reads_item(word, rest):
            return True
        if os.path.basename(word) == "security":
            command = next((w for w in rest if not w.startswith("-")), "")
            full = next((name for name in (*_FIND_ITEM, _DUMP) if command and name.startswith(command)), "")
            computed = any(mark in command for mark in _COMPUTED)
            if (full or computed) and _reads_item(full, rest):
                return True
    return False


def shows_names_only(name: str, args: Sequence[str]) -> bool:
    """Whether the command ``name`` prints no content of a file it is given."""
    if name == "find":
        return not _FIND_RUNS.intersection(args)
    if name == "install":
        return "-d" in args
    if name == "git":
        return not {"--no-index", "hash-object"}.intersection(args)
    return name in _NAMES_ONLY


def names_folder(words: Sequence[str], store: Store) -> bool:
    """Whether a command names the folder, a search's pattern aside: what it lists may be paths into the folder."""
    return FORMS.name_of(words) not in _SEARCHERS and any(map(store.reads, words))


def folder_read(name: str, args: Sequence[str], store: Store) -> bool:
    """Whether the command ``name`` reads the folder through one of its operands. The pattern of a search and the
    program of ``sed`` are text, not files."""
    if shows_names_only(name, args):
        return False
    above = name in _TREE_READERS or (name in _WITH_RECURSION and any(map(_RECURSIVE.fullmatch, args)))

    def reads(word: str) -> bool:
        return store.reads(word, above)

    if name in GREP_FAMILY:
        return grep_reads_env_file(args, reads)
    files = list(dropwhile(_COUNTS.fullmatch, args) if name == "wc" else args)
    if name in _SEARCHERS:
        options, operands = grep_parts([name, *args], name)
        files = operands if "--files" in options or pattern_given(options) else operands[1:]
        files += [value for option, value in zip(args, args[1:]) if option in ("-f", "--file")]  # a pattern file
        files += [option for option in args if option.startswith(("-f", "--file="))]
    elif name in _PATTERN_FIRST and not any(a.startswith(("-e", "-f", "--expression", "--file")) for a in args):
        files = [a for a in args if not a.startswith("-")][1:]
    return any(map(reads, files))


def code_read(name: str, args: Sequence[str], store: Store) -> bool:
    """Whether the code an interpreter is given on its command line names the store."""
    if not CODE.fullmatch(name):
        return False
    if name.endswith("awk"):
        return any(map(store.in_text, args))
    return any(_CODE_OPTION.match(option) and (store.in_text(option) or store.in_text(code))
               for option, code in zip(args, [*args[1:], ""]))
