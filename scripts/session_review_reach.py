"""What a change reaches outside its own files: the functions its lines call, and the tests to run beside its review.

A reviewer who sees a call but not the function behind it grades a real defect too low, so the brief holds those bodies.
They are a best effort, read by patterns and not by a parser: a body that is missing or cut short is never an error, and
every called name whose body is not shown is listed.
A reviewer who runs nothing misses what one test run shows, so where tests come before the merge a session verdict counts
only beside a green server run of ``tests_to_run``: the session starts it and the review job looks for it, both from
the list computed here.
Read from git objects only. Python 3.8 and the standard library only: the review job runs this file too.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from session_review_git import Change, Left, Neutral, PinnedDiff, blob, neutral_repo, text_files
from session_review_policy import matches

HELPERS_BYTES, HELPER_BYTES = 80_000, 8_000
DEFINITIONS_SHOWN, NAMES_ASKED = 3, 400
#: A word that more test files hold than this chooses none; and the most files one server run is asked for.
COMMON, MOST_TESTS = 60, 200
SHELL = (".sh", ".bash", ".zsh")
IMPORTS = "import of "
_CALL = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)\(")
_WORD = re.compile(r"(?<![A-Za-z0-9_$.{/-])([A-Za-z_][A-Za-z0-9_]*)(?![A-Za-z0-9_=./(-])")
#: Methods of the built-in types: a call says nothing about a repository function of the same name. A fixed list, since
#: the brief may not depend on the Python that writes it.
_BUILT_IN = frozenset((
    "add append clear copy count decode encode endswith extend find format get index insert items join keys lower "
    "lstrip pop read remove replace rstrip setdefault sort split splitlines startswith strip update upper values write"
).split())
#: Searched by its plain first word, many times faster than from every line's start; ``_OPENS`` then looks back.
_PYTHON_DEFINES, _OPENS = re.compile(rb"def[ \t]+(\w+)[ \t]*\("), re.compile(rb"[ \t]*(?:async[ \t]+)?")
_SHELL_DEFINES = re.compile(rb"^[ \t]*(?:function[ \t]+)?(\w+)[ \t]*\(\)[ \t]*(?:[{(]|$)", re.MULTILINE)
#: What can hold or hide a line end in Python: a comment, a string, a joined line, a bracket. Read here rather than with
#: ``tokenize``, whose answer depends on the Python that runs it.
_PYTHON_PARTS = re.compile(
    r"""#[^\n]*|\"{3}(?:\\.|[^\\])*?\"{3}|'{3}(?:\\.|[^\\])*?'{3}|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'"""
    r"""|\\\r?\n|[()\[\]{}]|\n""", re.DOTALL)


def _called(change: Change) -> Iterator[str]:
    pattern = _CALL if change.path.endswith(".py") else _WORD
    for line in change.diff.split("\n"):
        if line.startswith("+") and not line.startswith("+++") and not line[1:].lstrip().startswith("#"):
            yield from pattern.findall(line[1:])


def _python_end(lines: list[str], number: int, indent: int) -> int:
    """How many lines come before the statement that follows the function on line *number*.

    A line inside a string or a bracket ends nothing, whatever its indentation.
    """
    depth, at = 0, number - 1
    for part in _PYTHON_PARTS.finditer("\n".join(lines[number - 1:])):
        text = part[0]
        depth = depth + 1 if text in "([{" else max(depth - 1, 0) if text in ")]}" else depth
        at += text.count("\n")
        if text == "\n" and not depth:
            after = lines[at].lstrip()
            if after and not after.startswith("#") and len(lines[at]) - len(after) <= indent:
                return at
    return len(lines)


def body_at(lines: list[str], number: int) -> str:
    """The function that starts on line *number* (from 1), to the end of its block."""
    first = lines[number - 1]
    indent = len(first) - len(first.lstrip())
    if re.match(r"\s*(?:async\s+)?def\s", first):
        return "\n".join(lines[number - 1:_python_end(lines, number, indent)]).rstrip()
    opened = first.count("{")  # a shell function on one line closes every brace it opens, ``${x}`` included
    if opened and opened == first.count("}"):
        return first.rstrip()
    closing = f"{first[:indent]}{')' if first.rstrip().endswith('(') else '}'}"
    end = number
    while end < len(lines):
        end += 1
        if lines[end - 1].rstrip() == closing:
            break
    return "\n".join(lines[number - 1:end]).rstrip()


