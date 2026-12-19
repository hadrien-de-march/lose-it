"""Which tracked files the FULL-TREE size gate measures, and as what language.

``scripts/function_size_cap_full_tree.py`` measures; this module only lists a
revision's files, reads them, and classifies each one as Python, shell, other
code (file cap only), or exempt — with the exemption's REASON, so the gate can
say exactly what it did not measure instead of leaving a silent gap.

The categories are ``docs/engineering-standards.md`` "Code size limits":

* **Code, whatever the language** — ``.py``, ``.sh``/``.bash``/``.zsh``,
  ``.js``/``.ts``/``.tsx``/``.jsx``, a ``.j2`` template of any of them, and an
  extensionless file with a ``#!`` interpreter line. Markdown, YAML, JSON,
  HTML, CSS, SQL and other data/markup are not code and are never measured.
* **Exempt** — test code ("held to the spirit, not the letter": a hard
  full-tree gate cannot hold a spirit, so tests are outside it), vendored
  trees and fixtures (``function_size_cap.is_exempt_path``), the consumer's
  ``quality.size_cap_exempt_paths``, schema migrations (a ``migrations/``
  directory), files rendered by ``hstack sync`` (``.hstack-rendered-hashes.json``
  — generated here, measured at their canonical source, and not editable
  downstream anyway), and files whose first lines carry a generated marker.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import is_exempt_path, is_test_path  # noqa: E402 — sys.path bootstrap must precede the import
from function_size_cap_git import WORKING_TREE, GitError, _git, _untracked_files, z_fields  # noqa: E402

PYTHON, SHELL, SCRIPT = "python", "shell", "script"
_SUFFIX_KIND = {
    ".py": PYTHON,
    ".sh": SHELL,
    ".bash": SHELL,
    ".zsh": SHELL,
    ".js": SCRIPT,
    ".mjs": SCRIPT,
    ".cjs": SCRIPT,
    ".ts": SCRIPT,
    ".tsx": SCRIPT,
    ".jsx": SCRIPT,
}
_SHELLS = ("sh", "bash", "zsh", "dash", "ksh")
#: Tree entries that hold no source of their own: symbolic links and submodules.
_NOT_SOURCE_MODES = ("120000", "160000")
RENDERED_LEDGER = ".hstack-rendered-hashes.json"
_GENERATED_MARKERS = ("@generated", "DO NOT EDIT")
_GENERATED_HEAD_LINES = 5


@dataclass(frozen=True)
class TreeFile:
    """One file to measure: its path, language kind and text."""

    path: str
    kind: str
    text: str


def candidate_kind(path: str) -> str | None:
    """The kind implied by the suffix (a ``.j2`` template by its inner suffix); ``""`` = needs a shebang."""
    name = PurePosixPath(path).name
    if name.endswith(".j2"):
        name = name[: -len(".j2")]
    suffix = PurePosixPath(name).suffix
    if not suffix:
        return ""
    return _SUFFIX_KIND.get(suffix)


class ShebangError(ValueError):
    """A ``#!`` line naming two languages at once; the caller names the file and fails, never guesses."""


#: Splits a ``#!`` line into candidate interpreter names: every character that
#: cannot be part of one (quotes, ``=``, ``/``, ``\``, ``_``, whitespace) is a separator.
_NAME_SEPARATOR = re.compile(r"[^A-Za-z0-9.+-]+")


#: Characters through which env or a shell can spell an interpreter name indirectly.
_HIDING_MARKS = ('"', "'", "\\", "$")


def _named_kinds(line: str) -> set[str]:
    """Every language whose interpreter appears as a whole token anywhere on the ``#!`` line."""
    kinds: set[str] = set()
    tokens = _NAME_SEPARATOR.split(line)
    # A short option carries its value attached (``-Sbash``): the value is a candidate too.
    tokens += [token[2:] for token in tokens if token.startswith("-") and not token.startswith("--")]
    for token in tokens:
        if re.fullmatch(r"python[0-9.]*", token):
            kinds.add(PYTHON)
        elif token in _SHELLS:
            kinds.add(SHELL)
    return kinds


