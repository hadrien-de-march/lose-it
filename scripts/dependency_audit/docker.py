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

from .docker_files import BuildFiles, requirement_files
from .model import Inventory
from .python import Wanted, keep_public

_VALUE_OPTIONS = frozenset({"-r", "--requirement", "-c", "--constraint", "-e", "--editable", "-t", "--target",
                            "--prefix", "--root", "--python", "--platform", "--timeout", "--retries"})
_INDEX_OPTIONS = ("-i", "-f", "--index-url", "--extra-index-url", "--find-links")
#: Also behind a path or an opening quote (``/venv/bin/pip``, ``sh -c "pip ..."``), and with options before the verb.
_PIP = re.compile(r"""(?:^|[\s"'/])pip[\d.]*(?:\s+-\S+)* install\s+(.*)""")
_SHELL = re.compile(r"\s*(?:RUN\s+(?:--\S+\s+)*)?(?:/\S*/)?(?:ba|da)?sh\s+-\w*c\s+(.+)", re.IGNORECASE)
_NPM = re.compile(r"(?:^|\s)npm (?:install|i|add)\s+(.*)")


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
    folder = files.workdir
    for command in _commands(line):
        words = command.split()
        if words[-2:-1] == ["cd"]:
            folder = posixpath.join(folder, words[-1])
        try:
            references = _read_command(found, wanted, " ".join(words))
        except ValueError as exc:
            found.unresolved.append((wanted.manifest, f"an install command cannot be split into words: {exc}"))
            continue
        problems = [files.problem(reference, folder) for reference in references]
        found.unresolved += [(wanted.manifest, problem) for problem in problems if problem]


def _commands(line: str) -> list[str]:
    """The commands of one line. Docker runs a JSON array as one command, and what is not JSON as shell text."""
    array = re.match(r"\s*RUN\s+(?:--\S+\s+)*(\[.*)", line, re.IGNORECASE)
    try:
        words = json.loads(array.group(1)) if array else None
    except ValueError:
        words = None
    if isinstance(words, list) and all(isinstance(word, str) for word in words):
        if len(words) < 3 or not re.fullmatch(r"-\w*c", words[1]):
            return [shlex.join(words)]
        line = words[2]  # ``["sh", "-c", "<shell text>"]``
    shell = _SHELL.fullmatch(line)
    if shell:
        try:
            [line] = shlex.split(shell.group(1))
        except ValueError:
            pass  # more than the one quoted text, or a broken quote: read as it stands, which names a broken install
    return re.split(r"&&|\|\||[;|]", line)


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