_FROM = re.compile(r"(?<!\w)from[ \t]+(\.*[\w.]*)[ \t]+import[ \t]+(\((?:[^)#]|#[^\n]*\n)*\)|(?:[^\n#\\;]|\\\r?\n)+)")
_IMPORT = re.compile(r"(?:^|[:;])[ \t]*import[ \t]+((?:[^\n#\\;]|\\\r?\n)+)", re.MULTILINE)
_IMPORTED = re.compile(r"([A-Za-z_][\w.]*)(?:\s+as\s+(\w+))?")


def _module_path(path: str, module: str) -> str:
    """The path, without its extension, of the module that a file at *path* imports as *module*."""
    name = module.lstrip(".")
    folder, up = posixpath.dirname(path), len(module) - len(name)
    for _level in range(up - 1):
        folder = posixpath.dirname(folder)
    return posixpath.join(folder if up else "", name.replace(".", "/")).rstrip("/")


def _attributes(text: str, word: str) -> Iterator[str]:
    yield from re.findall(rf"(?<![\w.]){re.escape(word)}\.([A-Za-z_]\w*)", text)


def imported(path: str, text: str) -> Iterator[tuple[str, str, str]]:
    """What a Python file takes from other modules: the module's path, the name there, and the name used here."""
    for module, names in _FROM.findall(text):
        source = _module_path(path, module)
        for name, alias in _IMPORTED.findall(re.sub(r"#[^\n]*", "", names)):
            yield source, name, alias or name
            for attribute in _attributes(text, alias or name):  # the name may be a module itself
                yield posixpath.join(source, name), attribute, attribute
    for names in _IMPORT.findall(text):
        for name, alias in _IMPORTED.findall(names):
            for attribute in _attributes(text, alias or name):
                yield _module_path(path, name), attribute, attribute


def _modules_beside(files: Mapping[str, str], added: Mapping[str, None]) -> set[str]:
    """The files in the folder of a changed file that it imports by a bare name and whose names an added line calls."""
    found = set()
    for path, text in files.items():
        folder = posixpath.dirname(path)
        for module, _name, here in imported(path, text):
            if here in added and posixpath.dirname(module) in ("", folder):
                found.add(posixpath.join(folder, posixpath.basename(module)) + ".py")
    return found


def _defined(name: str) -> re.Pattern[bytes]:
    """Where a module defines a function or a constant of this name, at its top level."""
    word = re.escape(name.encode("utf-8"))
    return re.compile(rb"^(?:(?:async[ \t]+)?def[ \t]+" + word + rb"[ \t]*\(|" + word + rb"[ \t]*(?::[^=\n]+)?=(?!=))",
                      re.MULTILINE)


class Imported:
    """The functions and constants that the changed Python files import, resolved through the import itself.

    Names on added lines come first. A name of a module that is not in the repository is no gap and is not listed.
    """

    def __init__(self, files: Mapping[str, str], added: Mapping[str, None], left: Left) -> None:
        every = dict.fromkeys(item for path, text in files.items() for item in imported(path, text))
        ranked = [*(item for item in every if item[2] in added), *(item for item in every if item[2] not in added)]
        self.first = {item[:2] for item in ranked if item[2] in added}
        self.used = {item[:2]: item[2] for item in reversed(ranked)}
        asked = list(dict.fromkeys(item[:2] for item in ranked))
        left.add("calls over", *(name for _module, name in asked[NAMES_ASKED:]))
        self.asked = asked[:NAMES_ASKED]
        self.modules: dict[str, list[tuple[str, str]]] = {}
        for item in self.asked:
            self.modules.setdefault(posixpath.basename(item[0]), []).append(item)
        self.bodies: dict[tuple[str, str], tuple[str, str]] = {}

    def look(self, path: str, content: bytes) -> None:
        """Note what the module at *path* defines of the names asked of it."""
        module = path[:-len("/__init__.py")] if path.endswith("/__init__.py") else path[:-len(".py")]
        lines: list[str] = []
        for item in self.modules.get(posixpath.basename(module), ()):
            hit = _defined(item[1]).search(content) if f"/{module}".endswith(f"/{item[0]}") else None
            if hit is None or item in self.bodies:
                continue
            lines = lines or content.decode("utf-8", "backslashreplace").split("\n")
            number = content.count(b"\n", 0, hit.start()) + 1
            body = "\n".join(lines[number - 1:_python_end(lines, number, 0)]).rstrip()
            self.bodies[item] = (body, f"{path}:{number}")

    def shown(self, first: bool) -> list[tuple[str, str, str]]:
        """Name, body and place of what was found, on added lines or on the others."""
        return [(item[1], *self.bodies[item]) for item in self.asked
                if item in self.bodies and (item in self.first) == first]


