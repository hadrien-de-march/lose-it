"""Split out of medium_defer_watchdog to keep both under the size cap (#1489); medium_defer_watchdog
re-exports these names.
"""

from __future__ import annotations

import re

import yaml

from codex_own_pr._daemon_orchestrate_defer import (
    OrchestrateDeferError,
)
from codex_own_pr._mdw_config import (
    _ATX_HEADING_RE,
    _FINDING_RECORD_RE,
    _LEADING_CITATION_RE,
    _SEVERITY_CITATION_RE,
    _TRACKER_FINDINGS_FOOTER_RE,
    _TRACKING_SEVERITY_HEADING_RE,
    _atx_heading_text,
    _fence_mask,
    _opens_bullet,
    _verdict_severity_header,
    _without_declared_counts,
)


def _markdown_sections(
    body: str,
    *,
    opener: re.Pattern[str],
    opener_level: int,
    closing_level: int,
) -> list[tuple[re.Match[str], str]]:
    """Split ``body`` into the sections ``opener`` starts, with their contents.

    A section ends at the next ATX heading whose level is at most
    ``closing_level`` and which is not inside a fenced code block, or at the end
    of the body. It STARTS at a heading of exactly ``opener_level`` whose parsed
    TEXT matches ``opener`` — text rather than raw line, so an indented heading or
    one carrying a closing hash run opens the section it names instead of merely
    ending the previous one.

    Line-based rather than one look-ahead because the facts that decide a
    boundary — the heading's LEVEL, its indentation, and whether a fence covers
    it — are not expressible together in the regex the boundary used to be
    (``(?=^#{1,3} |\\Z)``, which read ``#### Evidence`` as ordinary prose and
    appended it to the preceding finding record, hstack#1526).

    Container-relative indentation is deliberately NOT modelled: a heading
    indented past its enclosing list item's content column renders as a heading
    in that item, and reading it as four-space indented code here merely
    over-collects, which costs a visible duplicate rather than a dropped finding.
    Tracking it would need the block parser this module exists to avoid.

    ``closing_level`` is per layout, not a constant: the canonical
    ``## Source <mode> findings`` wrapper legitimately CONTAINS the ``### HIGH``
    /``### MEDIUM``/``### LOW`` structural headings ``_findings_blocks`` emits,
    so only an H1/H2 ends it, while a hand-filed ``### MEDIUM (1)`` section holds
    bullets alone and any deeper heading starts prose that is not a finding.
    """
    sections: list[tuple[re.Match[str], str]] = []
    opened: re.Match[str] | None = None
    collected: list[str] = []
    for line, in_fence in zip(body.splitlines(), _fence_mask(body), strict=True):
        heading = None if in_fence else _ATX_HEADING_RE.match(line)
        if heading is None or len(heading.group("hashes")) > closing_level:
            if opened is not None:
                collected.append(line)
            continue
        if opened is not None:
            sections.append((opened, "\n".join(collected)))
        starts_section = len(heading.group("hashes")) == opener_level
        opened = opener.match(_atx_heading_text(heading)) if starts_section else None
        collected = []
    if opened is not None:
        sections.append((opened, "\n".join(collected)))
    return sections


def _medium_policy_from_config(config_text: str, *, source: str) -> bool:
    """Read the exact pre-merge policy with the authoritative YAML loader.

    PyYAML is the same parser used by ``hstack.config.load_config`` and thus
    honors anchors, aliases, merge keys, flow mappings, and quoted keys.  The
    default changed in v0.11.78: an older rendered base with no explicit key
    was advisory, while v0.11.78+ is strict.  Deriving that default from the
    base-owned ``hstack_version`` prevents a current upgrade from
    retroactively manufacturing trackers for valid historical merges.
    """

    loaded = _config_mapping(config_text, source=source)
    default_blocks = _default_medium_blocks(loaded, source=source)
    review = loaded.get("review")
    if review is None:
        return default_blocks
    if not isinstance(review, dict):
        raise OrchestrateDeferError(
            f"{source} top-level review must be a mapping, got {type(review).__name__}"
        )
    value = review.get("medium_blocks_merge", default_blocks)
    if type(value) is not bool:
        raise OrchestrateDeferError(
            f"{source} review.medium_blocks_merge must be YAML true or false, got {value!r}"
        )
    return value


