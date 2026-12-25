"""What a Dockerfile installs outside the manifests.

``pip install <names>`` is resolved and looked up like a requirements file. ``pip install -r <file>`` is checked under
that file's own name, or named unresolved when this check does not read it (``docker_files.py``). The base image, the
system packages and global npm tools are named as not covered: no lookup here answers for them.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from itertools import dropwhile

from .docker_files import BuildFiles, requirement_files
from .model import Inventory
from .python import Wanted, keep_public

_VALUE_OPTIONS = frozenset({"-r", "--requirement", "-c", "--constraint", "-e", "--editable", "-t", "--target",
                            "--prefix", "--root", "--python", "--platform", "--timeout", "--retries"})
_INDEX_OPTIONS = ("-i", "-f", "--index-url", "--extra-index-url", "--find-links")
#: Also behind a path or an opening quote (``/venv/bin/pip``, ``sh -c "pip ..."``), and with options before the verb.
_PIP = re.compile(r"""(?:^|[\s"'/])pip[\d.]*(?:\s+-\S+)* install\s+(.*)""")
#: ``sh -c <text>``: also behind a path, another command (``sudo``) or a bracket, with options before ``-c``, and with
#: the ``$`` of a ``$'...'`` text, which is no part of what the shell runs.
_SHELL = re.compile(
    r"""([^'"\\]*?(?:^|[\s(/]))(?:ba|da)?sh(?:\s+[-+][\w-]+(?:\s+\w+)?)*?\s+-\w*c\s+(?:\$(?=['"]))?(.+)""",
    re.IGNORECASE)
#: The Dockerfile instructions that run a command, and the words a shell command may stand behind.
_INSTRUCTIONS = frozenset({"RUN", "CMD", "ENTRYPOINT"})
_OPENERS = frozenset({"{", "(", "!", "if", "then", "else", "do"})
_NPM = re.compile(r"(?:^|\s)npm (?:install|i|add)\s+(.*)")
#: Text the shell reads as it stands: an operator or a space in it separates nothing.
_QUOTED = r"""'[^']*'|"(?:\\.|[^"\\])*"|\\."""
#: What parts two commands. The ``&`` of a redirection (``2>&1``, ``&>log``) parts nothing.
_BETWEEN = r"&&|\|\||[;|]|(?<![<>])&(?!>)"
_OPERATOR = re.compile(rf"({_QUOTED})|{_BETWEEN}")
_WORD = re.compile(rf"""(?:{_QUOTED}|[^\s'"\\()<>;&|])+""")


def read_dockerfile(manifest: str, text: str, files: BuildFiles) -> tuple[Inventory, list[Wanted]]:
    """The pip installs of one Dockerfile as a wanted set, and the rest by name."""
    found, wanted = Inventory(manifests=[manifest]), Wanted(manifest, "pip install", True)
    joined = re.sub(r"\\\n(?:\s*#.*\n)*", " ", re.sub(r"(?m)^\s*#.*\n", "", text))
    stages: set[str] = set()
    for line in joined.splitlines():
        image = re.match(r"\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", line, re.IGNORECASE)
        if image and image.group(1) not in stages:
            found.not_covered.append((manifest, f"base image {image.group(1)}"))
        if image:
            stages.add(image.group(2) or "")
        files.follow(line)
        _read_line(found, wanted, line, files)
    return found, [wanted] if wanted.lines else []


def _read_line(found: Inventory, wanted: Wanted, line: str, files: BuildFiles) -> None:
    _read_shell(found, wanted, _shell_text(line), files, files.workdir)


def _read_shell(found: Inventory, wanted: Wanted, text: str, files: BuildFiles, folder: str) -> None:
    """Take in the commands of a shell text. A quote it never closes is named when the text
    installs, also from behind an operator, where the install reads as a command of its own."""
    if _PIP.search(text):
        try:
            shlex.split(text)
        except ValueError as exc:
            _name_broken(found, wanted, exc)
    _read_commands(found, wanted, _split(text), files, folder)


def _name_broken(found: Inventory, wanted: Wanted, exc: ValueError) -> None:
    problem = (wanted.manifest, f"an install command cannot be split into words: {exc}")
    if problem not in found.unresolved:
        found.unresolved.append(problem)


def _read_commands(found: Inventory, wanted: Wanted, commands: list[str], files: BuildFiles, folder: str) -> None:
    """Take in the commands of one shell, which starts in ``folder``; a shell inside it keeps its own ``cd``."""
    for command in commands:
        folder = _entered(command, folder)
        try:
            script, rest = _inner_shell(" ".join(command.split()))
            references = _read_command(found, wanted, rest)
        except ValueError as exc:
            parts = re.split(_BETWEEN, command)
            if len(parts) > 1:  # text quoted for another program (``su app -c '...'``): read what each part states
                _read_commands(found, wanted, parts, files, folder)
            else:
                _name_broken(found, wanted, exc)
            continue
        if script:
            _read_shell(found, wanted, script, files, folder)
        problems = [files.problem(reference, folder) for reference in references]
        found.unresolved += [(wanted.manifest, problem) for problem in problems if problem]


def _entered(command: str, folder: str) -> str:
    """The folder after ``command``: another one only when it is a ``cd``, not when it quotes or prints one."""
    try:
        words = shlex.split(command)
    except ValueError:
        return folder
    if words and words[0].upper() in _INSTRUCTIONS:
        words = list(dropwhile(lambda word: word.startswith("--"), words[1:]))
    words = list(dropwhile(_OPENERS.__contains__, words))
    if words[:1] != ["cd"]:
        return folder
    return posixpath.join(folder, next((word for word in words[1:] if not word.startswith("-")), "~"))


def _shell_text(line: str) -> str:
    """One line as shell text. Docker runs a JSON array as one command, which is quoted here so that it stays one."""
    array = re.match(r"\s*RUN\s+(?:--\S+\s+)*(\[.*)", line, re.IGNORECASE)
    try:
        words = json.loads(array.group(1)) if array else None
    except ValueError:
        words = None
    if isinstance(words, list) and all(isinstance(word, str) for word in words):
        if len(words) < 3 or not re.fullmatch(r"-\w*c", words[1]):
            return shlex.join(words)
        return str(words[2])  # ``["sh", "-c", "<shell text>"]``
    return line


def _split(text: str) -> list[str]:
    """The commands of a shell text; a broken quote hides no operator after it."""
    commands, start = [], 0
    for piece in _OPERATOR.finditer(text):
        if piece.group(1) is None:
            commands.append(text[start:piece.start()])
            start = piece.end()
    return [*commands, text[start:]]


def _inner_shell(command: str) -> tuple[str, str]:
    """The text that a ``sh -c '<text>'`` command runs, and what else the command holds: its arguments and redirections.

    Raises ``ValueError`` on a broken quote around a pip install; without one there is nothing to look up.
    """
    shell = _SHELL.fullmatch(command)
    if shell is None:
        return "", command
    before, after = shell.groups()
    try:
        shlex.split(after)
    except ValueError:
        if _PIP.search(command):
            raise
        return "", command
    script = _WORD.match(after)
    return (shlex.split(script.group())[0], before + after[script.end():]) if script else ("", command)


def _read_command(found: Inventory, wanted: Wanted, command: str) -> list[str]:
    """Take in one shell command; the requirements files it installs from."""
    if re.search(r"\b(?:apt-get|apt|apk)\b.*\b(?:install|add)\b", command):
        found.not_covered.append((wanted.manifest, "system packages"))
    npm, pip = _NPM.search(command), _PIP.search(command)
    if npm and re.search(r"(?:^|\s)(?:-g|--global)(?:\s|$)", npm.group(1)):
        names = [word for word in shlex.split(npm.group(1)) if not word.startswith("-")]
        found.not_covered.append((wanted.manifest, f"global npm tools {' '.join(names)}"))
    if pip is None:
        return []
    words = shlex.split(pip.group(1))
    if any(word.split("=")[0] in _INDEX_OPTIONS for word in words):
        found.unresolved.append((wanted.manifest, "a pip install names its own package index"))
        return []
    names = [word for before, word in zip(["", *words], words, strict=False)
             if not word.startswith(("-", ".", "/")) and before not in _VALUE_OPTIONS]
    unknown = [name for name in names if "$" in name]
    if unknown:
        found.unresolved.append((wanted.manifest, f"a pip install takes {' '.join(unknown)} from a variable"))
    keep_public(found, wanted, [name for name in names if "$" not in name], set())
    return requirement_files(words)
