"""Internal helpers for ``changelog_fragments.py``.

Split out (hstack#XXX) so the entry-point script stays under 400
lines and the parsing/rendering logic — which carries the bulk of the
hstack#254 review fixes (fenced-code awareness, manual-section-order
preservation) — has a clear home.

These helpers are NOT a public API: the only supported call site is
``changelog_fragments.py``. Tests import the script directly and reach
through the ``_MOD`` re-exports listed in that file.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from pathlib import Path

VALID_SECTIONS: tuple[str, ...] = (
    "added",
    "changed",
    "fixed",
    "removed",
    "deprecated",
    "security",
)

# Order in which sections are rendered in CHANGELOG.md, matching the
# Keep-a-Changelog convention (Added -> Changed -> Deprecated -> Removed
# -> Fixed -> Security).
SECTION_RENDER_ORDER: tuple[str, ...] = (
    "Added",
    "Changed",
    "Deprecated",
    "Removed",
    "Fixed",
    "Security",
)

UNRELEASED_HEADER = "## [Unreleased]"

# Match Keep-a-Changelog release headers: ``## [Unreleased]`` and
# ``## [<version>] - <date>``. The bracketed tag is what separates a
# real release header from arbitrary level-2 markdown that may appear
# in fragment bodies or fenced examples (hstack#254 review HIGH 1).
_RELEASE_HEADER_RE = re.compile(r"^## \[")
_FENCE_START_RE = re.compile(r"^(?:```|~~~)")

_FRAGMENT_NAME_RE = re.compile(
    r"^(?P<slug>[A-Za-z0-9][A-Za-z0-9_-]*)\.(?P<section>"
    + "|".join(VALID_SECTIONS)
    + r")\.md$"
)


def _repo_root_default() -> Path:
    """Walk up from the script location to find the repo root.

    Falls back to ``Path.cwd()`` when the script is not inside a
    recognizable hstack checkout (e.g. running tests from a tmp dir).
    """
    here = Path(__file__).resolve()
    for candidate in (here.parent, *here.parents):
        if (candidate / "CHANGELOG.md").is_file():
            return candidate
    return Path.cwd()


def _fragment_paths(fragments_dir: Path) -> list[Path]:
    """Return every regular file under ``fragments_dir`` except README.md."""
    if not fragments_dir.exists():
        raise SystemExit(
            f"changelog_fragments: fragments directory not found at {fragments_dir}"
        )
    if not fragments_dir.is_dir():
        raise SystemExit(
            f"changelog_fragments: fragments path is not a directory: {fragments_dir}"
        )
    paths: list[Path] = []
    for path in sorted(fragments_dir.iterdir()):
        if not path.is_file():
            raise SystemExit(
                "changelog_fragments: unexpected non-file entry under "
                f"{fragments_dir}: {path.name}"
            )
        if path.name.lower() == "readme.md":
            continue
        paths.append(path)
    return paths


def _classify_fragment(path: Path) -> tuple[str, str] | tuple[None, str]:
    """Return ``(section_lowercase, body)`` for a valid fragment, or
    ``(None, reason)`` for a malformed one. Section is lowercased; the
    caller maps to the title-cased Keep-a-Changelog heading.
    """
    match = _FRAGMENT_NAME_RE.match(path.name)
    if not match:
        return (
            None,
            f"filename does not match '<slug>.<section>.md' "
            f"with section in {sorted(VALID_SECTIONS)}",
        )
    body = path.read_text(encoding="utf-8").rstrip("\n")
    if not body.strip():
        return (None, "fragment body is empty")
    if not body.startswith("- "):
        return (
            None,
            "fragment body must start with '- ' so it can be pasted "
            "directly into CHANGELOG.md",
        )
    return match.group("section").lower(), body


def _section_render_index(name_lower: str) -> int:
    """Index of a lowercased section name in the render order."""
    return SECTION_RENDER_ORDER.index(name_lower.capitalize())


def _starts_fence(line: str) -> bool:
    """Return True when ``line`` opens or closes a fenced code block.

    Support both backtick and tilde fences; the parser only needs a
    conservative fence toggle, not full CommonMark fence matching.
    """
    return _FENCE_START_RE.match(line.lstrip()) is not None


def _group_fragments(
    paths: list[Path],
) -> tuple[OrderedDict[str, list[str]], list[tuple[Path, str]]]:
    """Group valid fragments by section (lowercased keys, render-order
    sorted). Returns ``(grouped, malformed)`` where ``malformed`` is a
    list of ``(path, reason)``."""
    grouped: dict[str, list[str]] = {section: [] for section in VALID_SECTIONS}
    malformed: list[tuple[Path, str]] = []
    for path in paths:
        section_or_none, body_or_reason = _classify_fragment(path)
        if section_or_none is None:
            malformed.append((path, body_or_reason))
            continue
        grouped[section_or_none].append(body_or_reason)
    ordered: OrderedDict[str, list[str]] = OrderedDict()
    for section in sorted(VALID_SECTIONS, key=_section_render_index):
        if grouped[section]:
            ordered[section] = grouped[section]
    return ordered, malformed


def _read_changelog(changelog_path: Path) -> str:
    if not changelog_path.is_file():
        raise SystemExit(
            f"changelog_fragments: CHANGELOG.md not found at {changelog_path}"
        )
    return changelog_path.read_text(encoding="utf-8")


def _split_changelog_around_unreleased(text: str) -> tuple[str, str, str]:
    """Split CHANGELOG.md into ``(head, unreleased_block, tail)``.

    ``head`` is everything up to and including the ``## [Unreleased]``
    line. ``unreleased_block`` is the content between that header and
    the next release header. ``tail`` is everything from the next
    release header onward.

    Release headers match ``## [<something>]``. A bare ``## ``-prefixed
    line that is NOT a release header (e.g. inside a fenced example
    in a fragment body) is NOT mistaken for one (hstack#254 HIGH 1).

    Raises if no ``## [Unreleased]`` heading is present.
    """
    lines = text.splitlines(keepends=True)
    unreleased_idx = _find_unreleased_index(lines)
    next_release_idx = _find_next_release_index(lines, unreleased_idx + 1)
    head = "".join(lines[: unreleased_idx + 1])
    if next_release_idx is None:
        return head, "".join(lines[unreleased_idx + 1 :]), ""
    return (
        head,
        "".join(lines[unreleased_idx + 1 : next_release_idx]),
        "".join(lines[next_release_idx:]),
    )


def _find_unreleased_index(lines: list[str]) -> int:
    """Index of the ``## [Unreleased]`` line; raises when there is none."""
    for i, line in enumerate(lines):
        if line.rstrip() == UNRELEASED_HEADER:
            return i
    raise SystemExit(
        f"changelog_fragments: no '{UNRELEASED_HEADER}' heading found in CHANGELOG.md; "
        "add the heading manually before running --collect or --release."
    )


def _find_next_release_index(lines: list[str], start: int) -> int | None:
    """Index of the first release header at or after ``start``, skipping fenced code."""
    in_fence = False
    for i in range(start, len(lines)):
        line = lines[i]
        if _starts_fence(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if _RELEASE_HEADER_RE.match(line):
            return i
    return None


def _existing_section_blocks(unreleased_block: str) -> OrderedDict[str, str]:
    """Parse the existing ``### <Section>`` blocks inside the
    [Unreleased] region. Returns ``section_title -> block body`` (no
    heading line, trailing blank lines stripped). Sections appear in
    on-disk order so manual layouts are preserved (hstack#254 MEDIUM 2).

    Fenced ``### …`` lines are part of the section body, NOT new
    headings (hstack#254 MEDIUM 1) — without this guard, fragments
    documenting templates with fenced ``### Foo`` lines would split
    into a fake section on the next ``--collect``.
    """
    blocks: OrderedDict[str, str] = OrderedDict()
    current_section: str | None = None
    current_lines: list[str] = []
    in_fence = False
    for line in unreleased_block.splitlines(keepends=True):
        if _starts_fence(line):
            in_fence = not in_fence
            if current_section is not None:
                current_lines.append(line)
            continue
        if not in_fence and line.startswith("### "):
            if current_section is not None:
                blocks[current_section] = "".join(current_lines).rstrip() + "\n"
            current_section = line.removeprefix("### ").rstrip()
            current_lines = []
            continue
        if current_section is None:
            # Pre-section content — preserved by ``_preamble`` instead.
            continue
        current_lines.append(line)
    if current_section is not None:
        blocks[current_section] = "".join(current_lines).rstrip() + "\n"
    return blocks


def _preamble(unreleased_block: str) -> str:
    """Lines after the [Unreleased] header but before any ### Section.
    Preserved verbatim so manual notes are not destroyed by --collect.
    Mirrors ``_existing_section_blocks``'s fenced-code tracking.
    """
    out_lines: list[str] = []
    in_fence = False
    for line in unreleased_block.splitlines(keepends=True):
        if _starts_fence(line):
            in_fence = not in_fence
            out_lines.append(line)
            continue
        if not in_fence and line.startswith("### "):
            break
        out_lines.append(line)
    return "".join(out_lines)


def _render_unreleased(
    preamble: str,
    existing_sections: OrderedDict[str, str],
    new_groups: OrderedDict[str, list[str]],
) -> str:
    """Combine existing section bodies with new fragment groups.

    Existing sections render in their ON-DISK order (hstack#254 MEDIUM
    2). New fragment bodies are appended within the matching section.
    Sections that exist ONLY in fragments are appended at the end in
    SECTION_RENDER_ORDER.
    """
    rendered_chunks = _merge_section_chunks(existing_sections, new_groups)
    if not rendered_chunks:
        # Empty Unreleased: just preamble, no section headers. Keep
        # the existing convention of a single blank line after the
        # header.
        return preamble if preamble else "\n"
    return _join_rendered_sections(preamble, rendered_chunks)


def _merge_section_chunks(
    existing_sections: OrderedDict[str, str],
    new_groups: OrderedDict[str, list[str]],
) -> list[tuple[str, list[str]]]:
    """Pair each section title with its body chunks: on-disk sections first, then fragment-only ones."""
    new_remaining: OrderedDict[str, list[str]] = OrderedDict(
        (k, list(v)) for k, v in new_groups.items()
    )
    rendered_chunks: list[tuple[str, list[str]]] = []
    for title, body in existing_sections.items():
        chunks: list[str] = []
        existing_body = body.rstrip()
        if existing_body:
            chunks.append(existing_body)
        section_lower = title.lower()
        if section_lower in new_remaining:
            for fragment_body in new_remaining[section_lower]:
                chunks.append(fragment_body.rstrip())
            del new_remaining[section_lower]
        if chunks:
            rendered_chunks.append((title, chunks))

    for section_lower in sorted(new_remaining, key=_section_render_index):
        chunks = [body.rstrip() for body in new_remaining[section_lower]]
        if chunks:
            rendered_chunks.append((section_lower.capitalize(), chunks))
    return rendered_chunks


def _join_rendered_sections(preamble: str, rendered_chunks: list[tuple[str, list[str]]]) -> str:
    """Render the preamble followed by one ``### <title>`` block per section."""
    parts: list[str] = []
    if preamble:
        parts.append(preamble.rstrip("\n"))
        if not parts[-1].endswith("\n\n"):
            parts.append("\n")
    else:
        parts.append("\n")
    for title, chunks in rendered_chunks:
        parts.append(f"### {title}\n")
        joined = "\n".join(chunks)
        parts.append(joined.rstrip("\n") + "\n\n")
    return "".join(parts)
