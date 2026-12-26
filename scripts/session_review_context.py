"""The diff, the changed files and the uses of changed names, as text for a session review's brief.

Read from git objects only (``session_review_git.neutral_repo``), so two machines write the same text.
Python 3.8 and the standard library only.
"""

from __future__ import annotations

import re

from session_review_git import LINK, Left, Neutral, PinnedDiff

FILES_BYTES = 400_000
REFS_BYTES = 80_000
USES_BYTES, NAMES_SEARCHED, USE_LINE = 6_000, 60, 300
#: The modes git gives to what has no content of its own to show; the diff shows where each one points.
_POINTERS = {"160000": "a submodule", LINK: "a link"}

#: Every control character but the line end and the tab, and the characters that are invisible or reorder a line.
_HIDDEN = re.compile(
    "[\\x00-\\x08\\x0b-\\x1f\\x7f-\\x9f\\u00ad\\u061c\\u200b-\\u200f\\u2028-\\u202e\\u2060-\\u206f\\ufeff\\ufff9-\\ufffb"
    "\\U000e0000-\\U000e007f]")
_CODE_NAMES = re.compile(
    r"^[+-]\s*(?:(?:async\s+)?def\s+(\w+)|class\s+(\w+)|function\s+(\w+)|([A-Za-z_]\w*)\s*\(\)\s*\{"
    r"|([A-Z][A-Z0-9_]*)\s*(?::[^=\n]+)?=)")
_KEY_NAMES = re.compile(r"^[+-]\s*(?:-\s+)?\"?([A-Za-z_][\w-]*)\"?\s*:(?:\s|$)")
_KEY_FILES = (".yaml", ".yml", ".json", ".toml", ".j2")


def visible(text: str) -> str:
    """The text with every hidden character written as ``<U+XXXX>``."""
    return _HIDDEN.sub(lambda found: f"<U+{ord(found[0]):04X}>", text)


def diff_text(diff: PinnedDiff) -> str:
    """The whole diff; files that got the identical change are shown once, with the other paths named."""
    copies, parts = diff.copies(), []
    for change in diff.shown():
        if copies[change.path]:
            parts.append(f"(the next file's change is byte for byte the same in: {', '.join(copies[change.path])})\n")
        parts.append(change.diff)
    return "".join(parts)


def files_text(repo: Neutral, diff: PinnedDiff, left: Left) -> str:
    """Every changed file in full at the head, within ``FILES_BYTES``."""
    parts, room = [], FILES_BYTES
    for path, copies in diff.copies().items():
        left.add("copy", *(f"{copy}: as {path}" for copy in copies))
    for change in diff.shown():
        if change.status == "D" or change.new_mode in _POINTERS:
            left.add("no text", f"{change.path}: {'removed' if change.status == 'D' else _POINTERS[change.new_mode]}")
            continue
        size = int(repo.git("cat-file", "-s", change.new_blob))  # asked first: a file without room is never read
        if size > room:
            left.add("no room", f"{change.path}: {size} bytes")
            continue
        content = repo.git("cat-file", "blob", change.new_blob)
        if b"\0" in content:  # only its mode changed, or git took it for text: the diff has the whole change
            left.add("no text", f"{change.path}: binary, {size} bytes")
            continue
        room -= size
        parts.append(f"--- FILE {change.path} at the head\n{content.decode('utf-8', 'backslashreplace')}\n")
    return "".join(parts) or "none\n"


def _name_on(line: str, path: str) -> str:
    found = _CODE_NAMES.match(line)
    if not found and path.endswith(_KEY_FILES):
        found = _KEY_NAMES.match(line)
    return next((group for group in found.groups() if group), "") if found else ""


def _declared(text: str) -> tuple[str, int]:
    """The function or class that *text* declares, "" when none, and its indentation."""
    found = _CODE_NAMES.match(f"+{text}")
    name = next((group for group in found.groups()[:4] if group), "") if found else ""
    return name, len(text) - len(text.lstrip())


def _searched(name: str) -> bool:
    return len(name) > 3 and not name.startswith(("__", "test_"))


