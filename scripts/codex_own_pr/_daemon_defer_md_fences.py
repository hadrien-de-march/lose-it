# Source part of ``_daemon_orchestrate_defer``: the tracker-identity fields and the code-fence / code-span
# Markdown grammar.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_bodies import findings_heading
    from codex_own_pr._daemon_defer_md_spans import _code_span_ranges
    from codex_own_pr._daemon_defer_signoff import _SIGNOFF_CODE_SPAN_PATTERN, _signoff
    from codex_own_pr._daemon_orchestrate_defer import _MODE_SPECS

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


# ---- tracker identity ------------------------------------------------
#
# THE PREDICATE. A discovered ``gh issue list`` row is THIS deferral's tracker
# -- the issue this producer must REUSE rather than file beside -- iff ALL FOUR
# of the following hold. Nothing else in this module may decide the question:
# every one of the five hstack#1566 review findings was a site that answered
# PART of it on its own and disagreed with another site about the rest.
#
#   1. STATE is OPEN. A CLOSED tracker is a RESOLVED one; re-pointing it at
#      current-head findings would attach them to an issue whose body describes
#      the old, already-fixed ones (hstack#1104).
#   2. It carries a TRACKER LABEL. ``deferred-medium`` is this contract's own
#      label and stands alone. The legacy ``codex:fix`` name is ALSO the label
#      of the separate, manually-applied auto-fixer feature, so it is accepted
#      only TOGETHER with a tracking-issue body shape (clause 2b) -- a label
#      alone is not identity, and reuse OVERWRITES the body, so adopting an
#      ordinary ``codex:fix`` bug report destroys an unrelated issue.
#   2b. TRACKING-ISSUE BODY SHAPE, for a legacy-label-only row: the
#      ``## Source <severity> findings`` heading ``build_tracking_issue_body``
#      writes. Derived from that ONE builder (a parity test pins every mode
#      against it), never hand-enumerated.
#   3. Its body records THIS HEAD in an anchored ``**Source SHA:**`` FIELD,
#      bounded-matched (7-40 hex, either a prefix of the other). A field READ,
#      not a substring test: a substring test rejects a valid ABBREVIATED stamp
#      and accepts a foreign tracker that merely QUOTES ours mid-sentence.
#   4. Its TITLE cross-links the parent (``#<parent>``) -- the SAME check
#      ``_assert_issue_exists_and_crosslinks_parent`` runs before the merge, via
#      the SAME function, so acceptance is a strict SUBSET of what that gate
#      accepts. Without it a stamped tracker with no parent reference could be
#      adopted and body-refreshed, and would then fail the pre-merge assertion
#      on EVERY retry -- a permanent wedge. Title-INDEPENDENT (hstack#1516)
#      means independent of the exact title string THIS producer would generate;
#      it never meant independent of the parent the tracker belongs to, and all
#      six observed duplicate pairs were titled ``... from #<parent>: <what>``.
#
# Discovery serves the predicate and must not quietly narrow it: every row of
# every page is validated (a malformed row REFUSES, naming repo/query/index),
# and a page whose completeness would have DECIDED the predicate is refused when
# it FILLS its window rather than read as exhaustive. Symmetrically, discovery
# must not quietly WIDEN a refusal either: a saturated page from a merely
# CORROBORATING query decides nothing, so it cannot veto an exhaustive label
# enumeration that already proved no row qualifies.
#
# ``medium_defer_watchdog`` judges the same trackers post-merge and imports the
# primitives below, so the two sites cannot drift on what a Source-SHA field is
# or on what a well-formed row is. It adds finding-record matching and omits
# clause 4 deliberately (hstack#1517, DECIDED option B); it never merges, so it
# has no cross-link gate to stay a subset of.