def _env_kind(line: str) -> str:
    r"""The language an ``env`` shebang runs, decided WITHOUT parsing env's syntax (round 7 of #2348).

    Rounds 5-7 each found one more env spelling (``NAME=value``, quoted
    assignments, ``-S`` escapes like ``\_``) that a positional parse misread
    as a non-shell, downgrading its functions to the file cap. The question asked
    instead has no position to miss: which known interpreters does the line name
    at all? Exactly one kind decides; none means another program (file cap
    only); two kinds is ambiguous and refused, never guessed.
    """
    kinds = _named_kinds(line)
    if len(kinds) > 1:
        raise ShebangError(f"#! line {line!r} names both {sorted(kinds)} interpreters")
    if kinds:
        return kinds.pop()
    # Without quoting, escapes or expansion every word is literal, so "no known
    # interpreter" is exact. With them a name can hide (``b""ash``, round 8 of
    # #2348): refused, never downgraded to the file cap.
    if any(mark in line for mark in _HIDING_MARKS):
        raise ShebangError(f"#! line {line!r} names no known interpreter but quotes, escapes or expands one")
    return SCRIPT


def shebang_kind(text: str) -> str | None:
    """The kind an extensionless file's ``#!`` line names, or ``None`` when it has none."""
    if not text.startswith("#!"):
        return None
    line = text.split("\n", 1)[0][2:]
    words = line.split()
    interpreter = PurePosixPath(words[0]).name if words else ""
    if interpreter == "env":
        return _env_kind(line[line.index("env") + len("env") :])
    if re.fullmatch(r"python[0-9.]*", interpreter):
        return PYTHON
    if interpreter in _SHELLS:
        return SHELL
    return SCRIPT


def exemption(path: str, extra_prefixes: tuple[str, ...], rendered: frozenset[str]) -> str | None:
    """Why ``path`` is outside the full-tree gate, or ``None`` when it is in scope."""
    parts = PurePosixPath(path).parts
    name = parts[-1] if parts else path
    if is_test_path(path) or "__tests__" in parts or ".test." in name or ".spec." in name:
        return "test code (held to the spirit only)"
    if is_exempt_path(path, extra_prefixes):
        return "vendored / fixture / configured exempt path"
    if "migrations" in parts[:-1]:
        return "schema migration"
    if path in rendered:
        return f"rendered by hstack sync ({RENDERED_LEDGER})"
    return None


def generated_marker(text: str) -> bool:
    """Whether the first lines of ``text`` declare it generated."""
    head = "\n".join(text.split("\n", _GENERATED_HEAD_LINES)[:_GENERATED_HEAD_LINES])
    return any(marker in head for marker in _GENERATED_MARKERS)


def tree_entries(repo_root: Path, revision: str) -> list[tuple[str, str, str]]:
    """``(mode, object id, path)`` for every regular file at ``revision`` (or the working tree)."""
    if revision == WORKING_TREE:
        # ``ls-files -s``: "<mode> <object> <stage>\t<path>"; untracked files have no object yet.
        entries = _listing(_git(repo_root, "ls-files", "-s", "-z"), object_field=1)
        untracked = _untracked_files(repo_root)
        entries += [("120000" if (repo_root / path).is_symlink() else "100644", "", path) for path in untracked]
    else:
        # ``ls-tree``: "<mode> <type> <object>\t<path>".
        entries = _listing(_git(repo_root, "ls-tree", "-r", "-z", "--full-tree", revision), object_field=2)
    return [entry for entry in entries if entry[0] not in _NOT_SOURCE_MODES]


def _listing(output: str, *, object_field: int) -> list[tuple[str, str, str]]:
    """``(mode, object id, path)`` from a NUL-delimited ``ls-files -s`` / ``ls-tree`` listing."""
    entries: list[tuple[str, str, str]] = []
    for record in z_fields(output):
        meta, _tab, path = record.partition("\t")
        fields = meta.split(" ")
        entries.append((fields[0], fields[object_field], path))
    return entries