class Helpers:
    """The bodies of the repository's functions that added lines call and the diff does not show.

    A name that a changed file imports is read from the module it names, also when an unchanged line of that file
    uses it. Any other name is looked for everywhere; one defined more than ``DEFINITIONS_SHOWN`` different ways is
    not guessed at. A module beside a changed file is also shown whole while there is room, smallest first.
    """

    def __init__(self, diff: PinnedDiff, left: Left, files: Mapping[str, str]) -> None:
        # every change, copies too: what a line calls depends on the extension, and only one copy may have a known one
        code = [change for change in diff.changes if change.path.endswith((".py", *SHELL))]
        every = dict.fromkeys(name for change in code for name in _called(change))
        names = [name for name in every if len(name) > 2 and name not in _BUILT_IN]
        self.shown, self.left = {change.path for change in diff.changes}, left
        left.add("no calls", *sorted(self.shown - {change.path for change in code}))
        left.add("call skipped", *(name for name in every if len(name) <= 2 or name in _BUILT_IN))
        left.add("calls over", *names[NAMES_ASKED:])
        self.found: dict[str, dict[str, str]] = {name: {} for name in names[:NAMES_ASKED]}
        self.imported = Imported(files, every, left)
        self.beside = _modules_beside(files, every) - self.shown
        self.modules: dict[str, str] = {}

    def look(self, paths: tuple[str, ...], content: bytes) -> None:
        """Note the definitions in one file, under the first of its paths that is not changed."""
        for one in self.beside.intersection(paths):
            self.modules[one] = content.decode("utf-8", "backslashreplace").rstrip()
        path = next((one for one in paths if one not in self.shown and one.endswith((".py", *SHELL))), "")
        if path.endswith(".py"):
            self.imported.look(path, content)
        lines: list[str] = []
        defines = _PYTHON_DEFINES if path.endswith(".py") else _SHELL_DEFINES
        for hit in defines.finditer(content) if path else ():
            bodies = self.found.get(hit[1].decode("utf-8", "replace"))
            if bodies is None or len(bodies) > DEFINITIONS_SHOWN:
                continue
            opens = content.rfind(b"\n", 0, hit.start()) + 1
            if path.endswith(".py") and not _OPENS.fullmatch(content, opens, hit.start()):
                continue  # not at the start of its line
            lines = lines or content.decode("utf-8", "backslashreplace").split("\n")
            number = content.count(b"\n", 0, hit.start()) + 1
            bodies.setdefault(body_at(lines, number), f"{path}:{number}")

    def text(self, spare: int = 0) -> str:
        """The bodies: imports on added lines, the names looked for everywhere, the other imports.

        An import may also take the *spare* bytes, which are the room of the uses: a function that a changed file calls
        tells a reviewer more than one more place where a changed name is used.
        """
        parts: list[str] = []
        size, seen = 0, set()
        for name, body, place, limit in self._ranked(HELPERS_BYTES + spare):
            part = f"--- {name}, {place}\n{body}\n\n"
            weight = len(part.encode("utf-8"))
            if part in seen:
                continue
            seen.add(part)
            if weight > HELPER_BYTES or size + weight > limit:
                self.left.add("body", f"{name}: {place}, {weight} bytes")
                continue
            size += weight
            parts.append(part)
        return "".join([*parts, *self._whole_modules(HELPERS_BYTES - size)]) or "none\n"

    def _whole_modules(self, room: int) -> Iterator[str]:
        """The modules beside the changed files that fit the room the bodies left, smallest first."""
        parts = [(path, f"--- module {path}, whole\n{text}\n\n") for path, text in self.modules.items()]
        for size, path, part in sorted((len(part.encode("utf-8")), path, part) for path, part in parts):
            if size > room:
                self.left.add("module", f"{path}: {size} bytes")
                continue
            room -= size
            yield part

    def _ranked(self, most: int) -> Iterator[tuple[str, str, str, int]]:
        for one in self.imported.shown(first=True):
            yield (*one, most)
        known = {self.imported.used[item] for item in self.imported.bodies}
        for name, bodies in self.found.items():
            if name in known:
                continue
            if not bodies or len(bodies) > DEFINITIONS_SHOWN:
                self.left.add("many ways" if bodies else "undefined", name)
                continue
            for body, place in bodies.items():
                yield name, body, place, HELPERS_BYTES
        for one in self.imported.shown(first=False):
            yield (*one, most)


