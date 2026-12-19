# Source part of ``_daemon_orchestrate_defer``: keeping a refreshed tracker's superseded body: demotion,
# bounding, overflow comments.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import base64
import collections
import hashlib
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_bodies import OrchestrateDeferError
    from codex_own_pr._daemon_defer_md_fences import _markdown_lines
    from codex_own_pr._daemon_defer_review import _run_gh

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


_SUPERSEDED_BODY_HEADING = "## Previous body (superseded by this refresh, kept verbatim)"


def _blockquoted(lines: list[str]) -> list[str]:
    # A bare ``>`` on a blank line, so the quote never ends mid-body.
    return [("> " + line) if line.strip() else ">" for line in lines]


def _split_superseded(text: str) -> tuple[str, list[str]]:
    """``text`` as its live part and the superseded sections below it, newest first.

    Exact: ``live + "".join(sections) == text``. The boundary is the first line
    that starts with ``_SUPERSEDED_BODY_HEADING``; ``_superseded_parts`` refuses
    to WRITE a live body containing such a line, so a body this module wrote
    splits where it was joined.

    A section is history this module wrote ONLY when it has the shape this
    module writes: the heading line exactly, a blank line, then blockquoted
    lines and nothing else. An adopted or hand-written tracker can carry the
    heading followed by RAW text -- a second ``**Source SHA:**`` field among
    it -- and carrying that over verbatim left two live fields standing, so
    the watchdog refused the refreshed tracker as corrupt (round-46 review
    of hstack#1566). When any section fails the shape the provenance is
    ambiguous and the WHOLE text is the live part: the refresh then demotes
    all of it once, blockquoted and fenced, off every line start.
    """
    marker = "\n" + _SUPERSEDED_BODY_HEADING
    live, separator, rest = text.partition(marker)
    if not separator:
        return text, []
    parts = (separator + rest).split(marker)
    sections = [marker + part for part in parts[1:]]
    if not all(_is_superseded_section_this_module_wrote(section) for section in sections):
        return text, []
    return live, sections


def _is_superseded_section_this_module_wrote(section: str) -> bool:
    """Whether ``section`` is ``\\n`` + the heading line, a blank line, then only blockquoted or blank lines."""
    lines = _markdown_lines(section)
    if len(lines) < 4 or lines[0] != "" or lines[1] != _SUPERSEDED_BODY_HEADING or lines[2] != "":
        return False
    return all(line == "" or line.startswith(">") for line in lines[3:])


def _contains_superseded_heading(body: str) -> bool:
    return any(line.startswith(_SUPERSEDED_BODY_HEADING) for line in _markdown_lines(body))


def _superseded_parts(body: str, previous: str) -> tuple[str, list[str]]:
    """The live text to write and the superseded sections (newest first) to follow it.

    ``body`` is refused when it carries the superseded heading on a line of its
    own: that heading is the ONE boundary this module reads back, and a live
    body containing it would split wrong on the next refresh -- the bound would
    move live findings out as history instead of refusing an oversized live
    body (round-29 review of hstack#1566). The findings text is the reviewer's,
    so this is a refusal, never a rewrite.

    The LIVE part of the previous body is what stood above its own superseded
    section; the sections below it are history already kept. Re-wrapping the
    whole previous body nested that history one level deeper on every refresh
    and, worse, made a plain RETRY of the same deferral see ``previous != body``
    and append the current findings again, without bound (round-25 review of
    hstack#1566). So: an unchanged live part is idempotent, a changed one is
    demoted ONCE, and the history is carried over verbatim.
    """
    if _contains_superseded_heading(body):
        raise OrchestrateDeferError(
            f"the tracker body to write contains a line starting with {_SUPERSEDED_BODY_HEADING!r}, "
            "the heading this module uses as the boundary of the superseded history; refusing to "
            "write a body whose history boundary would be ambiguous on the next refresh"
        )
    live, sections = _split_superseded(previous)
    stripped = live.strip()
    if stripped == body.strip():
        # Idempotent: with history below, the issue already says this -- write
        # it back unchanged; without history the new body IS the issue.
        return (live if sections else body), sections
    if not stripped:
        return (body.rstrip() + "\n" if sections else body), sections
    longest_run = max((len(run) for run in re.findall(r"`+", live)), default=0)
    fence = "`" * max(3, longest_run + 1)
    quoted = "\n".join(_blockquoted([f"{fence}markdown", *_markdown_lines(live.rstrip()), fence]))
    return body.rstrip() + "\n", [f"\n{_SUPERSEDED_BODY_HEADING}\n\n{quoted}\n", *sections]


