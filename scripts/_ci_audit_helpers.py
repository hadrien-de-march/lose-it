"""Reading and VALIDATING one audit fragment, for ``ci_audit_fragments.py``.

Split out so the entry-point script stays well under the 400-line file
budget. Where a validated body then LANDS in the document is the subject
of ``_ci_audit_folding``, split off when this file crossed that same
budget (review of hstack#1604); it imports from here and nothing here
imports back. Whether a body has a foldable markdown SHAPE is
``_ci_audit_body_shape``, split off the same way in round 26, and
re-exported below so no caller has to know there are two files.

These helpers are NOT a public API: the only supported call site is
``ci_audit_fragments.py``. Tests import that script and reach through
its re-exports.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import pathlib
import re
from pathlib import Path


def _load_body_shape() -> object:
    """Load the sibling shape module BY PATH, never by module name.

    Same reason the entry point loads THIS file that way: a plain
    ``import _ci_audit_body_shape`` would bind the first checkout to win
    the global name, and two checkouts running at once would share one
    module object while the tests that pin per-checkout isolation kept
    passing. The module is constants, compiled regexes and pure
    functions, so executing it more than once duplicates work, not state.
    """

    path = pathlib.Path(__file__).resolve().with_name("_ci_audit_body_shape.py")
    suffix = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(f"_ci_audit_body_shape_{suffix}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"_ci_audit_helpers: could not load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_SHAPE = _load_body_shape()

# Re-exported so every existing caller keeps reaching these through this
# module, which is the one name the entry point and its siblings load.
SECTION_HEADINGS = _SHAPE.SECTION_HEADINGS
VALID_SECTIONS = _SHAPE.VALID_SECTIONS
TABLE_SECTIONS = _SHAPE.TABLE_SECTIONS
SECTION_COLLECT_ORDER = _SHAPE.SECTION_COLLECT_ORDER
SECTION_BODY_PREFIX = _SHAPE.SECTION_BODY_PREFIX
_H2_RE = _SHAPE._H2_RE
_FENCE_RE = _SHAPE._FENCE_RE
_outside_fences = _SHAPE._outside_fences
body_shape_reason = _SHAPE.body_shape_reason
heading_names = _SHAPE.heading_names
unclosed_fence = _SHAPE.unclosed_fence
is_table_row = _SHAPE.is_table_row
opens_h2 = _SHAPE.opens_h2
is_table_delimiter = _SHAPE.is_table_delimiter
table_cell_count = _SHAPE.table_cell_count
over_wide_row_reason = _SHAPE.over_wide_row_reason


FRAGMENT_NAME_RE = re.compile(
    r"^(?P<slug>[A-Za-z0-9][A-Za-z0-9_-]*)\.(?P<section>"
    + "|".join(VALID_SECTIONS)
    + r")\.md$"
)

# The fence and heading matchers are NOT defined here. They are the
# ``_ci_audit_body_shape`` ones re-exported above, and that is the whole
# point: a second ``_H2_RE`` used to sit here, compiled from the older
# space-only pattern, and because it was assigned AFTER the re-export it
# silently replaced it for every module that imports this one. Validation
# then read a heading the CommonMark way (space or tab after the hashes)
# while folding read it the old way, so a ``##<TAB>Dropped during review``
# heading bounded the section for --check and not for --collect: a
# ``tried`` body was appended past that heading, into the landmine table,
# and its source fragment deleted (round-29 review). One definition, in one
# module, is what keeps the two halves reading the same document.


def repo_root_default() -> Path:
    """Walk up from this file to the enclosing repository root.

    Falls back to the working directory when the script is not inside a
    recognizable checkout (e.g. copied into a temp dir by a test).
    """
    here = Path(__file__).resolve()
    for candidate in (here.parent, *here.parents):
        if (candidate / ".git").exists() or (candidate / "CHANGELOG.md").is_file():
            return candidate
    return Path.cwd()


# Files this tool itself creates beside the fragments, and editor detritus.
# Everything ELSE hidden is reported rather than skipped: excluding every
# dotfile before validation meant a misplaced ``.123-example.dropped.md``
# made ``--check`` report clean while remaining invisible to listing and
# collection -- a fragment nobody would ever see again (review of
# hstack#1604).
_TOOL_ARTEFACTS = (".collect.lock", ".DS_Store")


def _is_tool_artefact(relative: Path) -> bool:
    """Whether this path is the tool's own bookkeeping rather than a fragment."""

    return any(part in _TOOL_ARTEFACTS for part in relative.parts)