def read_blobs(repo_root: Path, object_ids: list[str]) -> dict[str, bytes]:
    """The content of every blob in ``object_ids``, in ONE ``git cat-file --batch`` call."""
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "--batch"],
        input=("\n".join(object_ids) + "\n").encode(),
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise GitError(f"`git cat-file --batch` failed in {repo_root}: {completed.stderr.decode().strip()}")
    blobs: dict[str, bytes] = {}
    data, offset = completed.stdout, 0
    for object_id in object_ids:
        header_end = data.index(b"\n", offset)
        header = data[offset:header_end].decode().split(" ")
        if len(header) != 3:
            raise GitError(f"`git cat-file --batch` could not read object {object_id}: {header!r}")
        size = int(header[2])
        blobs[object_id] = data[header_end + 1 : header_end + 1 + size]
        offset = header_end + 1 + size + 1
    return blobs


def verified_renders(raw: dict[str, bytes], trusted_ledger: Mapping[str, str] | None) -> frozenset[str]:
    """Paths whose bytes are EXACTLY what the trusted ``hstack sync`` ledger records (sha256).

    The ledger must come from the BASE revision, never the head: a head-side entry, or one whose hash does not
    match, proves nothing, and a PR could otherwise hide its own oversized code behind a fabricated entry
    (#2348 review). A file a consumer edited after sync is measured like any other.
    """
    if not trusted_ledger:
        return frozenset()
    return frozenset(
        path for path, content in raw.items() if trusted_ledger.get(path) == hashlib.sha256(content).hexdigest()
    )


def _read_raw(repo_root: Path, revision: str, entries: list[tuple[str, str, str]]) -> dict[str, bytes]:
    """Path -> raw bytes of each candidate; nothing is decoded here."""
    if revision == WORKING_TREE:
        return {path: (repo_root / path).read_bytes() for _, _, path in entries if (repo_root / path).is_file()}
    blobs = read_blobs(repo_root, [object_id for _, object_id, _ in entries])
    return {path: blobs[object_id] for _, object_id, path in entries}


def _raw_kind(path: str, content: bytes) -> str | None:
    """The kind of a candidate from its suffix, or from its first line's shebang; ``None`` = not code."""
    kind = candidate_kind(path)
    if kind or not content.startswith(b"#!"):
        return kind or None
    try:
        return shebang_kind(content.split(b"\n", 1)[0].decode("utf-8", errors="replace"))
    except ShebangError as error:
        raise GitError(f"full-tree size gate: {path}: {error}; its language cannot be decided") from error


def _decode(path: str, revision: str, content: bytes) -> str:
    """An IN-SCOPE code file as text; one that is not UTF-8 fails loudly, never silently unmeasured."""
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise GitError(
            f"full-tree size gate: {path} at {revision} is a code file that is not UTF-8 ({error}); "
            "it cannot be measured, so it is refused rather than skipped"
        ) from error


def collect_tree_files(
    repo_root: Path,
    revision: str,
    extra_prefixes: tuple[str, ...],
    trusted_ledger: Mapping[str, str] | None = None,
) -> tuple[list[TreeFile], dict[str, int]]:
    """Every in-scope code file at ``revision``, plus how many code files each exemption skipped.

    Classification and path exemptions come BEFORE decoding, so an out-of-scope
    binary or an exempt fixture is never decoded; only in-scope code must be UTF-8.
    """
    entries = tree_entries(repo_root, revision)
    candidates = [entry for entry in entries if candidate_kind(entry[2]) is not None]
    raw = _read_raw(repo_root, revision, candidates)
    rendered = verified_renders(raw, trusted_ledger)
    files: list[TreeFile] = []
    skipped: dict[str, int] = {}
    for path, content in raw.items():
        # The path exemption comes FIRST: exempt content is never classified, so a
        # #! line the classifier refuses cannot fail the gate there (round 9).
        reason = exemption(path, extra_prefixes, rendered)
        if reason is not None:
            if candidate_kind(path) or content.startswith(b"#!"):
                skipped[reason] = skipped.get(reason, 0) + 1
            continue
        kind = _raw_kind(path, content)
        if not kind:
            continue
        text = _decode(path, revision, content)
        if reason is None and generated_marker(text):
            reason = "generated (marker in its first lines)"
        if reason is not None:
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        files.append(TreeFile(path, kind, text))
    return files, skipped