def _body_preserving(body: str, previous: str) -> str:
    """``body`` followed by ``previous``, fenced and blockquoted under a superseded heading.

    Nothing the issue said is lost; it is demoted out of the identity fields
    AND off every line start. The readers of the RAW body -- the watchdog's
    Source-SHA scan, the merge gate's Source-SHA and finding-record readers --
    are line-anchored and do not honour fences, so a fenced copy alone still
    presented the old ``**Source SHA:**`` and the old records as a second set
    and the watchdog refused the refreshed tracker as corrupt (round-27
    review of hstack#1566). The ``> `` prefix puts the old text off every
    line start for all of them; the fence inside the quote keeps the old body
    rendering as a demonstration, not as live headings and task boxes, and is
    longer than the longest backtick run inside ``previous`` so a fence the
    previous body itself contained cannot close ours early. An empty previous
    body, or one identical to ``body``, adds nothing. The structure behind the
    text is ``_superseded_parts``; this is its rendering.
    """
    live, sections = _superseded_parts(body, previous)
    return live + "".join(sections)


# GitHub refuses an issue body or comment longer than this ("body is too long
# (maximum is 65536 characters)"), counted as the platform counts text.
_ISSUE_TEXT_CHAR_LIMIT = 65536
_MOVED_HISTORY_LEAD = (
    "## Superseded body moved out of the issue body\n\n"
    "The refreshed issue body reached the 65,536-character limit; this history "
    "was moved here, oldest first, before the body was rewritten.\n\n"
)
# Which MOVE a comment belongs to. Chunk text alone cannot say: a history that
# cycles A -> B -> A produces a chunk byte-identical to one an EARLIER refresh
# already posted, and the multiset then reads the later occurrence as already
# present, skips it, and the body drops it -- losing writing from an
# append-only history (round-71 review of hstack#1566).
#
# The stamp is a digest of the ISSUE BODY THE MOVE WAS COMPUTED FROM, together
# with the moved text. That is exactly the fact separating the two cases the
# multiset conflated: a failed move leaves the body untouched, so a RETRY reads
# the same body, digests the same, and reposts nothing; a LATER move of equal
# text is computed from a body that has since been rewritten, digests
# differently, and is posted.
# Appended, not prefixed: the comment still OPENS with the human-readable lead a
# reader sees first, which a test deliberately pins.
_MOVED_HISTORY_STAMP = "\n\n<!-- hstack-overflow move={digest} chunk={index}/{total} -->\n"
# Room the packer must leave for that stamp. Rendered at an index and total no
# real move reaches, so one reservation covers every chunk: packing to the exact
# limit and appending afterwards produced a comment GitHub rejects, which failed
# the whole refresh instead of moving the history (round-72 review of
# hstack#1566).
_MOVED_HISTORY_STAMP_RESERVE = len(_MOVED_HISTORY_STAMP.format(digest="0" * 16, index=10**9, total=10**9))


def _github_text_length(text: str) -> int:
    # Counted in UTF-16 code units, which is what the limit above counts: a
    # code-point count under-reads every astral character by one.
    return len(text.encode("utf-16-le")) // 2


def _bounded_for_issue_body(live: str, sections: list[str]) -> tuple[str, list[str]]:
    """``live`` plus the superseded sections that fit the limit, and the peeled rest, OLDEST first.

    A refresh that appended without bound grew past GitHub's limit after a few
    large rounds, and the edit then failed, which blocked the reuse and the
    deferral with it (round-28 review of hstack#1566). The live body is never
    cut: if it alone is over the limit there is nothing to move and the caller
    is told so, loudly. The boundary between live and history is the one
    ``_superseded_parts`` produced, never re-read from the text -- a live body
    that happened to contain the heading must not have its findings moved out
    as history (round-29 review of hstack#1566).
    """
    kept_sections = list(sections)
    moved: list[str] = []
    while kept_sections and _github_text_length(live + "".join(kept_sections)) > _ISSUE_TEXT_CHAR_LIMIT:
        moved.append(kept_sections.pop())
    kept = live + "".join(kept_sections)
    if _github_text_length(kept) > _ISSUE_TEXT_CHAR_LIMIT:
        raise OrchestrateDeferError(
            f"the refreshed tracker body is {_github_text_length(kept)} characters with no "
            f"superseded history left to move out; GitHub refuses issue bodies over "
            f"{_ISSUE_TEXT_CHAR_LIMIT} characters, so the live body itself must shrink"
        )
    return kept, moved