def _step(line: str, path: str, held: tuple[str, int]) -> tuple[tuple[str, int], tuple[str, ...]]:
    """One line of a diff: the declaration that holds the lines after it, and the names this line changes: its own, and
    the declaration it lies in when its own is none to search for."""
    if line.startswith("@@"):  # git ends the header of a hunk with the declaration above it
        return _declared(line.split("@@", 2)[2][1:]), ()
    text, own = line[1:], _declared(line[1:])
    after = own if own[0] else held
    if not line.startswith(("+", "-")):
        return after, ()
    inside = bool(text.strip()) and len(text) - len(text.lstrip()) > held[1]
    name = _name_on(line, path)
    return after, (name,) if _searched(name) or not inside else (name, held[0])


def changed_names(diff: PinnedDiff) -> tuple[str, ...]:
    """The constants and config keys on changed lines, and the functions and classes these lines declare or lie in."""
    names: dict[str, None] = {}
    for change in diff.changes:  # copies too: a key counts only in a file with the extension of a config file
        held = ("", 0)
        for line in change.diff.split("\n"):
            held, found = _step(line, change.path, held)
            names.update(dict.fromkeys(name for name in found if name))
    return tuple(names)


def _excerpt(line: str, at: int, size: int) -> str:
    """The line, or ``USE_LINE`` characters of it around the *size* characters at *at*, with ``...`` where it is cut."""
    if len(line) <= USE_LINE:
        return line
    start = max(0, min(at - max(0, USE_LINE - size) // 2, len(line) - USE_LINE))
    end = start + USE_LINE
    return f"{'...' if start else ''}{line[start:end]}{'...' if end < len(line) else ''}"


class Uses:
    """Where the changed names are used at the head in files this change does not touch, within ``REFS_BYTES``.

    A name's lines stop at ``USES_BYTES``, so a common word costs no more than a rare one.
    """

    def __init__(self, diff: PinnedDiff, left: Left) -> None:
        every, self.left = changed_names(diff), left
        names = [name for name in every if _searched(name)]
        left.add("name skipped", *(name for name in every if not _searched(name)))
        left.add("names over", *names[NAMES_SEARCHED:])
        self.shown = {change.path for change in diff.changes}
        self.found: dict[str, list[str]] = {name: [] for name in names[:NAMES_SEARCHED]}
        self.sizes = dict.fromkeys(self.found, 0)

    def look(self, paths: tuple[str, ...], content: bytes) -> None:
        """Note the uses in one file, under the first of its paths that is not changed."""
        others = [path for path in paths if path not in self.shown]
        for name in self.found if others else ():
            word = name.encode("utf-8")
            if self.sizes[name] <= USES_BYTES and word in content:
                self._note(name, others, content, re.compile(rb"(?<![A-Za-z0-9_])" + word + rb"(?![A-Za-z0-9_])"))

    def _note(self, name: str, others: list[str], content: bytes, word: re.Pattern[bytes]) -> None:
        at, number = 0, 1
        copies = f" (and {len(others) - 1} copies)" if len(others) > 1 else ""
        while self.sizes[name] <= USES_BYTES:
            hit = word.search(content, at)
            if hit is None:
                return
            start, end = content.rfind(b"\n", 0, hit.start()) + 1, content.find(b"\n", hit.end())
            end = len(content) if end < 0 else end
            number += content.count(b"\n", at, start)
            text = content[start:end].decode("utf-8", "backslashreplace").strip()
            before = content[start:hit.start()].decode("utf-8", "backslashreplace").lstrip()
            line = f"{others[0]}:{number}{copies}: {_excerpt(text, len(before), len(name))}\n"
            self.sizes[name] += len(line.encode("utf-8"))
            over = self.sizes[name] > USES_BYTES
            if over or len(text) > USE_LINE:
                self.left.add("uses over" if over else "line cut", name if over else f"{name}: {others[0]}:{number}")
            self.found[name].append("(more uses are left out)\n" if over else line)
            at = end

    def text(self, room: int) -> str:
        """The uses by name, in the order the names appear in the diff, within *room* bytes."""
        parts, size = [], 0
        for name, lines in self.found.items():
            part = f"--- USES OF {name}\n{''.join(lines) or '(none outside the changed files)' + chr(10)}\n"
            if size + len(part.encode("utf-8")) > room:
                self.left.add("uses dropped", name)
                continue
            size += len(part.encode("utf-8"))
            parts.append(part)
        return "".join(parts) or "none\n"