def _config_mapping(config_text: str, *, source: str) -> dict[str, object]:
    try:
        loaded = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        raise OrchestrateDeferError(f"could not parse {source} as YAML: {exc}") from exc
    if not isinstance(loaded, dict):
        raise OrchestrateDeferError(
            f"{source} must be a top-level YAML mapping, got {type(loaded).__name__}"
        )
    return loaded


def _default_medium_blocks(loaded: dict[str, object], *, source: str) -> bool:
    """The policy default the base's own ``hstack_version`` implies (strict from v0.11.78)."""
    raw_version = loaded.get("hstack_version")
    if not isinstance(raw_version, str):
        raise OrchestrateDeferError(
            f"{source} hstack_version must be a non-empty semantic-version string"
        )
    version_match = re.fullmatch(
        r"v?(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?",
        raw_version.strip(),
    )
    if version_match is None:
        raise OrchestrateDeferError(
            f"{source} has invalid hstack_version {raw_version!r}; cannot derive "
            "the historical MEDIUM-policy default"
        )
    version = tuple(int(part) for part in version_match.groups())
    return version >= (0, 11, 78)


def _verdict_finding_count(verdict_body: str, section: str) -> int:
    return int(_verdict_severity_header(verdict_body, section)["count"])


def _citation_count(block: str) -> int:
    """Count the findings a block cites: one per ``- `` bullet that opens with a
    bracketed run.

    POSITION identifies a citation. Nothing else can. ``[Makefile]`` opens a real
    finding and ``[int]`` is a type parameter, and the two are byte-identical in
    isolation — so any rule that inspects the bracket's CONTENTS is inferring
    something it cannot observe, and will be wrong on some input.

    Scanning the whole block was that inference in its widest form: every
    bracketed run counted, so a quoted Python type annotation — which IS
    bracketed prose — inflated the count. On KLLM #810 a MEDIUM quoting
    ``Mapping[str, str]`` scored two citations against one declared finding, and
    the watchdog aborted blaming a complete review for being truncated
    (hstack#1572). ``list[int]``, ``dict[str, Any]``, ``Optional[X]`` and
    ``Sequence[T]`` all trip the same way.

    Narrowing the inference to a SHAPE test — count an off-leading bracket when
    it carries a path separator or a trailing ``:<line>`` — was the first fix
    here, and review round 1 produced its counterexample immediately:
    ``Literal["read/write"]`` carries a slash. So does ``Annotated[str,
    "a/b"]``. Sharpening further just moves the counterexample; the inference is
    deleted instead.

    That makes this count provably equal to ``len(_finding_records(block))``:
    there a bullet is the first ``-`` line and each one opening with a bracket,
    and it returns ``None`` unless EVERY bullet matches ``_FINDING_RECORD_RE``. The comparison in
    :func:`_validated_finding_records` is kept against BOTH so the mismatch
    diagnostic keeps naming both numbers, and so the structural invariant is
    asserted rather than assumed.

    Nothing detectable is lost. Every truncation shape is caught by the
    declared-vs-records comparison instead: a missing bullet lowers the record
    count, and a bullet that lost its ``- `` marker merges into its predecessor
    and lowers it too. What IS lost is the old rejection of a well-formed
    finding whose prose cites a second file — and that rejection was the same
    defect as #1572 wearing a different bracket, not a safety property.
    """

    count = 0
    for raw_line, fenced in zip(block.splitlines(), _fence_mask(block), strict=True):
        leading = None if fenced else _LEADING_CITATION_RE.match(raw_line.strip())
        if leading is not None and _SEVERITY_CITATION_RE.fullmatch(
            leading.group(1)
        ) is None:
            count += 1
    return count