#: Every other file that its name calls a test: Python, shell, JavaScript and TypeScript, Swift.
_OTHER_TEST = re.compile(
    r"test_.*\.(?:py|sh)|.*_test\.(?:py|sh)|.*[._-](?:test|spec)\.[cm]?[jt]sx?|.*Tests?\.swift", re.DOTALL)
#: A repository with this file has its named tests run from its shard table, which holds the top ``tests`` folder only.
#: Any other hands the files to pytest where they lie.
SHARD_TABLE = "scripts/deploy_candidate_files.py"


def _is_test(path: str) -> bool:
    name = posixpath.basename(path)
    return "tests" in path.split("/")[:-1] and name.startswith("test_") and name.endswith(".py")


def _changed_tests(repo: Neutral, diff: PinnedDiff) -> tuple[set[str], tuple[str, ...]]:
    """The changed tests that the server's command runs, and those it does not: their owner runs these.

    Only a ``test_*.py`` is asked for outside a ``tests`` folder: a script named ``*_test.py`` may hold no test, and a
    run without one ends red.
    """
    anywhere = blob(repo, diff.base, SHARD_TABLE) is None
    asked, others = set(), []
    for path in (change.path for change in diff.changes if change.status != "D"):
        name = posixpath.basename(path)
        if name.startswith("test_") and name.endswith(".py") and (anywhere or path.startswith("tests/")):
            asked.add(path)
        elif _OTHER_TEST.fullmatch(name):
            others.append(path)
    return asked, tuple(sorted(others))


def _words(path: str) -> tuple[str, tuple[str, ...]]:
    """The word a test names a file by, and what is asked when that word is common: its folder with it, if any, and,
    for Python, ``IMPORTS`` with the path: an import of it in any spelling."""
    folder, name = posixpath.split(path[:-3] if path.endswith(".j2") else path)
    word, above = name[:-3] if name.endswith(".py") else name, posixpath.basename(folder)
    longer = (f"{above}/{name}", *([f"{above}.{word}"] if word != name else [])) if above else (word,)
    if word == "__init__" and above:  # a package is imported by the name of its folder
        word = above
    return word, (*longer, IMPORTS + path) if word != name and above else longer


def _import_of(path: str) -> re.Pattern[bytes]:
    """Every way a Python file can import the module at *path*, or load it by its file name."""
    folder, name = posixpath.split(path[:-3] if path.endswith(".j2") else path)
    package = name == "__init__.py"
    word = posixpath.basename(folder) if package else name[:-3]
    above = posixpath.basename(posixpath.dirname(folder) if package else folder)
    module, parent = re.escape(word.encode("utf-8")), re.escape(above.encode("utf-8"))
    below = rb"(?:\.[\w.]+)?" if package else rb""  # an import of anything in a package runs the package's own file
    ways = [rb"(?<!\w)from[ \t]+(?:[\w.]*(?<!\w)" + parent + rb"|\.+[\w.]*)[ \t]+import[ \t]+"
            rb"(?:\((?:[^)#]|#[^\n]*\n)*?|(?:[^\n#\\]|\\\r?\n)*?)(?<!\w)" + module + rb"(?!\w)",
            rb"(?<!\w)from[ \t]+[\w.]*(?<!\w)" + module + below + rb"[ \t]+import(?!\w)",
            rb"(?:^|[:;])[ \t]*import[ \t]+(?:[^\n#\\;]|\\\r?\n)*?(?<!\w)" + module + below + rb"(?![\w.])",
            rb"import_module\(\s*[\"']" + module + rb"[\"']", rb"[\"']" + module + rb"\.py[\"']"]
    return re.compile(b"|".join(ways), re.MULTILINE)