def fragment_paths(fragments_dir: Path) -> list[Path]:
    """Every fragment file under ``fragments_dir`` (``README.md`` excluded).

    Returns ``[]`` for a missing directory; callers decide whether that
    is "clean" (``--check``) or an error (``--collect``).

    RECURSIVE, so a fragment in a subdirectory is seen. Listing only the
    immediate children meant a nested ``*.dropped.md`` passed ``--check`` as
    clean, was omitted from ``--list``, and was never collected -- the entry
    sat in the repo looking filed while nothing would ever read it, which is
    the silent loss this whole tool exists to prevent (review of hstack#1604).
    Seen, not accepted: ``classify_fragment`` rejects it by name, so it
    surfaces as a malformed fragment rather than disappearing.
    """
    if not fragments_dir.is_dir():
        return []
    found: list[Path] = []
    for parent, subdirs, names in os.walk(fragments_dir, onerror=_refuse_unreadable_dir):
        # DIRECTORY entries named like fragments count too. `os.walk` reports
        # them separately, and a symlink to a directory is not followed, so a
        # `<slug>.<section>.md` that is a directory (or a link to one) appeared
        # in neither list this loop read: --check said clean, --list showed
        # nothing, --collect folded nothing, and the malformed entry sat in the
        # repo looking filed (round-26 review). Only `.md` names are taken, so
        # an ordinary subdirectory is still just walked into rather than
        # reported as a broken fragment.
        # A symlinked SUBDIRECTORY is reported whatever it is called. os.walk
        # does not follow one, so an ordinary `pending/` link hid every
        # fragment beneath it from all three modes -- filed, invisible, never
        # folded, which is this tool's whole failure mode (agent-review MEDIUM
        # on #1604). Only `.md` directory names were surfaced before, which
        # caught the disguised-fragment case and missed this one.
        linked_dirs = [d for d in subdirs if (Path(parent) / d).is_symlink()]
        for name in names + [d for d in subdirs if d.endswith(".md")] + linked_dirs:
            path = Path(parent) / name
            # NOT filtered by is_file(). That silently dropped a dangling
            # symlink, a FIFO, or a socket named like a fragment: --check said
            # clean, --list showed nothing, --collect folded nothing, and the
            # malformed entry sat in the repo looking filed -- the silent loss
            # this tool exists to prevent (round-6 review). Non-regular entries
            # are SEEN here and refused by classify_fragment, which is also
            # what keeps anything here from opening a FIFO.
            if name != "README.md" and not _is_tool_artefact(
                path.relative_to(fragments_dir)
            ):
                found.append(path)
    return sorted(found)


def _refuse_unreadable_dir(error: OSError) -> None:
    """Raise on a directory this walk could not scan, naming it.

    The default for both ``os.walk`` and ``Path.rglob`` is to SKIP a directory
    it cannot read, silently. That turns the exact condition this tool exists
    to prevent into a clean report: a fragment inside an unreadable
    subdirectory is omitted from the walk, so ``--check`` says clean while
    ``--list`` never shows it and ``--collect`` never folds it, and the entry
    sits in the repo looking filed with nothing that will ever read it.

    A directory that cannot be scanned is not evidence of an empty directory.
    It is a fact about permissions, and the only honest answer is to say so
    and stop.
    """
    raise error