_TRACKING_ISSUE_SOURCE_SHA_RE = re.compile(
    r"(?mi)^\*\*Source SHA:\*\*\s*`([0-9a-f]{7,40})`\s*$"
)
# The findings-section heading of a tracking-issue body, DERIVED from the ONE
# producer of it (``findings_heading``) over the modes that exist -- the exact
# strings ``build_tracking_issue_body`` can emit and nothing else. This is the
# deferral-specific SHAPE clause 2b requires of a legacy-labelled row, and
# clause 2b is the whole reason an ordinary ``codex:fix`` bug report is not
# adoptable. A matcher WIDER than the producer therefore hands the producer a
# stranger's issue to body-overwrite: the retired ``^## Source \S+ findings$``
# accepted ``## Source: findings``, ``## Source repro findings`` and every other
# heading no mode writes (hstack#1566 review HIGH). Built from the builder so
# adding a mode cannot leave the two out of step in either direction.
_TRACKING_ISSUE_FINDINGS_HEADING_RE = re.compile(
    "(?m)^(?:{})[ \t]*$".format(
        "|".join(
            sorted({
                re.escape(findings_heading(spec.severity_uc))
                for spec in _MODE_SPECS.values()
            })
        )
    )
)
# A fenced code block OPENS on 3+ backticks or tildes at up to 3 spaces of
# indent, and CLOSES on a line of at least as many of the SAME character. Text
# inside is a DEMONSTRATION, never a declaration.
# An opening or closing code fence (CommonMark 4.5): 3+ backticks or tildes,
# indented at most three spaces. WHICH of the two a matching line is depends on
# the fence already open, so that judgement lives in ``_fence_opener`` and
# ``_closes_fence`` rather than in this pattern; the watchdog imports both, so
# the producer and the watchdog read fences by ONE grammar.
_CODE_FENCE_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})(?P<rest>.*)$")
# A CLOSING fence may carry NOTHING but whitespace after its marker. CommonMark
# is explicit: an info string is allowed on the opener only. Reusing the opener
# pattern to close therefore ended the block on ```` ```not-a-closer ````, which
# is an ordinary line INSIDE a fenced example -- so everything below it became
# visible to the heading check, and an unrelated open ``codex:fix`` issue that
# merely demonstrated the tracker shape could be adopted and body-overwritten
# (hstack#1566 review HIGH).

def _fence_opener(line: str) -> str | None:
    """The fence run this line OPENS, or ``None`` when it opens none.

    CommonMark 4.5 forbids a backtick in a BACKTICK fence's info string,
    precisely so a paragraph that begins with an inline code span --
    ``` ```closing_symbol``` is None on the first fill ``` -- stays prose. Reading
    that line as a fence hid every heading after it through the end of the body:
    in the watchdog the severity section over-collected and a duplicate tracker
    was filed (hstack#1526); in the producer a tracker whose body began with such
    a span lost its visible identity fields, so discovery rejected it and filed
    the duplicate it exists to prevent (round-45 review of hstack#1566). A TILDE
    fence carries no such restriction: its info string may hold backticks and
    tildes alike (measured with the /markdown API, 2026-08-21).
    """
    match = _CODE_FENCE_RE.match(line)
    if match is None:
        return None
    run, info = match.group("fence"), match.group("rest")
    if run[0] == "`" and "`" in info:
        return None
    return run


def _closes_fence(line: str, open_fence: str) -> bool:
    """Whether ``line`` closes the fence ``open_fence`` opened.

    The closing run must use the SAME character, be at least as long as the
    opener, and carry no info string -- only spaces and tabs, which are ignored.
    Its indentation is independent of the opener's (CommonMark allows up to three
    spaces on either), which is why nothing here compares the two. The indent
    CommonMark then strips from the block's CONTENT does not matter to a caller
    that only asks which lines a fence covers.
    """
    match = _CODE_FENCE_RE.match(line)
    if match is None:
        return False
    run, info = match.group("fence"), match.group("rest")
    return run[0] == open_fence[0] and len(run) >= len(open_fence) and not info.strip(" \t")


# CommonMark line endings are LF, CRLF and CR -- and nothing else. ``str.splitlines``
# also breaks on form feed, vertical tab, NEL, the ASCII separators and the
# Unicode line/paragraph separators, which Markdown renders INSIDE a line;
# splitting on them and rejoining with "\n" manufactured the line starts the
# line-anchored field regexes then matched, so ``text\f## Source MEDIUM
# findings\f**Source SHA:** ...`` read as a tracker (round-32 review of
# hstack#1566). Every line split in the identity pipeline goes through here.
_MARKDOWN_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")


def _markdown_lines(text: str, *, keepends: bool = False) -> list[str]:
    """``text`` split on Markdown line endings only; like ``str.splitlines`` otherwise."""
    pieces = _MARKDOWN_LINE_RE.findall(text)
    return pieces if keepends else [piece.rstrip("\r\n") for piece in pieces]


# A same-line code span: operator_signoff's grammar (verified against GitHub
# there) MINUS its ``|`` exclusion. The sign-off scanner leaves a pipe-bearing
# run unstripped because inside a TABLE CELL the pipe ends the cell before
# the closer; here the question is only whether a ``<`` inside the run is a
# tag, and treating it as literal is the hiding direction either way -- a
# span GitHub forms (``` `<code>|` ``` outside a table, measured 2026-08-21:
# the bare ``</code>`` after it is a kind-7 opener) was read as a real tag and
# exposed the heading (round-52 review of hstack#1566).
_LINE_CODE_SPAN_RE = re.compile(_SIGNOFF_CODE_SPAN_PATTERN.replace(r"[^\r\n|]", r"[^\r\n]"))
if _LINE_CODE_SPAN_RE.pattern == _SIGNOFF_CODE_SPAN_PATTERN:
    # A bare ``assert`` here died with no context when the grammar came from a
    # module that satisfied the attribute check but is not the sign-off scanner
    # (round-69 review of hstack#1566): name what was expected and where it
    # came from, like every other refusal on this path.
    raise ImportError(
        f"the operator_signoff grammar loaded from {getattr(_signoff, '__file__', '<unknown location>')} "
        "does not carry the table-cell exclusion this module strips from its code-span pattern, so it is "
        "not the sign-off scanner this package shares its Markdown grammar with"
    )