def _asked(word: str) -> tuple[str, bytes, re.Pattern[bytes]]:
    """The word, a plain text that every hit holds (searched first: it is much faster), and the search itself."""
    if word.startswith(IMPORTS):
        return word, _words(word[len(IMPORTS):])[0].encode("utf-8"), _import_of(word[len(IMPORTS):])
    raw = word.encode("utf-8")
    return word, raw, re.compile(rb"(?<!\w)" + re.escape(raw) + rb"(?!\w)")


def _holders(repo: Neutral, commit: str, words: set[str]) -> dict[str, set[str]]:
    """The test files that hold each word, whole, anywhere in their text."""
    found: dict[str, set[str]] = {word: set() for word in words}
    asked = [_asked(word) for word in sorted(words)]
    for paths, content in text_files(repo, commit, _is_test, None) if words else ():
        for word, raw, whole in asked:
            if raw in content and whole.search(content):
                found[word].update(paths)
    return found


def tests_naming(repo: Neutral, commit: str, paths: Iterable[str]) -> tuple[dict[str, set[str]], set[str]]:
    """For each path, the test files at *commit* whose text holds its name, by the rule of ``choose_tests``; and the
    paths whose name more than ``COMMON`` test files hold."""
    words = {path: _words(path) for path in paths}
    found = _holders(repo, commit, {word for name, longer in words.values() for word in (name, *longer)})
    common = {path for path, (name, _longer) in words.items() if len(found[name]) > COMMON}
    return {path: set().union(*(found[word] for word in (longer if path in common else (name,))))
            for path, (name, longer) in words.items()}, common


@dataclass(frozen=True)
class ChosenTests:
    """The test files to run, sorted; and for INDEX.txt, the common words, the files that are not asked for and the
    changed tests that no server run covers."""

    files: tuple[str, ...]
    common: tuple[str, ...]
    left_out: tuple[str, ...]
    not_run: tuple[str, ...] = ()


def always_asked(diff: PinnedDiff, always: tuple[str, ...]) -> tuple[str, ...]:
    """The tests of ``always_tests`` that a test run of this change holds: all, or none when it changes pages (``.md``) alone."""
    return always if any(not change.path.endswith(".md") for change in diff.changes) else ()


def choose_tests(source: Path, diff: PinnedDiff, loads: tuple[str, ...] = (),
                 always: tuple[str, ...] = ()) -> ChosenTests:
    """The test files at the head that this change touches, or whose text holds the name of a file it changes.

    The name is the module's for Python, the file's otherwise, as a whole word anywhere: how a test writes an import, a
    path or a comment is not read, since a test too many costs seconds and a missing one hides a defect. A word that
    more than ``COMMON`` test files hold chooses none: the folder and the name together do (``pkg/tool.py``,
    ``pkg.tool``), and so does every import of the module (``from pkg import tool``, ``import tool``). Over
    ``MOST_TESTS`` files, every changed test and then the first by path are kept. A changed test that the server's
    command does not run is never asked for and always named. *loads* are the patterns of the tests that a server run
    can load (``review.session.named_tests``; none: all). Another test is listed as left out, since no run of it can be
    green; one that the change touches stays asked.
    *always* are the tests of the whole tree that every change needs, whatever it is named (``always_tests``): a new
    file with a power nobody listed is named by them only. A change of pages (``.md``) alone needs none of them. They
    come on top of the choice and change nothing that INDEX.txt tells.
    """
    with neutral_repo(source) as repo:
        found, common = tests_naming(repo, diff.head, [change.path for change in diff.changes])
        changed, not_run = _changed_tests(repo, diff)
    named = set().union(*found.values()) - changed - set(not_run)
    apart = {path for path in named if loads and not matches(path, loads)}
    chosen = [*sorted(changed), *sorted(named - apart)]
    most = max(MOST_TESTS, len(changed))
    return ChosenTests(tuple(sorted({*chosen[:most], *always_asked(diff, always)})),
                       tuple(sorted({_words(path)[0] for path in common})),
                       (*chosen[most:], *sorted(apart)), not_run)


def tests_to_run(source: Path, diff: PinnedDiff, loads: tuple[str, ...] = (),
                 always: tuple[str, ...] = ()) -> tuple[str, ...]:
    """The files of ``choose_tests``: sorted, maybe none. A brief holds the whole answer as ``Material.tests``."""
    return choose_tests(source, diff, loads, always).files
