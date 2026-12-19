"""Where a validated fragment body LANDS in the audit document.

Split out of ``_ci_audit_helpers`` when that file crossed the 400-line
budget (review of hstack#1604). The seam is the one the entry point
already works in two steps: read and validate a fragment, then fold its
body under the right heading. This module is the second step and imports
the first; nothing in ``_ci_audit_helpers`` imports back, so the fence
and heading primitives have exactly one definition.

NOT a public API: the only supported call site is
``ci_audit_fragments.py``. Tests import that script and reach through its
re-exports.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import pathlib
import stat
from pathlib import Path


def _load_helpers() -> object:
    """Load the sibling validation module BY PATH, never by module name.

    A plain ``import _ci_audit_helpers`` would bind the first checkout to
    win the global name, which is exactly what the entry point avoids by
    loading its sibling this way. Two checkouts of this repo running at
    once would otherwise share one module object and the tests that pin
    per-checkout isolation would pass while the isolation was gone.

    The module holds constants, compiled regexes and pure functions, so
    executing it once here and once for the entry point is duplicated
    work rather than duplicated state.
    """

    path = pathlib.Path(__file__).resolve().with_name("_ci_audit_helpers.py")
    suffix = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(f"_ci_audit_helpers_{suffix}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"_ci_audit_folding: could not load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HELPERS = _load_helpers()

SECTION_COLLECT_ORDER = _HELPERS.SECTION_COLLECT_ORDER
SECTION_HEADINGS = _HELPERS.SECTION_HEADINGS
TABLE_SECTIONS = _HELPERS.TABLE_SECTIONS
_H2_RE = _HELPERS._H2_RE
_outside_fences = _HELPERS._outside_fences
unclosed_fence = _HELPERS.unclosed_fence
group_fragments = _HELPERS.group_fragments
opens_h2 = _HELPERS.opens_h2
classify_fragment = _HELPERS.classify_fragment
is_table_delimiter = _HELPERS.is_table_delimiter
table_cell_count = _HELPERS.table_cell_count
is_table_row = _HELPERS.is_table_row
over_wide_row_reason = _HELPERS.over_wide_row_reason

#: The heading comparison the VALIDATION also uses. Defined once in the
#: helpers module so a fragment cannot be accepted by one spelling of the
#: question and mis-targeted by another (round-15 review).
_heading_names = _HELPERS.heading_names


def _opens_section(lines: list[str], index: int, title: str) -> bool:
    """Whether ``lines[index]`` opens the ``## <title>`` section.

    Delegates to ``opens_h2`` so an ATX and a SETEXT heading are the same fact
    here as they are to the fragment scanner. Reading the title out of the
    line by a fixed offset was wrong even for ATX -- a heading may carry three
    leading spaces -- and for setext the title is the whole text line.
    """
    is_heading, heading_title = opens_h2(lines, index)
    return is_heading and _heading_names(heading_title, title)


def find_heading(lines: list[str], title: str, audit_path: Path | None = None) -> int | None:
    """Index of the ``## <title>...`` line, or ``None`` when absent.

    Matched by prefix so a dated heading (``## Baseline (2026-05-20)``)
    still resolves from its stable leading words.

    TWO matching headings is a refusal, not a first-wins pick. Prefix
    matching exists precisely so dated variants resolve, which makes a
    document carrying both last year's and this year's section the expected
    shape rather than a freak one -- and folding into the obsolete one then
    DELETES the fragment, so the content is neither where it was asked to go
    nor anywhere else (round-6 review).
    """
    matches = [
        index for index, _line in _outside_fences(lines) if _opens_section(lines, index, title)
    ]
    if len(matches) > 1:
        where = ", ".join(f"line {index + 1}: {lines[index].strip()}" for index in matches)
        raise SystemExit(
            f"ci_audit_fragments: {audit_path or 'the audit'} has "
            f"{len(matches)} headings matching '## {title}' ({where}), so a "
            "fragment for it has no single destination. Folding into the first "
            "would delete the fragment after filing it under the wrong one. "
            "Rename or remove the obsolete heading and re-run --collect."
        )
    return matches[0] if matches else None

def section_end(lines: list[str], heading_index: int) -> int:
    """Exclusive end index of the section opened at ``heading_index``."""
    for index, _line in _outside_fences(lines):
        if index > heading_index and opens_h2(lines, index)[0]:
            return index
    return len(lines)

def _last_content_index(lines: list[str], end: int) -> int:
    """``end`` rewound past trailing blank lines."""
    tail = end
    while tail > 0 and not lines[tail - 1].strip():
        tail -= 1
    return tail

def insert_body(lines: list[str], at: int, section: str, body: str) -> list[str]:
    """Splice ``body`` into ``lines`` at index ``at``.

    Table rows go in bare so they extend the table; prose gets a blank
    line so it does not glue onto the preceding paragraph.
    """
    block = body.splitlines()
    if section not in TABLE_SECTIONS:
        block = ["", *block]
    return [*lines[:at], *block, *lines[at:]]

def append_document_section(lines: list[str], body: str) -> list[str]:
    """Append a self-contained ``## `` section at the end of the document."""
    tail = _last_content_index(lines, len(lines))
    return [*lines[:tail], "", *body.splitlines()]

def _live_indexes(lines: list[str], start: int, end: int) -> set[int]:
    """Indexes strictly inside ``(start, end)`` that are outside fenced code."""
    return {index for index, _ in _outside_fences(lines) if start < index < end}

def leading_table_delimiter(
    lines: list[str], start: int, end: int, title: str, audit_path: Path
) -> int:
    """Index of the delimiter row of the section's FIRST table, or a loud refusal.

    This is the ONE reader of "where is the destination table": the insert
    point walks its rows from here, and the width a fragment row must fit is
    the cell count of this very line (``table_width``). Two readers of the
    same document is how round 28 validated rows against a constant while the
    fold located the table by its real header (round-29 review).

    Fenced code is skipped so an example table in a fence is never mistaken
    for the real one.
    """
    live = _live_indexes(lines, start, end)
    # The table is located by its DELIMITER row, not by anything that looks
    # like a row. A pipe-prefixed line proves nothing on its own -- an
    # indented example, a prose line quoting the row shape, a sample outside
    # a fence all match, and each was a separate round of this review. GFM
    # requires the delimiter, so it is the one unambiguous anchor.
    # A delimiter row is only a delimiter UNDER A HEADER. GFM says so, and the
    # line-local test cannot: ``---`` on its own is a valid one-column
    # delimiter AND the ordinary spelling of a thematic break, so a horizontal
    # rule sitting above the real table was selected as the table, the fragment
    # was inserted after it as loose text, and its source file was then deleted
    # -- silently dropping a landmine row out of the audit (review of
    # hstack#1604).
    # A header is not a header because it starts with a pipe. GFM requires the
    # delimiter row to have the SAME number of cells as the header, and a
    # mismatch means the pair is not a table at all -- so a two-cell prose line
    # above a one-column `|---|` was selected as the table, the fragment went
    # in after it as loose text, and its source was deleted (round-27 review).
    delimiters = sorted(
        index
        for index in live
        if is_table_delimiter(lines[index])
        and (index - 1) in live
        and is_table_row(lines[index - 1])
        and table_cell_count(lines[index]) == table_cell_count(lines[index - 1])
    )
    if not delimiters:
        raise SystemExit(
            f"ci_audit_fragments: the '## {title}' section of {audit_path} contains no "
            "markdown table -- no |---|---| delimiter row under a header row with the "
            "SAME number of cells -- so a "
            "table-row fragment has nowhere to go. Add the table header (see the "
            "skeleton in the accelerate-ci skill) and re-run --collect."
        )
    return delimiters[0]

def table_width(lines: list[str], start: int, end: int, title: str, audit_path: Path) -> int:
    """How many cells the section's leading table has, read from its LIVE delimiter.

    The delimiter is used rather than the header line above it only because
    ``leading_table_delimiter`` has already required the two to agree; either
    is the width GFM renders.
    """
    return table_cell_count(lines[leading_table_delimiter(lines, start, end, title, audit_path)])

def table_insert_point(
    lines: list[str], start: int, end: int, title: str, audit_path: Path
) -> int:
    """Index just after the FIRST contiguous table block in the section.

    Neither the section end nor its last row: a section commonly carries
    closing prose after its table, and it may carry a SECOND table
    further down (hstack's own "Dropped during review" section does).
    Appending after the section's last row would land a landmine row in
    that unrelated table; appending at the section end would render it as
    loose text. The section's leading table is the one the fragment
    belongs to.
    """
    live = _live_indexes(lines, start, end)
    # Rows run CONTIGUOUSLY from just under the delimiter; the first gap ends
    # the table, and anything past it belongs to something else.
    at = leading_table_delimiter(lines, start, end, title, audit_path)
    while at + 1 < end and (at + 1) in live and is_table_row(lines[at + 1]):
        at += 1
    return at + 1

def _require_rows_fit(section: str, body: str, width: int, title: str, audit_path: Path) -> None:
    """Refuse, BEFORE anything is written, a body wider than the live table.

    Checked at fold time and nowhere earlier, because the width is a fact
    about the document being folded into, not about the fragment: --check
    validates a fragment on its own and cannot know it. Refusing here costs
    nothing -- the fold runs before the journal, the audit write and the
    consume -- and guessing a width instead is how a consumer's two-column
    table swallowed a three-cell row and deleted its source (round-29 review).
    """
    reason = over_wide_row_reason(section, body, width)
    if reason is None:
        return
    raise SystemExit(
        f"ci_audit_fragments: cannot fold into the '## {title}' table of {audit_path}: "
        f"{reason} Nothing was written and no fragment was deleted."
    )

def _require_no_unclosed_fence(lines: list[str], audit_path: Path, where: str) -> None:
    """Refuse to fold into a destination whose code fence never closes.

    An unclosed fence swallows whatever is inserted after it: the fragment is
    consumed, the audit renders it as code, and the run reports success. Both
    position-inserting branches need it, at different scopes -- a prose section
    (``section_end`` runs to EOF when its fence never closes) and a ``finding``
    appended at the end of the WHOLE document, which having no section to scope
    a check to is how it went without one (agent-review HIGH on #1604). The
    table branch needs none: a row inside a fence is not a row.
    """

    opener = unclosed_fence(lines)
    if opener is None:
        return
    raise SystemExit(
        f"ci_audit_fragments: {where} of {audit_path} has an unclosed '{opener}' code "
        "fence, so anything folded in would land INSIDE it -- rendered as code, while "
        "the fragment is deleted. Close the fence and re-run --collect."
    )


def fold_one(lines: list[str], section: str, body: str, audit_path: Path) -> list[str]:
    """Fold a single fragment body into ``lines``.

    Raises ``SystemExit`` naming the missing heading rather than dropping
    content that has nowhere to go.
    """
    title = SECTION_HEADINGS[section]
    if not title:
        _require_no_unclosed_fence(lines, audit_path, f"{audit_path}")
        return append_document_section(lines, body)
    heading_index = find_heading(lines, title, audit_path)
    if heading_index is None:
        raise SystemExit(
            f"ci_audit_fragments: {audit_path} has no '## {title}' heading, so a "
            f"'{section}' fragment cannot be folded in. Add the heading (see the "
            "skeleton in the accelerate-ci skill) and re-run --collect."
        )
    end = section_end(lines, heading_index)
    if section in TABLE_SECTIONS:
        width = table_width(lines, heading_index, end, title, audit_path)
        _require_rows_fit(section, body, width, title, audit_path)
        at = table_insert_point(lines, heading_index, end, title, audit_path)
    else:
        _require_no_unclosed_fence(lines[heading_index:end], audit_path, f"'## {title}' section")
        at = _last_content_index(lines, end)
    return insert_body(lines, at, section, body)

def collect_into(text: str, grouped: dict[str, list[str]], audit_path: Path) -> str:
    """Return ``text`` with every grouped fragment body folded in."""
    lines = text.splitlines()
    for section in SECTION_COLLECT_ORDER:
        for body in grouped.get(section, []):
            lines = fold_one(lines, section, body, audit_path)
    return "\n".join(lines) + "\n"

def indented_body(body: str, indent: str = "      ") -> str:
    """``body`` indented for terminal listing, blank lines dropped.

    The WHOLE body, not its first line: a ``dropped`` fragment may carry
    several landmine rows and a ``tried``/``finding`` fragment keeps its
    evidence below the heading. ``--list`` is the mandatory reading path,
    so anything it hides is a landmine the next pass re-litigates.
    """
    return "\n".join(
        f"{indent}{line.rstrip()}" for line in body.splitlines() if line.strip()
    )

def write_atomic(path: Path, text: str, verify_before_rename=None) -> None:
    """Replace ``path`` in one step so a failed write cannot truncate it.

    The temporary name is PREDICTABLE and sits next to the target, so it is a
    name anything with write access to that directory can occupy first. Opened
    with ``O_CREAT | O_EXCL``, which fails rather than follows: a symlink
    planted at that path used to be followed, so ``--collect`` wrote the whole
    audit through it into the link target, renamed the link over the audit, and
    then consumed the fragments and reported success -- content written
    somewhere nobody asked for, the audit replaced by a link, and the fragments
    gone. Exclusive creation is what makes the temporary file THIS process
    file; ``O_EXCL`` on a symlink fails even when the target does not exist,
    which is the property being relied on here.

    A leftover from a crashed run is a real condition and it fails LOUDLY,
    naming the path: the alternative is unlinking whatever sits there first,
    which is the same follow-and-clobber with an extra step.
    """
    tmp = path.with_name(f"{path.name}.ci_audit_fragments.tmp")
    descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
    except BaseException:
        # The temporary file belongs to this call and nothing else can be
        # holding it, so removing it on failure cannot destroy another run
        # work -- while leaving it behind would make the NEXT collect fail on
        # the exclusive create with a message about a crash that already
        # cleaned up after itself.
        tmp.unlink(missing_ok=True)
        raise
    # The 0600 of the exclusive create is a property of the TEMPORARY file, not
    # of the document. rename carries the mode with it, so every collect used
    # to hand the audit back owner-only -- unreadable to a CI or service
    # account that could read it before, and changed by a command whose job is
    # to add a row (round-5 review). The mode of the file being REPLACED is
    # what the result should have; with no file there yet, 0644 through the
    # umask is what an ordinary create would have produced.
    try:
        tmp.chmod(stat.S_IMODE(path.stat().st_mode))
    except FileNotFoundError:
        tmp.chmod(0o666 & ~_current_umask())
    # Re-checked HERE, against the file as it is one syscall before the
    # rename. The caller's earlier check happens before this function writes
    # anything, and the write is not instantaneous: an editor saving the audit
    # in between had its content replaced wholesale while the run reported
    # success. This does not close the window -- nothing short of holding the
    # file open can -- but it narrows it to the rename itself, which is what
    # the caller's docstring already claimed.
    if verify_before_rename is not None:
        try:
            verify_before_rename()
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    tmp.replace(path)


def _current_umask() -> int:
    """Read the umask without leaving it changed."""
    mask = os.umask(0o022)
    os.umask(mask)
    return mask

# There is no ``consume_fragments`` here any more. Deleting a folded fragment
# is the journal module's job (``_ci_audit_journal._remove_folded_fragments``:
# claim by rename, compare, then delete or give back), because a delete is
# only correct when the bytes on disk are still the bytes that were folded,
# and the journal is what knows those bytes. The plain unlink-by-name that
# used to live here had no other caller once both the ordinary and the
# recovery path went through the journal, and keeping an unconditional delete
# around is how the next refactor reaches for it (round-29 review).