# A ``<`` preceded by an ODD number of backslashes is escaped, so CommonMark
# renders it as literal text and it opens no tag: ``\\<code>`` is the characters
# ``<code>``, and a later bare ``</code>`` is therefore a STRAY closer that opens
# a type-7 block (measured 2026-08-21). The pairing counted the escaped opener as
# real, paired the closer with it, and exposed a heading GitHub keeps inside that
# block (round-73 review of hstack#1566).
_ESCAPED_TAG_RE = re.compile(r"(\\+)<")


def _defang_escaped_tags(text: str) -> str:
    """Every backslash-ESCAPED ``<`` becomes a space, so no reader below sees a tag there.

    Length-preserving: the escape and the ``<`` become two spaces, so offsets the
    span pairing computed on this text stay valid. Runs of backslashes are read
    by parity -- ``\\\\<code>`` is an escaped BACKSLASH followed by a real tag.
    """

    def replace(match: re.Match[str]) -> str:
        backslashes = match.group(1)
        if len(backslashes) % 2 == 0:
            return match.group(0)
        return backslashes[:-1] + "  "

    return _ESCAPED_TAG_RE.sub(replace, text)


def _defang_tags_in_code_spans(text: str) -> str:
    """Every ``<`` inside a same-line code span becomes a space, so no reader sees a tag there.

    `` `<code>` `` is literal text GitHub renders as code; the HTML-block walk,
    the tag-pairing counter and the nesting-aware parser all read raw text and
    took it for an open tag -- pairing a later bare ``</code>`` with it and
    then swallowing the rest of the body as an unclosed block (round-43
    review of hstack#1566). Only the ``<`` goes: the span's other text -- the
    canonical Source-SHA value lives in one -- stays where the field regex
    reads it.
    """
    defanged = _LINE_CODE_SPAN_RE.sub(lambda span: span.group(0).replace("<", " "), text)
    # A span that CROSSES a line ending is a span too: `` `example``, newline,
    # ``<code>``, newline, ``end` `` renders as one code span and the tag in it
    # is literal (measured 2026-08-21; round-61 review of hstack#1566 -- the
    # nesting parser took it for an open tag and hid the rest of the body).
    pieces: list[str] = []
    cursor = 0
    for start, end in _code_span_ranges(defanged):
        pieces.append(defanged[cursor:start])
        pieces.append(defanged[start:end].replace("<", " "))
        cursor = end
    pieces.append(defanged[cursor:])
    return "".join(pieces)


def _outside_code_fences(body: str) -> str:
    """``body`` with every fenced code block removed.

    A heading inside a fence is an EXAMPLE of the tracking-issue shape, not a
    claim to be one. Searching the raw Markdown could not tell the two apart, so
    an ordinary ``codex:fix`` bug report that merely DEMONSTRATED
    ``## Source MEDIUM findings`` in a fence satisfied the identity check — and
    the caller then body-overwrote that stranger's issue (hstack#1566 review
    HIGH). Losing a real heading to an unclosed fence is the SAFE direction: the
    issue is simply not adopted, which costs a duplicate tracker rather than
    destroying someone else's writing.

    Deliberately a DENYLIST of fenced spans rather than an allowlist of
    "prose-looking" lines: an allowlist has to enumerate every construct that
    can hide a heading and silently adopts whatever it forgot.

    Fences are only ONE way to hide a heading; see ``_visible_identity_text``
    for the whole denylist.
    """

    out: list[str] = []
    fence: str | None = None
    for line in _markdown_lines(body):
        if fence is None:
            fence = _fence_opener(line)
            if fence is not None:
                # One EMPTY line stands where the block was: a fence ends the
                # paragraph before it and the text after it starts a new one,
                # so ``Preamble`` + fence + ``**Source SHA:** ...`` must not read
                # as one paragraph once the fence is gone (round-42 review of
                # hstack#1566; GitHub renders the stamp as its own paragraph).
                out.append("")
                continue
            out.append(line)
            continue
        if _closes_fence(line, fence):
            fence = None
    return "\n".join(out)