def classify_fragment(
    path: Path, fragments_dir: Path | None = None, source: bytes | None = None
) -> tuple[str | None, str]:
    """Return ``(section, body)`` for a valid fragment, else ``(None, reason)``.

    ``fragments_dir``, when given, also rejects a fragment that is not a
    DIRECT child of it. The documented layout is flat, and the collector
    folds by section rather than by location, so a nested file has no defined
    destination -- but it used to be invisible rather than refused, sitting in
    the repo looking filed while nothing would ever read it (review of
    hstack#1604).

    ``source``, when given, is the fragment bytes the CALLER already read,
    and the file is not read again. The collect path passes it so the body
    folded in is the SAME bytes it hashed: reading twice left an ABA window
    where a fragment could be replaced during grouping and restored before
    the second hash, so the guard compared equal while the REPLACEMENT was
    folded and journalled under the original digest (agent-review HIGH on
    #1604).
    """

    if fragments_dir is not None and path.parent != fragments_dir:
        return None, (
            f"fragment is nested under {path.parent.relative_to(fragments_dir)}/; "
            "the layout is flat, so move it directly into "
            f"{fragments_dir.name}/"
        )
    match = FRAGMENT_NAME_RE.match(path.name)
    if match is None:
        return None, (
            "filename does not match <slug>.<section>.md with section in "
            f"{sorted(VALID_SECTIONS)}"
        )
    body, unreadable = _fragment_text(path, source)
    if unreadable is not None:
        return None, unreadable
    section = match.group("section")
    reason = body_shape_reason(section, body)
    if reason is not None:
        return None, reason
    return section, body


def group_fragments(
    paths: list[Path],
    fragments_dir: Path | None = None,
    sources: dict[str, bytes] | None = None,
) -> tuple[dict[str, list[str]], list[tuple[Path, str]]]:
    """Split ``paths`` into ``{section: [body, ...]}`` and ``[(path, reason)]``.

    ``fragments_dir`` is passed through so a nested fragment is REPORTED
    rather than folded from a location the layout does not define.

    ``sources`` maps fragment NAME to bytes the caller already read, so a
    collect folds exactly what it hashed; --check and --list pass nothing.
    """
    grouped: dict[str, list[str]] = {}
    malformed: list[tuple[Path, str]] = []
    for path in paths:
        source = None if sources is None else sources.get(path.name)
        section_or_none, body_or_reason = classify_fragment(path, fragments_dir, source)
        if section_or_none is None:
            malformed.append((path, body_or_reason))
            continue
        grouped.setdefault(section_or_none, []).append(body_or_reason)
    return grouped, malformed


def _fragment_text(path: Path, source: bytes | None = None) -> tuple[str, str | None]:
    """The fragment body, or the reason it could not be read as one.

    Every rejection in this module travels as a REASON rather than an
    exception, because the caller is what pairs a reason with the path it
    belongs to. A UnicodeDecodeError allowed to escape killed all three modes
    with a traceback naming the codec and not the file, so with several
    fragments pending nothing said which one to fix -- the opposite of the
    fail-loud contract this CLI advertises.
    """

    if path.is_symlink():
        # A LIVE symlink was followed, so a fragment could name any file the
        # collector can read: --list printed it in full and --collect folded it
        # into the audit, from a path nobody put in this directory
        # (agent-review HIGH on #1604). Refused rather than followed, the same
        # rule the fragments directory, the audit and the journal already
        # apply. Checked BEFORE is_file(), which follows.
        return "", (
            "fragment is a symlink; it is refused rather than followed, because "
            "a collect would fold whatever it points at into the audit and then "
            "delete the link. Replace it with the file itself"
        )
    if not path.is_file():
        # Checked BEFORE the read so a FIFO named like a fragment is refused
        # rather than blocking the run forever.
        return "", (
            "path is not a regular file (a directory, a FIFO, or a device); "
            "fragments are UTF-8 text files"
        )
    try:
        raw = path.read_bytes() if source is None else source
        body = raw.decode("utf-8").strip("\n")
    except OSError as exc:
        return "", f"file cannot be read ({exc.strerror})"
    except UnicodeDecodeError as exc:
        return "", (
            f"file is not valid UTF-8 ({exc.reason} at byte {exc.start}); "
            "fragments are UTF-8 text"
        )
    if not body.strip():
        return "", "body is empty"
    return body, None