def _finding_records(
    block: str, *, tolerate_placeholders: bool = False
) -> tuple[str, ...] | None:
    """Return each complete canonical finding record, or ``None``.

    Agent Review findings are canonical Markdown bullets whose first token is
    a ``[path:line]`` citation. Requiring one and only one citation per record
    gives the watchdog a deterministic count. Returning the full normalized
    bullet, rather than only its citation, also makes the finding description
    part of tracker identity: a correct file:line paired with unrelated prose
    is not authoritative evidence that codex-fix received the defect.

    ``_findings_blocks`` is the canonical producer. When its mode covers more
    than one configured severity it emits exact ``### HIGH|MEDIUM|LOW``
    headings, even if only one configured section is non-empty. Those headings
    are structural delimiters, not finding prose, and are the only non-record
    lines accepted before a bullet.

    ``tolerate_placeholders`` is set ONLY for an existing tracker body. Legacy
    daemon-filed trackers created before the producer-side footer fix copied the
    raw verdict tail into their findings section: empty ``_None._`` severity
    markers under sections declared as ``(0)``, followed by the canonical
    publisher footer. The current daemon and watchdog producers emit neither,
    but tolerating both preserves idempotency for legacy trackers already on disk
    (parent #1448 produced daemon tracker #1459 and watchdog duplicate #1460).
    When tolerating, ``_None._`` markers are skipped and an unambiguous orphaned
    canonical footer ends the records. When a bullet is active, the phrase
    remains continuation prose because text alone cannot distinguish a real
    continuation from a legacy daemon's blank-line-stripped footer. Tracker
    identity resolves that ambiguity in ``_tracker_records_match_expected``
    against authoritative verdict records.
    The verdict-validation path (``_validated_finding_records``) leaves this
    ``False`` so a corrupt
    ``### MEDIUM (1)`` section carrying both ``_None._`` and a finding still fails
    closed; unknown non-record prose fails closed in either mode.
    """

    nonempty_lines = [line.strip() for line in block.splitlines() if line.strip()]
    if nonempty_lines == ["_None._"]:
        return ()
    # An ordinary line after the section is fenced only while a fence stays open: a cut proposal (hstack#5112).
    if not tolerate_placeholders and _fence_mask(block + "\nend of findings")[-1]:
        cause = "current-head Agent Review findings section ends inside an open code fence (records=-1); first line: "
        raise OrchestrateDeferError(cause + repr(nonempty_lines[0][:160]))
    records = _collect_finding_records(block, tolerate_placeholders=tolerate_placeholders)
    if records is None:
        return None
    if _citation_count(block) != len(records):
        return None
    return tuple(records)


def _collect_finding_records(block: str, *, tolerate_placeholders: bool) -> list[str] | None:
    """The bullet records of ``block`` in order; ``None`` on any line that is not a record."""
    records: list[str] = []
    current: list[str] = []
    raw_lines = block.splitlines()
    # A fenced line (a fix proposal's snippet or prompt) is its finding's text, never a bullet or a
    # heading: a diff line opening with ``-`` is code (hstack#5102). Before any bullet it is orphaned.
    fenced = _fence_mask(block)
    for line_index, raw_line in enumerate(raw_lines):
        line = raw_line.strip()
        if not line or (tolerate_placeholders and not fenced[line_index] and line == "_None._"):
            continue
        if not fenced[line_index] and _TRACKING_SEVERITY_HEADING_RE.fullmatch(line) is not None:
            if current:
                records.append("\n".join(current))
                current = []
            continue
        if not fenced[line_index] and _opens_bullet(line, inside=bool(current)):
            if current:
                records.append("\n".join(current))
            if not _is_finding_bullet(line):
                return None
            current = [line]
            continue
        if not current:
            # Any orphaned prose — and any orphaned line at all in strict
            # (verdict) mode — is malformed and fails closed, except a
            # legacy tracker's trailing canonical footer, which ends the records.
            if _orphan_line_ends_records(line, raw_lines[line_index + 1:], tolerate_placeholders):
                break
            return None
        current.append(line)
    if current:
        records.append("\n".join(current))
    return records


def _is_finding_bullet(line: str) -> bool:
    finding_match = _FINDING_RECORD_RE.fullmatch(line)
    return finding_match is not None and _SEVERITY_CITATION_RE.fullmatch(finding_match.group(1)) is None