def _posted_comment_bodies(*, repo: str, number: int) -> collections.Counter[str]:
    """Every comment body already on the issue, WITH multiplicity, through the paginated REST list.

    A multiset, not a set: a history that cycles A -> B -> A moves two equal
    chunks, and a retry after a partial post must repost the one still missing
    rather than treat both as present (round-31 review of hstack#1566).
    """
    raw = _run_gh([
        "api", "--paginate", f"repos/{repo}/issues/{number}/comments", "--jq", ".[] | .body | @base64",
    ])
    return collections.Counter(_decoded_comment_row(row, repo=repo, number=number) for row in raw.split() if row)


def _decoded_comment_row(row: str, *, repo: str, number: int) -> str:
    """One ``@base64`` comment body from the REST list, or a contextual refusal when it is not valid base64 UTF-8."""
    try:
        return base64.b64decode(row, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        # ``binascii.Error`` is a ``ValueError``. A malformed row from a
        # successful call named here, not as a raw decoding traceback the
        # orchestrator cannot catch (round-60 review of hstack#1566).
        raise OrchestrateDeferError(
            f"gh api comments for {repo} issue #{number} returned a row that is not base64 UTF-8: "
            f"{row[:80]!r} ({exc})"
        ) from exc


def _missing_overflow_chunks(chunks: list[str], posted: collections.Counter[str]) -> list[str]:
    """The chunks not yet on the issue, by multiset subtraction, in posting order."""
    remaining = collections.Counter(posted)
    missing: list[str] = []
    for chunk in chunks:
        if remaining[chunk] > 0:
            remaining[chunk] -= 1
        else:
            missing.append(chunk)
    return missing


def _stamped_comment_chunks(sections: list[str], *, previous: str) -> list[str]:
    """The moved sections as comment bodies, each stamped with the move it belongs to.

    ``previous`` is the issue body this move was computed from; see
    ``_MOVED_HISTORY_STAMP`` for why that, and not the moved text alone, is what
    tells a retry from a later identical move.
    """
    chunks = _comment_chunks(sections, reserve=_MOVED_HISTORY_STAMP_RESERVE)
    moved = "".join(sections)
    digest = hashlib.sha256(f"{previous}\0{moved}".encode()).hexdigest()[:16]
    total = len(chunks)
    stamped = [
        chunk + _MOVED_HISTORY_STAMP.format(digest=digest, index=index, total=total)
        for index, chunk in enumerate(chunks, start=1)
    ]
    oversized = [
        index for index, chunk in enumerate(stamped, start=1)
        if _github_text_length(chunk) > _ISSUE_TEXT_CHAR_LIMIT
    ]
    if oversized:
        raise OrchestrateDeferError(
            f"stamped overflow comment(s) {oversized} exceed GitHub's {_ISSUE_TEXT_CHAR_LIMIT}-character limit "
            "after packing; refusing to post a comment the API would reject and leave the history unmoved"
        )
    return stamped


def _comment_chunks(sections: list[str], *, reserve: int = 0) -> list[str]:
    """The moved sections packed into comment bodies that each fit the limit, nothing dropped.

    ``reserve`` is room the caller will use after packing (the move stamp), kept
    out of every budget here so the finished comment still fits.
    """
    budget = _ISSUE_TEXT_CHAR_LIMIT - reserve
    chunks: list[str] = []
    current = _MOVED_HISTORY_LEAD
    for line in _markdown_lines("".join(sections), keepends=True):
        if current != _MOVED_HISTORY_LEAD and _github_text_length(current + line) > budget:
            chunks.append(current)
            current = _MOVED_HISTORY_LEAD
        while _github_text_length(current + line) > budget:
            # One line longer than a whole comment: split it hard, by budget.
            piece = line[: budget - _github_text_length(current)]
            while _github_text_length(current + piece) > budget:
                piece = piece[: len(piece) // 2]
            chunks.append(current + piece)
            current, line = _MOVED_HISTORY_LEAD, line[len(piece):]
        current += line
    if current != _MOVED_HISTORY_LEAD:
        chunks.append(current)
    return chunks
