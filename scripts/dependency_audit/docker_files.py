"""Which file of the tree a Dockerfile's ``pip install -r <file>`` reads.

The name in the command is a path inside the image. It is followed back through the mounts of its ``RUN`` and the
``COPY`` and ``ADD`` lines above it in its stage to a path of the build context, which is the Dockerfile's folder or one
above it. What comes from another stage or image is unknown, so it is never taken for a file of the tree.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Collection, Iterator
from fnmatch import fnmatch

_INSTRUCTION = re.compile(r"\s*(FROM|RUN|WORKDIR|COPY|ADD)\s+(.*)", re.IGNORECASE)
_REQUIREMENT_OPTION = re.compile(r"(?:--requirement=|-r=?)(.+)")
#: A path of the build context, or nothing when it is not from there, and where it is in the image.
_Placed = tuple[str | None, str]


class BuildFiles:
    """The files one Dockerfile has copied so far, and those of the tree that this check reads as manifests."""

    def __init__(self, manifest: str, files: Collection[str], audited: Collection[str]) -> None:
        self.files = files
        self.audited = audited
        self.workdir = "/"
        self._copies: list[_Placed] = []
        self._mounts: list[_Placed] = []
        self._stage = ""
        self._staged = False
        self._stages: dict[str, tuple[str, list[_Placed]]] = {}
        parts = manifest.split("/")[:-1]
        self._contexts = ["/".join(parts[:count]) for count in range(len(parts), -1, -1)]

    def follow(self, line: str) -> None:
        """Take in one instruction of the Dockerfile."""
        self._mounts = []  # a mount lasts for its own RUN only
        match = _INSTRUCTION.match(line)
        if match is None:
            return
        verb, rest = match.group(1).upper(), match.group(2)
        # The JSON form ``["a", "b"]`` and the plain one hold the same words.
        words = re.findall(r'[^\s\[\],"]+', rest)
        if verb == "FROM":
            self._start_stage([word.lower() for word in words if not word.startswith("--")])
        elif verb == "RUN":
            mounts = [self._mount(spec) for spec in re.findall(r"(?:^|\s)--mount=(\S+)", rest)]
            self._mounts = [mount for mount in mounts if mount]
        elif verb == "WORKDIR":
            self.workdir = posixpath.join(self.workdir, *words)
        else:
            *sources, target = [word for word in words if not word.startswith("--")] or [""]
            elsewhere = any(word.startswith("--from=") for word in words)
            self._copies += [self._placed(None if elsewhere else source, target) for source in sources]

    def _start_stage(self, words: list[str]) -> None:
        """A stage starts empty, or with the files of the earlier stage it is built from."""
        self._staged = True
        self._stages[self._stage] = (self.workdir, self._copies)
        self.workdir, copies = self._stages.get(words[0] if words else "", ("/", []))
        self._copies = list(copies)
        self._stage = words[2] if words[1:2] == ["as"] and len(words) > 2 else ""

    def _mount(self, spec: str) -> _Placed | None:
        """What one mount places; nothing for a secret or an SSH mount that names no target."""
        fields = dict(part.split("=", 1) for part in spec.split(",") if "=" in part)
        target = fields.get("target") or fields.get("dst") or fields.get("destination")
        if not target:
            return None
        if fields.get("type", "bind") != "bind" or "from" in fields:
            return self._placed(None, target)
        return self._placed(fields.get("source") or fields.get("src") or ".", target)

    def _placed(self, source: str | None, target: str) -> _Placed:
        inside = posixpath.normpath(posixpath.join(self.workdir, target))
        return None if source is None else source.lstrip("/"), inside

    def problem(self, reference: str, folder: str) -> str:
        """Why ``-r reference``, run in ``folder`` of the image, is not checked; nothing when its file is."""
        if "$" in reference:
            return f"a pip install takes {reference} from a variable"
        for candidate in self._candidates(reference, folder):
            paths = [posixpath.normpath(posixpath.join(context, candidate)) for context in self._contexts]
            held = [path for path in paths if path in self.files]
            unread = [path for path in held if path not in self.audited]
            if unread:
                return f"a pip install reads {unread[0]}, whose name this check does not know as a requirements file"
            if held:
                return ""
        named = reference or "a file it does not name"
        return f"a pip install reads {named}, which it does not take from a file of the tree"

    def _candidates(self, reference: str, folder: str) -> Iterator[str]:
        """The paths of the build context that ``reference`` can be, the last copy first."""
        wanted = posixpath.normpath(posixpath.join(folder, reference))
        layers = [*self._copies, *self._mounts]
        for index in range(len(layers) - 1, -1, -1):
            source, target = layers[index]
            rest = posixpath.relpath(wanted, target)
            if rest == ".." or rest.startswith("../"):
                continue
            if source is None:
                return
            yield posixpath.join(source, rest)  # a copied folder holds it, or the copy gave the file this name
            if rest == "." or index >= len(self._copies):
                return  # nothing under this name, or under a mount, shows through
            if fnmatch(rest, posixpath.basename(source)):
                yield posixpath.join(posixpath.dirname(source), rest)
        if not self._staged and not reference.startswith("/"):
            yield reference  # a fragment with no FROM shows no copy: read it as a path of the build context


def requirement_files(words: list[str]) -> list[str]:
    """What the ``-r`` options among the words of a ``pip install`` name, in each of their spellings."""
    named = []
    for word, after in zip(words, [*words[1:], ""], strict=True):
        joined = _REQUIREMENT_OPTION.fullmatch(word)
        if word in ("-r", "--requirement"):
            named.append(after)
        elif joined:
            named.append(joined.group(1))
    return named