def _orphan_line_ends_records(line: str, following: list[str], tolerate_placeholders: bool) -> bool:
    return (
        tolerate_placeholders
        and _TRACKER_FINDINGS_FOOTER_RE.match(line) is not None
        and not any(candidate.strip() for candidate in following)
    )


def _without_final_tracker_footer(block: str) -> str:
    """Return an alternate tracker view without a final publisher line."""

    lines = block.splitlines(keepends=True)
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index].strip()
        if not line:
            continue
        if _TRACKER_FINDINGS_FOOTER_RE.match(line) is not None:
            return "".join(lines[:index])
        break
    return block


def _tracker_record_parses(block: str) -> tuple[tuple[str, ...], ...]:
    """Every valid reading of a tracker findings block, most literal first.

    Legacy daemon trackers written before the producer-side footer fix removed
    blank lines while copying the final LOW section, making the publisher footer
    byte-indistinguishable from a legitimate final finding continuation. Both
    readings are returned so the caller can accept EITHER (identity) and report
    the literal one (diagnostics) from a single parse contract.

    A third reading leaves out the prose a hand-filed tracker writes after its
    last finding (``_without_trailing_prose``). It too is offered BESIDE the
    literal reading, never instead of it, because text alone cannot tell that
    prose from a finding whose own text runs on after a blank line.
    """

    parses = []
    block = _without_declared_counts(block)
    readings = (block, _without_final_tracker_footer(block), _without_trailing_prose(block))
    for candidate in dict.fromkeys(readings):
        records = _finding_records(candidate, tolerate_placeholders=True)
        if records is not None:
            parses.append(records)
    return tuple(parses)


def _without_trailing_prose(block: str) -> str:
    """``block`` cut where an unindented paragraph follows its LAST finding.

    hstack#3718: tracker #3699 was hand-filed with a bare bullet, then its own
    "Planned fix:" paragraph and a "Parent:" line, under no heading.
    ``_finding_records`` reads every line after a bullet as that bullet's
    continuation, so the prose joined the record, the exact match against the
    verdict failed, and the watchdog filed duplicate #3718 beside the fixed and
    closed #3699. Markdown ends a list item at a blank line followed by an
    unindented paragraph, which is where this cuts. Only after the last finding
    bullet, so prose between two findings stays as strict as before; a heading,
    an indented line or a fenced line never opens the cut.
    """

    lines = block.splitlines()
    fenced = _fence_mask(block)
    bullets = [i for i, line in enumerate(lines) if not fenced[i] and _FINDING_RECORD_RE.match(line.strip())]
    if not bullets:
        return block
    cut = next(
        (i for i in range(bullets[-1] + 1, len(lines)) if not fenced[i] and _opens_prose_paragraph(lines, i)),
        None,
    )
    return block if cut is None else "\n".join(lines[:cut]).rstrip("\n")


def _opens_prose_paragraph(lines: list[str], index: int) -> bool:
    """Whether ``lines[index]`` is unindented, non-heading, non-finding text right after a blank line."""

    line = lines[index]
    return (
        not lines[index - 1].strip()
        and bool(line.strip())
        and not line[0].isspace()
        and not line.startswith("#")
        and _FINDING_RECORD_RE.match(line.strip()) is None
    )


def _unwrap_code_span(description: str) -> str:
    """A finding description with one symmetric backtick wrapper removed.

    Agent Review renders a finding's text inside a double-backtick code span and
    the canonical producers copy it verbatim; a hand-filed tracker typically
    carries the same sentence without the wrapper, because that is what the
    rendered comment shows a reader. Same finding, different bytes.

    One wrapper, and only a symmetric one: an inner span is part of the finding
    text. Stripping is a NORMALISATION, not a parse — the identical transform
    runs on both sides, so a description that merely begins and ends with a
    backtick is reduced the same way wherever it came from.
    """

    stripped = description.strip()
    for fence in ("``", "`"):
        if (
            len(stripped) > 2 * len(fence)
            and stripped.startswith(fence)
            and stripped.endswith(fence)
        ):
            return stripped[len(fence) : -len(fence)].strip()
    return stripped
