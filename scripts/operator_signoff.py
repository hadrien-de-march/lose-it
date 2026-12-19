#!/usr/bin/env python3
"""Verify that an asserted operator sign-off is backed by a real operator action.

Why this exists (hstack#1427)
-----------------------------
``DESIGN_CONFLICT`` findings are user-decision escalations: per CLAUDE.md they
"require a user decision — do NOT silently patch", resolved by explicit operator
sign-off in the PR thread. Until now that sign-off was **prose**: an agent typed
"the operator authorized this" into a PR body or comment and the assertion was
indistinguishable from a real one. Two confirmed forgeries (QTP #4871, #4927)
were self-certified by the very agent the gate exists to constrain.

The hard constraint
-------------------
Every agent authenticates with the operator's own ``gh`` credentials on the
operator's own machine, and the CI runner executes as the same UID. Therefore
**every signal reachable through that token is forgeable by an agent**: a
comment, a label, a PR review, an Environment approval, a repo variable. This
module deliberately does NOT pretend otherwise, and does not use any of them.

What this module actually provides
----------------------------------
An *asymmetric* obligation, not a claim of tamper-proofness:

* Making an authorization claim is a **passive sentence** today.
* After this gate, an unbacked claim is a **loud, named merge refusal**, and
  forging it requires producing a valid signature under a namespace + payload
  bound to (repo, PR, head SHA, complete live claim set) with a key the base
  branch designates as the operator's.

The gate's true strength is therefore exactly the **custody of the signing key**
— nothing more. This module verifies the signature honestly and reports what it
verified; it makes no claim about who can reach the key. See
``docs/operator_signoff.md`` for the custody ladder and the residual risk at
each rung.

Design properties
-----------------
* **Additive tightening only.** A verified sign-off never *clears* a
  ``DESIGN_CONFLICT`` block — that block stays absolute. This module only adds a
  new refusal: asserting operator authority without proof. Widening the
  DESIGN_CONFLICT gate is an operator policy decision, not this module's.
* **No signature cost until a claim is made.** A claim-free PR does not resolve
  the signer trust root or perform signature verification. The final merge
  boundary still refreshes every mutable PR prose surface and fails closed when
  that coverage is unavailable; this is the cost of proving the claim set did
  not change before the merge request.
* **Base-owned trust root.** The merge gate reads the allowed-signers file
  through GitHub's Git object API at the PR's exact ``baseRefOid``, never from
  the PR or a mutable local ref, so a PR cannot enroll its own signing key.
* **Replay-bound.** The signed payload commits to repo + PR number + head SHA +
  the complete claim set, so a genuine sign-off cannot be replayed onto a
  different PR, onto new code, or onto broader prose added on the same head.
* **Fail closed, loudly.** Every refusal names the PR, the head SHA, the claim's
  location, and the specific missing/invalid element.

Output contract
---------------
* ``verify``: exit 0 when no claim needs backing OR every claim is backed by a
  verified record. Exit 1 on any unbacked/invalid claim (diagnostic on stderr).
  Exit 2 on an operational failure (missing ``ssh-keygen``, unreadable input).
* ``sign``: exit 0; prints the record block to paste into the PR thread.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from html import unescape
from html.entities import html5
from html.parser import HTMLParser
from pathlib import Path
from typing import IO, NamedTuple, NoReturn, Optional

# ssh-keygen signature namespace. Domain-separates operator sign-off signatures
# from every other use of the same key (git commit signing uses "git"), so a
# signature harvested from another context can never be replayed as a sign-off.
SIGNATURE_NAMESPACE = "hstack-operator-signoff"

PAYLOAD_VERSION = "hstack-operator-signoff/v2"

# has-claims exit code for "evaluated cleanly, NO claim present". Deliberately
# not 0 (claim present) and not 1 (Python's default for an uncaught/pre-main
# failure): a distinct sentinel keeps a crash from being read as "no claim →
# skip verification" (a fail-open). See _cmd_has_claims.
NO_CLAIMS_EXIT_CODE = 10

# The allowed-signers file, ALWAYS read from the base ref (never the PR).
ALLOWED_SIGNERS_PATH = ".hstack/operator_allowed_signers"

# Verification is a security boundary: resolving this program through the
# agent-controlled PATH would let a stub self-attest arbitrary signatures.
# Both supported runner platforms install OpenSSH at this system-owned path.
SSH_KEYGEN_PATH = Path("/usr/bin/ssh-keygen")


def _fenced_block_pattern(info: str, content: str, fence: str) -> str:
    """Return a CommonMark backtick-or-tilde fence pattern with a payload.

    Closing fences may be longer than their opener, but never shorter. Giving
    each compiled expression its own fence and fence-character groups keeps
    record and signature searches independent while enforcing both that
    rendering rule and matching delimiter characters.
    """
    fence_char = f"{fence}_char"
    return (
        rf"^[ ]*(?P<{fence}>(?P<{fence_char}>[`~])"
        rf"(?P={fence_char}){{2,}})[ \t]*{re.escape(info)}[ \t]*\r?\n"
        rf"(?P<{content}>.*?)\r?\n"
        rf"^[ ]*(?P={fence})(?P={fence_char})*[ \t]*$"
    )


_RECORD_RE = re.compile(
    _fenced_block_pattern("operator-signoff", "fields", "record_fence"),
    re.DOTALL | re.MULTILINE,
)
_SIGNATURE_RE = re.compile(
    _fenced_block_pattern("operator-signoff-signature", "sig", "signature_fence"),
    re.DOTALL | re.MULTILINE,
)
_SIGNOFF_MARKER_RE = re.compile(
    r"^[ ]{0,3}<!-- hstack:operator-signoff:v2 -->[ \t]*(?:\r?\n|$)",
    re.MULTILINE,
)
_APPROVE_FIELD_RE = re.compile(
    r"^\s*decision\s*:\s*approve\s*$",
    re.IGNORECASE | re.MULTILINE,
)

# A conditional or future approval claims nothing: "if the operator approves", "once the user has approved",
# "until the operator authorizes". Without this, "ETA: same day as the fix merges, if the operator approves" refused
# a merge (#3505). It applies only to the present tense and the "has" form, which is how a future approval is
# written, and those are the matches the pattern names ``future``. A simple past after the same words still asserts
# the approval: "drops the record once the operator approved the merge" says it happened. "after" and "before" are
# not condition words here. The condition is read from the text BEFORE a ``future`` match (_claims_in_prose), not
# by a lookbehind: Python's lookbehind is fixed-width, so "if the\noperator approves", wrapped by Markdown, or a
# double space, escaped it (review of #3631).
_CONDITION_BEFORE = re.compile(r"\b(?:if|when|once|until|unless)\s+(?:the\s+)?$", re.IGNORECASE)
_AUTHORIZING = "(?:authoriz|approv|sanction|bless|green-?light)"


def _authorized_by(who: str) -> re.Pattern[str]:
    """``who`` approved (any context), or ``who`` approves / has approved (group ``future``; see above)."""
    return re.compile(
        rf"\b(?:the\s+){{0,1}}{who}\s+{_AUTHORIZING}ed\b"
        rf"|(?P<future>\b(?:the\s+){{0,1}}{who}\s+(?:has\s+{_AUTHORIZING}ed|{_AUTHORIZING}es)\b)",
        re.IGNORECASE,
    )


def _is_conditional(prose: str, match: re.Match[str]) -> bool:
    """A ``future`` match right after a condition word (any whitespace, line breaks included) claims nothing."""
    return bool(match.groupdict().get("future")) and bool(_CONDITION_BEFORE.search(prose[: match.start()]))


# Assertions that the operator has ALREADY authorized/approved something.
#
# Deliberately excludes requests for a decision ("USER DECISION REQUIRED"),
# which are the sanctioned escalation and carry no claim of authority. Scanned
# only against prose with code spans stripped, so documentation, quoted examples,
# and the sign-off record itself never self-trigger.
_CLAIM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        # Every PR surface is agent-authored through the operator's own GitHub
        # identity. First-person prose is therefore no stronger than saying
        # "the operator approved": it must carry the same signature proof.
        "first-person-authorized",
        re.compile(
            r"(?<!can )(?<!may )(?<!could )(?<!should )(?<!would )"
            r"(?<!will )(?<!do )(?<!did )(?<!if )(?<!when )"
            r"\bI(?:(?:\s+have|[\u2019']ve)\s+|\s+)"
            r"(?:(?:explicitly|hereby|personally)\s+)*(?:do\s+)?"
            r"(?:authoriz(?:e|ed)|approv(?:e|ed)|sanction(?:ed)?|"
            r"bless(?:ed)?|green[\s-]?(?:light(?:ed)?|lit)|sign(?:ed)?[\s-]off)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "operator-authorized",
        _authorized_by("operator"),
    ),
    (
        "user-authorized",
        _authorized_by("user"),
    ),
    (
        "operator-signed-off",
        re.compile(
            r"\b(?:operator|user)\s+(?:has\s+)?signed[\s-]off\b",
            re.IGNORECASE,
        ),
    ),
    (
        "per-operator-decision",
        re.compile(
            r"\bper\s+(?:the\s+)?(?:operator|user)(?:'s)?\s+"
            r"(?:approval|authoriz(?:ation|ed)|decision|direction|sign[\s-]?off)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "signoff-obtained",
        re.compile(
            r"\b(?:operator|user)\s+(?:approval|authoriz(?:ation)|sign[\s-]?off)\s+"
            r"(?:was\s+|is\s+|has\s+been\s+)?(?:obtained|received|granted|given|confirmed)\b",
            re.IGNORECASE,
        ),
    ),
    # NOTE (hstack#1483): a "with-operator-approval" pattern —
    #   r"\bwith\s+(?:explicit\s+)?(?:operator|user)\s+(?:approval|authoriz(?:ation)|sign[\s-]?off)\b"
    # — was deliberately REMOVED, not overlooked. Across the last-150-PR corpus it fired
    # one true positive ("...updated the scope with explicit operator sign-off (chosen in
    # chat)") and one false positive ("update the stated scope/changelog with operator
    # sign-off" — a reviewer RECOMMENDING that authorization be obtained, #1480). The two
    # differ only in grammatical MOOD (assertion vs instruction), which no regex separates
    # without a verb lexicon. Since #1485 a false positive is dischargeable only by SIGNING
    # a record asserting decision=approve for something never approved — strictly worse than
    # the rare missed assertion, and it trains meaningless signing. The claim set is
    # non-exhaustive by design ("I have operator approval" already matches nothing), and the
    # strong assertion shapes stay covered by first-person-authorized / operator-authorized /
    # passive-by-operator / per-operator-decision / signoff-obtained.
    (
        # PASSIVE voice: "this was approved BY the operator". The active-voice
        # patterns above miss it entirely, and it is the most natural way to
        # phrase the claim without writing "the operator approved" — so omitting
        # it would leave a trivially-reachable hole.
        "passive-by-operator",
        re.compile(
            r"\b(?:approv|authoriz|sanction|bless|green-?light|sign(?:ed)?[\s-]?off)"
            r"(?:ed|es)?\s+by\s+(?:the\s+)?(?:operator|user)\b",
            re.IGNORECASE,
        ),
    ),
)

_FENCE_OPEN_RE = re.compile(r"^(?P<indent> {0,3})(?P<fence>`{3,}|~{3,})(?P<info>[^\r\n]*)$")
_LIST_ITEM_RE = re.compile(r"^ {0,3}(?:[-+*]|\d{1,9}[.)])[ \t]+")
# A comment body longer than this cap leaves the comment in place; if it hides a
# claim, the renderer backstop in ``find_claims`` catches it. The cap is counted in
# characters and spans line endings, exactly as the ``re.DOTALL`` scan it replaces.
_HTML_COMMENT_OPEN = "<!--"
_HTML_COMMENT_CLOSE = "-->"
_HTML_COMMENT_MAX_BODY = 2000
# cmark-gfm decodes a numeric character reference of AT MOST 8 digits and prints
# anything longer literally, escaping its ampersand. Measured against GitHub's own
# /markdown renderer, decimal and hex alike: 8 digits (``&#00000036;``,
# ``&#x00000024;``) come back as a dollar sign; 9 come back as
# ``&amp;#000000036;`` — visible text, not a character.
#
# Python's ``html.unescape`` draws the line somewhere else entirely, which cost
# this gate twice (hstack#1535). It DECODES a 9-digit reference GitHub shows
# literally, so the fast path saw a backtick the reader never does — a phantom
# code-span delimiter that can pair with a real one and strip visible prose,
# hiding a claim. And past 4300 digits it does not decode at all but RAISES
# ``ValueError`` from ``int()``, which propagated out of ``HTMLParser`` and
# crashed the gate; since guarded-gh-pr-merge fails closed on any rc other than
# 0 or 10, one such reference in a PR body made that PR permanently unmergeable
# through the sanctioned path.
#
# The digit count is only half the divergence. CommonMark requires the
# TERMINATING SEMICOLON on every entity reference; Python's HTML5 parser treats
# it as optional. Measured on the same oracle: ``&#96 x``, ``&#x60 x``,
# ``&amp x``, ``&gt x``, ``&lt x`` and ``&nbsp x`` all come back with the
# ampersand escaped — visible text — while ``html.unescape`` turns them into a
# backtick, an ampersand, ``>``, ``<`` and U+00A0. Each is the same phantom
# delimiter as the over-long case, and the backtick one hides a claim outright:
# ``&#96 The operator approved this change.` `` reaches the scanner as a code
# span whose contents are stripped.
#
# Normalizing to the renderer's rule fixes all of it — including the structural
# clause stated with ``_STRUCTURAL_CHARACTERS`` below: the ampersand is escaped
# exactly as GitHub escapes it, so a reference the renderer does not turn into
# that character reaches the scanner as literal text and no ``int()`` is ever
# attempted on it.
_MAX_DECODED_NUMERIC_REFERENCE_DIGITS = 8
# Every reference shape ``html.unescape`` will act on — numeric or named, with
# the semicolon optional. Which of the two readings applies is decided by
# ``_github_decodes_reference``, not by this pattern.
_ENTITY_REFERENCE_RE = re.compile(r"&(?:#(?:[0-9]+|[xX][0-9a-fA-F]+)|[A-Za-z][A-Za-z0-9]*);?")
_MAX_UNICODE_CODEPOINT = 0x10FFFF
# GFM decodes a reference during INLINE parsing, i.e. after every delimiter has
# already been found, so a character that arrives that way is text on GitHub and
# can never open a code span, quote a line, or wrap a link — while this pipeline
# ran its source-syntax passes over decoded text and would. ``&#96;The operator
# approved this change.&#96;`` is the demonstration: the oracle renders that as a
# paragraph with two VISIBLE backticks and no code element, and the fast path
# deleted the claim between them as a code span.
#
# Keeping such a reference literal is the fail-closed reading. Literal text can
# neither delete surrounding prose nor invent a delimiter, so the scanner can
# only over-report, and reproducing the glyph a reader sees is the render
# backstop's job, not this path's.
#
# WHICH characters those are is DERIVED from the strip pipeline itself, in
# ``_STRUCTURE_PATTERN_DELIMITERS`` below, rather than enumerated from memory
# here: a hand-kept list is only as complete as the last person to read the
# patterns, and it already cost a round by omitting the image-opening ``!`` that
# the link patterns match with ``(?<!!)``.
#
# The refusal covers the INLINE passes only. No refusal could cover a BLOCK pass,
# because a decoded character changes block structure by COMPLETING a construct
# rather than by being a delimiter (``&#100;`` -> ``d`` -> ``<div>``); the block
# passes are instead run on undecoded source, exactly as GFM orders them. See
# ``_decode_references``.


def _github_decodes_reference(reference: str) -> bool:
    """True when cmark-gfm turns ``reference`` into a character, as Python does.

    An unterminated reference is never decoded by the renderer. A terminated
    NUMERIC one agrees only up to ``_MAX_DECODED_NUMERIC_REFERENCE_DIGITS``.

    A terminated NAMED one agrees only when the name is real. An INVALID name
    that merely starts with a legacy entity is where the two part company, and
    it is the shape that hides a claim: GitHub renders ``&quotfoo;`` literally
    while ``html.unescape`` reads the legacy ``&quot`` prefix and emits a double
    quote, which opens a quoted span that ``_QUOTED_SPAN_RE`` then strips along
    with the visible prose inside it. ``html.entities.html5`` is the same list
    cmark-gfm validates against, verified on the live ``/markdown`` oracle for
    ``&quotfoo;``, ``&ampfoo;``, ``&ltfoo;``, ``&notit;`` and ``&nbspx;``
    (literal on both sides of the fix) against ``&quot;``, ``&amp;`` and
    ``&frac12;`` (decoded by both).

    A terminated numeric one must also resolve to ITS OWN codepoint. Python maps
    0x80-0x9F through Windows-1252, so ``&#147;``/``&#148;`` become typographic
    quotes where the oracle emits U+FFFD, and a claim wrapped in that invented
    pair was stripped as reported speech — the same hiding shape as
    ``&quotfoo;``, reached numerically.

    Either kind is refused when the character it produces is one this scanner
    would then read as Markdown syntax (``_STRUCTURAL_CHARACTERS``), which the
    renderer never does with a decoded character.
    """
    if not reference.endswith(";"):
        return False
    if not reference.startswith("&#"):
        named = html5.get(reference[1:])
        return named is not None and not (_STRUCTURAL_CHARACTERS & set(named))
    digits = reference[2:-1].lstrip("xX")
    if len(digits) > _MAX_DECODED_NUMERIC_REFERENCE_DIGITS:
        return False
    codepoint = int(digits, 16 if reference[2] in "xX" else 10)
    if codepoint > _MAX_UNICODE_CODEPOINT:
        return False
    character = chr(codepoint)
    return unescape(reference) == character and character not in _STRUCTURAL_CHARACTERS


# Match a complete run of N backticks and an exactly matching closing run.
# Both boundary assertions are load-bearing: without them the regex engine can
# backtrack and accept the first N ticks of a longer delimiter, even though
# CommonMark leaves mismatched runs visible as prose.
#
# The old
# ``r"`[^`\n]*`"`` handled ONLY single-backtick spans: against ``` ``foo`` ```
# it matched the empty content between the first two backticks and left `foo`
# exposed to the claim scanner — so quoting a forged assertion in a
# double-backtick span (the natural way to quote text containing a backtick)
# falsely tripped the gate.
#
# The content class tempers against a MAXIMAL run of exactly N — not against any
# backtick at all. CommonMark closes a span on an equal-length run, so a span may
# legitimately carry longer or shorter runs inside it, and ``r"```"`` inside a
# single-backtick span is ordinary prose in this repo. Rejecting those spans did
# not merely lose the span: the unmatched opener re-paired with the NEXT span's
# delimiter, and every word between them was deleted as "code". A live
# authorization claim sitting in that gap became invisible to the gate while
# GitHub still rendered it as plain visible prose — a claim-hiding bypass of the
# forgery path this module exists to close, reachable by accident in any PR that
# quotes a fence.
#
# A code span also cannot outlive its paragraph, so it must not run past a
# paragraph boundary. CommonMark parses in two phases: block structure FIRST,
# inline spans WITHIN a block. So an opener never reaches a closer in a different
# block, and text GitHub renders as a heading, list, break, or HTML block is
# visible prose the gate must scan — not code the span swallowed.
#
# A paragraph ends at a blank line OR at any line that begins a paragraph-
# interrupting construct with no blank line at all. Both are spelled out below as
# negative lookaheads on the content class, in every GFM line-ending form (LF,
# CRLF, lone CR — an LF-only guard leaves CRLF documents exposed).
#
# Soundness (hstack#1483, operator decision B): the lookaheads stop the content
# at a boundary, so every span the regex forms lies within one block — exactly
# the spans GitHub forms. An opener that cannot close within its block fails and
# the engine re-pairs it downstream, but that re-pairing respects the SAME
# boundaries, so it can only ever form another in-block span, never one that
# swallows a claim across a boundary. (This is why a denylist is sound where the
# earlier ALLOWLIST was not: the allowlist refused to cross a lone backtick —
# which is NOT a block start — so its opener re-paired forward THROUGH a claim.
# A denylist crosses everything that is not a real interrupter, matching GitHub.)
#
# The interrupter grammar is the load-bearing part and must match GFM's block
# starts exactly; each omission is a silent bypass. Verified against GitHub's own
# renderer over an adversarial battery in
# ``tests/test_operator_signoff_code_span_fidelity.py``. Notable subtleties:
#   * thematic breaks are 3+ of ONE character — ``-*_`` is not one;
#   * a setext underline (``===`` for H1, ``---`` for H2) ends the paragraph;
#   * an ordered list interrupts a paragraph only when it starts at ``1``;
#   * a bullet with no text (``-`` at line end) is still a list item;
#   * HTML interrupts only for block types 1-6 — a bare ``<span>`` (type 7) does
#     NOT, so it must not appear in the set or it strips visible prose as code;
#   * a type-1 name needs a boundary after it — ``<pre>`` interrupts, ``<presto>``
#     does not;
#   * GFM tag names are case-insensitive, so ``<DIV>`` interrupts like ``<div>``.
_LINE_ENDING = r"(?:\r\n|\r|\n)"
_EOL = r"(?=\r|\n|$)"
# GFM HTML block type 6: a fixed set of block-level tag names whose open/close
# tag begins a block that interrupts a paragraph. Type 7 (any other tag) does
# not interrupt, so it is deliberately absent.
_HTML_BLOCK_TYPE6_TAGS = (
    r"address|article|aside|base|basefont|blockquote|body|caption|center|col"
    r"|colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure"
    r"|footer|form|frame|frameset|h[1-6]|head|header|hr|html|iframe|legend|li"
    r"|link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|section"
    r"|source|summary|table|tbody|td|tfoot|th|thead|title|tr|track|ul"
)
# ``(?i:...)`` scopes case-insensitivity to the HTML tag names only — the rest of
# the grammar (backticks, digits, ``#``) is case-agnostic already.
# A GFM table delimiter row (``--- | ---``, optional leading/trailing pipe and
# ``:`` alignment markers) turns the paragraph line above it into a table header,
# so it interrupts the paragraph. It must contain at least one pipe — otherwise a
# bare ``---`` would match here instead of as a thematic break (same visible
# effect, but this keeps the two constructs distinct).
_TABLE_DELIMITER = (
    r"\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|[ \t]*(?::?-+:?[ \t]*)?"
)
# ``(?i:...)`` scopes case-insensitivity to the HTML tag names only — the rest of
# the grammar (backticks, digits, ``#``) is case-agnostic already.
_PARAGRAPH_INTERRUPT_BODY = (
    r"#{1,6}(?:[ \t]|" + _EOL + r")"  # ATX heading
    # A backtick fence whose info string contains a backtick is NOT a fence
    # (GFM forbids backticks in a backtick-fence info string); a tilde fence has
    # no such rule. Without the guard such a line stopped the span early and
    # exposed real code as prose.
    r"|(?:`{3,}(?![^\r\n]*`)|~{3,})"  # fenced code
    r"|(?:\*[ \t]*){3,}" + _EOL +  # thematic break of *
    r"|(?:-[ \t]*){3,}" + _EOL +  # thematic break of - (with optional spaces)
    r"|(?:_[ \t]*){3,}" + _EOL +  # thematic break of _
    r"|=+[ \t]*" + _EOL +  # setext H1 underline of =
    r"|" + _TABLE_DELIMITER + _EOL +  # GFM table delimiter row
    r"|-+[ \t]*" + _EOL +  # setext H2 underline of - (any length, no inner space)
    # A list item interrupts a paragraph only when NON-empty, so content is
    # required after the marker. An empty ``-`` is still caught above as a setext
    # underline; an empty ``+``/``*`` correctly does not interrupt.
    r"|[-+*][ \t]+\S"  # bullet list with content
    r"|1[.)][ \t]+\S"  # ordered list starting at 1, with content
    r"|>"  # blockquote
    r"|<(?:(?i:script|pre|style|textarea)(?=[ \t>]|\r|\n|$)"  # HTML type 1
    r"|!--|\?|![A-Za-z]|!\["  # HTML types 2-5
    r"|/?(?i:" + _HTML_BLOCK_TYPE6_TAGS + r")(?:[ \t]|/?>|" + _EOL + r"))"  # type 6
)
# The code span itself, matched CONSERVATIVELY (hstack#1483 round 7 -> option 1):
# it is stripped only when BOTH delimiters sit on the SAME line and the content
# holds no ``|``. GitHub pairs backticks within a single line and within a single
# table cell; a run whose closer is only reachable by crossing a line ending or a
# ``|`` cell boundary is NOT a span GitHub forms, so we leave it in place and SCAN
# it. This is sound by construction: the only residual error is a genuine
# multi-line or pipe-bearing inline code span being scanned (a false positive —
# noise — never a hidden claim). It replaces the rounds 1-6 attempt to enumerate
# every block interrupter inside a single-line lookahead, which structurally could
# not track table cells, raw-HTML block interiors, or attribute paragraph breaks.
_CODE_SPAN_PATTERN = (
    r"(?<!`)(?P<run>`+)(?!`)"
    r"(?:"
    r"(?!(?<!`)(?P=run)(?!`))"  # stop at the closing run of exactly this length
    r"[^\r\n|]"  # same line only, and never across a ``|`` table-cell boundary
    r")*?"
    r"(?<!`)(?P=run)(?!`)"
)
# An inline HTML tag is an atom: CommonMark parses it in the same left-to-right
# inline pass as code spans, so a backtick INSIDE a tag (e.g. an attribute value
# ``title="`"``) is part of the tag, NOT a code-span delimiter. Matching code
# spans on raw text without this treated that attribute backtick as an opener and
# re-paired it with a later delimiter, deleting the claim between them
# (hstack#1483 round 4). The two are therefore scanned in ONE combined pass so
# leftmost-match precedence decides which a given position is — exactly what
# GitHub does: a code opener that precedes a tag consumes the tag as code text
# (``\`x <span> y\``), while a tag that precedes a code opener consumes its own
# interior backticks (``<span title="\`"> \`y\``).
_HTML_ATTR = (
    r"(?:\s+[A-Za-z_:][A-Za-z0-9_.:-]*"
    r"(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))?)"
)
# CommonMark inline HTML is six forms, and EVERY one can carry a backtick that
# must not open a code span. Open/close tags are the common case; the other four
# (comment, processing instruction, declaration, CDATA) were each a bypass until
# added, because their interior backtick re-paired across a following claim
# (hstack#1483 round 6). ``_strip_html_comments`` strips comments earlier,
# but the comment arm here is kept so the atom set is the complete six.
# An autolink (``<https://…>`` or ``<user@host>``) is the other inline atom, and
# its body admits a backtick (URIs and email local-parts both allow one), so it
# too must be consumed whole or that backtick opens a span across a later claim
# (hstack#1483 round 6). With autolinks the inline-atom set is complete: the six
# raw-HTML forms above plus these two are every CommonMark inline construct whose
# interior is not code-span territory.
# ``[^\x00-\x20\x7f<>]`` — CommonMark bars only ASCII controls, space, ``<`` and
# ``>`` from an absolute-URI autolink. ``\s`` also excludes Unicode spaces such as
# U+00A0, which GitHub keeps INSIDE the URI, so the ``\s`` form stopped short and
# missed the autolink — leaving an interior backtick to open a span across a later
# claim (hstack#1483 round 7).
_URI_AUTOLINK = r"<[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\x00-\x20\x7f<>]*>"
_EMAIL_AUTOLINK = (
    r"<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9]"
    r"(?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*>"
)
_HTML_INLINE_TAG = (
    r"(?:<[A-Za-z][A-Za-z0-9-]*" + _HTML_ATTR + r"*\s*/?>"  # open tag
    r"|</[A-Za-z][A-Za-z0-9-]*\s*>"  # closing tag
    # ``{0,2000}?`` caps each greedy scan: an unbounded ``[\s\S]*?`` rescans to
    # EOF at every unclosed opener, which is O(n^2) on adversarial ``<?<?...`` /
    # ``<!--<!--...`` input (hstack#1483 round 8). An atom longer than the cap is
    # left unmatched; any claim it would have hidden is caught by the renderer
    # backstop in ``find_claims``.
    r"|<!--[\s\S]{0,2000}?-->"  # comment
    r"|<\?[\s\S]{0,2000}?\?>"  # processing instruction
    r"|<![A-Za-z][\s\S]{0,2000}?>"  # declaration (e.g. <!DOCTYPE html>)
    r"|<!\[CDATA\[[\s\S]{0,2000}?\]\]>"  # CDATA section
    r"|" + _URI_AUTOLINK +  # absolute-URI autolink
    r"|" + _EMAIL_AUTOLINK + r")"  # email autolink
)
# One combined scanner. A code-span match is replaced with a space; an HTML-tag
# match is left in place for ``_visible_html_text`` to handle, having only served
# to keep its interior backticks from opening a span.
_INLINE_TOKEN_RE = re.compile(
    r"(?P<html>" + _HTML_INLINE_TAG + r")"
    r"|(?P<code>" + _CODE_SPAN_PATTERN + r")"
)


def _strip_html_comments(text: str) -> str:
    """Remove every ``<!-- ... -->`` whose body fits ``_HTML_COMMENT_MAX_BODY``.

    Byte-for-byte what ``re.sub(r"<!--.{0,2000}?-->", "", text, flags=re.DOTALL)``
    produced, because a lazy bounded body simply selects the FIRST closer within the
    cap -- which ``str.find`` locates directly, at C speed and without backtracking.

    The regex form was linear only in the sense that the cap bounded each rescan: it
    still walked up to 2000 characters at EVERY unclosed ``<!--``, so ``"<!--" *
    40000`` cost ~80M engine steps and blew the 2 s adversarial budget
    ``test_the_regex_fast_path_is_not_quadratic_on_unclosed_openers`` pins (#1487
    left main red on it). This walk is linear OUTRIGHT: ``closer`` caches the first
    closer at or after ``closer_from`` and both only ever move forward, so the scans
    cover disjoint stretches of ``text``. A closer that is absent from the whole
    remaining text ends the walk at once -- no later opener could reach one either.
    """
    out: list[str] = []
    pos = 0  # start of the not-yet-emitted tail
    search = 0  # where the next opener is looked for
    closer = -1  # first closer at or after ``closer_from``; -1 while uncached
    closer_from = 0
    while True:
        start = text.find(_HTML_COMMENT_OPEN, search)
        if start < 0:
            break
        body = start + len(_HTML_COMMENT_OPEN)
        if closer < body:
            closer = text.find(_HTML_COMMENT_CLOSE, max(body, closer_from))
            if closer < 0:
                break
            closer_from = body
        if closer - body <= _HTML_COMMENT_MAX_BODY:
            out.append(text[pos:start])
            pos = closer + len(_HTML_COMMENT_CLOSE)
            search = pos
            closer = -1
            closer_from = pos
        else:
            search = start + 1
    out.append(text[pos:])
    return "".join(out)


def _strip_inline_code(text: str) -> str:
    """Remove inline code spans, honouring HTML tags as atoms (hstack#1483).

    Defangs the tag starts BETWEEN atoms in the same walk. Doing it as a second
    ``_INLINE_TOKEN_RE`` pass instead cost ~1.7x on the adversarial unclosed-opener
    input the fast path is budgeted against (#1483 round 8), and this pass already
    knows exactly which ``<`` began an atom — see ``_defang_unformable_tag_starts``
    for why the ones that did not must not reach ``HTMLParser``.
    """
    parts: list[str] = []
    cursor = 0
    for match in _INLINE_TOKEN_RE.finditer(text):
        parts.append(_defang_tag_starts(text[cursor : match.start()]))
        parts.append(" " if match.group("code") is not None else match.group(0))
        cursor = match.end()
    parts.append(_defang_tag_starts(text[cursor:]))
    return "".join(parts)
# A ``<tag ...>`` whose ``>`` is only reachable ACROSS a blank line is not a tag:
# CommonMark ends the paragraph at the blank line, so GitHub renders the ``<`` and
# everything after it as visible prose. Python's HTMLParser has no paragraph model
# and would swallow the whole construct as one multi-line tag, dropping a
# second-paragraph claim as attribute text (``<span title="x\n\nCLAIM">`` —
# hstack#1483 round 7).
_TAG_START_RE = re.compile(r"<(?:/?[A-Za-z]|[!?])")
_BLANK_LINE_RE = re.compile(_LINE_ENDING + r"[ \t]*" + _LINE_ENDING)


def _defang_blank_line_crossing_tags(text: str) -> str:
    """Neutralize each ``<`` whose closing ``>`` is reachable only past a blank line.

    Such a ``<`` does not begin a tag GitHub forms, so defanging it to a space
    lets the HTML extractor render the following prose as visible instead of
    eating it as attribute text. Neutralizing only ever WIDENS what is scanned, so
    it can never hide a claim.

    Linear by construction. A per-``<`` regex lookahead (``<(?=...[^>]*?BLANK)``)
    is O(n^2) on adversarial ``<a<a<a...`` — each ``<`` rescans to the far blank
    line (hstack#1483 round 7 ReDoS). Instead, precompute the next blank-line and
    next ``>`` positions in one backward pass each, then decide every tag-start in
    O(1): it crosses iff its next blank line precedes its next ``>``.
    """
    if "<" not in text or _BLANK_LINE_RE.search(text) is None:
        return text
    n = len(text)
    is_blank = bytearray(n)
    for match in _BLANK_LINE_RE.finditer(text):
        is_blank[match.start()] = 1
    next_blank = [n] * (n + 1)
    next_gt = [n] * (n + 1)
    for i in range(n - 1, -1, -1):
        next_blank[i] = i if is_blank[i] else next_blank[i + 1]
        next_gt[i] = i if text[i] == ">" else next_gt[i + 1]
    out = list(text)
    changed = False
    for match in _TAG_START_RE.finditer(text):
        i = match.start()
        if next_blank[i + 1] < next_gt[i + 1]:
            out[i] = " "
            changed = True
    return "".join(out) if changed else text


def _blank_tag_start(match: "re.Match[str]") -> str:
    """Blank the ``<`` of a tag start, keeping the rest of the match and the length."""
    return " " + match.group(0)[1:]


def _defang_tag_starts(chunk: str) -> str:
    """Blank every tag start in a region known to contain no inline-HTML atom."""
    return _TAG_START_RE.sub(_blank_tag_start, chunk) if "<" in chunk else chunk


def _defang_unformable_tag_starts(text: str) -> str:
    """Neutralize each ``<`` that begins no inline-HTML atom GitHub would form.

    ``HTMLParser`` re-scans forward from EVERY ``<`` looking for a tag end, and its
    tolerant attribute grammar marches over any plausible attribute text, so a body
    of ``<`` that never complete costs O(n) per ``<``. Measured on the production
    ``/usr/bin/python3`` 3.9 at 60 kB: ``'<a x="' * 10000`` 26.8 s, ``'<a x=y ' *
    10000`` 61.6 s, ``'<a<a<a<' * 10000`` 18.5 s — and EVERY PR comment reaches this
    parser before the merge gate can proceed, so a few maximum-size comments stall
    it (#1487 round-24 HIGH).

    Capping the attribute arms — the fix the finding proposed — would not have
    helped: the arms are already linear here (the same 60 kB through
    ``_INLINE_TOKEN_RE`` is 17 ms), and the WORST input above uses no quoted
    attribute at all. The cost is the parser, not the grammar.

    So decide with the grammar and spare the parser: ``_INLINE_TOKEN_RE`` already
    recognizes exactly the inline atoms GitHub forms, in linear time, with every
    unbounded scan capped. A ``<`` that starts no atom cannot open a tag, so defang
    it and the parser has nothing to scan from. Deciding with the SAME expression
    the stripper uses is also what keeps the two from drifting apart.

    Defanging only ever WIDENS what is scanned — an interior becomes visible prose
    instead of attribute text — so it can never hide a claim.
    """
    if "<" not in text:
        return text
    parts: list[str] = []
    cursor = 0
    for match in _INLINE_TOKEN_RE.finditer(text):
        parts.append(_defang_tag_starts(text[cursor : match.start()]))
        parts.append(match.group(0))
        cursor = match.end()
    parts.append(_defang_tag_starts(text[cursor:]))
    return "".join(parts)
# Markdown blockquotes are reported speech by construction — an incident report
# quoting a forgery is not the report asserting it. CommonMark permits paragraph
# continuation lines to omit the leading ``>`` (a "lazy continuation"), so a
# line-local regex is insufficient: ``> Incident report:\nThe operator approved``
# is one quoted paragraph, not a live approval after a one-line quote. It asks the
# SAME question the span guard does — "does this line end the paragraph?" — so it
# shares the same interrupter grammar rather than keeping a second copy that
# drifts (the drift hstack#1483 round 3 found).
_BLOCKQUOTE_MARKER_RE = re.compile(r"^ {0,3}>[ \t]?(?P<content>.*)$")
_BLOCKQUOTE_LAZY_INTERRUPT_RE = re.compile(
    r"^ {0,3}(?:" + _PARAGRAPH_INTERRUPT_BODY + r")"
)
# Likewise a quoted span: `asserts "the operator authorized X"` REPORTS the
# assertion, it does not make it. Straight and curly pairs, single line only, so
# an unbalanced quote cannot swallow the rest of the document.
#
# Trade-off, stated: an agent could wrap a real claim in quotes to dodge the
# scanner. That buys it nothing — a dodged claim is an UNCLAIMED authorization,
# and the pre-existing DESIGN_CONFLICT block (untouched here) still refuses the
# merge. This module closes the FORGED-claim path, and residual risk #2 in the
# PR description already states that not-claiming is not closed. Weighed against
# that: without this, every incident report, postmortem, and this very PR
# description blocks its own merge — a gate that cries wolf gets disabled.
_QUOTED_SPAN_RE = re.compile(r"\"[^\"\n]*\"|“[^”\n]*”")
# Preserve the visible label of ordinary Markdown links before removing inline
# formatting delimiters. Claim matching must see what a reviewer sees:
# ``The **operator** approved`` and ``The [operator](...) approved`` are the
# same assertion as their undecorated spelling, not scanner bypasses.
_INLINE_LINK_RE = re.compile(r"(?<!!)\[([^\]\n]+)\]\([^\n)]*\)")
_REFERENCE_LINK_RE = re.compile(r"(?<!!)\[([^\]\n]+)\]\[[^\]\n]*\]")
_REFERENCE_DEFINITION_RE = re.compile(r"(?m)^ {0,3}\[([^\]\n]+)\]:[ \t]*\S")
_SHORTCUT_REFERENCE_RE = re.compile(r"(?<!!)\[([^\]\n]+)\](?!\[|\()")
_MARKDOWN_DECORATION_RE = re.compile(r"[*_~]+")
# Every literal character read as SYNTAX by a pattern that runs AFTER references
# are decoded, paired with the pattern that reads it. ``_STRUCTURAL_CHARACTERS``
# is the union, and ``_github_decodes_reference`` refuses any reference that would
# produce one of them, so a decoded character can never take on the syntactic role
# the renderer denies it (see the comment above ``_ENTITY_REFERENCE_RE``).
#
# The AFTER is the whole scope, and it is deliberately SMALL: ``_visible_prose``
# decodes at ``_decode_references``, placed after every BLOCK pass, so only the
# five inline patterns below can see a decoded character. Block-code and fence
# stripping, the HTML-comment strip, the inline-token pass that handles code
# spans, autolinks and inline tags, the HTML extraction, and the blockquote strip
# all still see ``&#96;`` as the six source characters a reader would see, which
# is exactly what GitHub's own parser sees at the same stage. Those passes are at
# parity by construction and are deliberately NOT registered; registering them
# would refuse references that cannot influence them.
#
# That placement is load-bearing rather than incidental, because registration
# CANNOT protect a block pass: a decoded character does not have to BE a
# delimiter to change block structure, it only has to complete one. ``&#100;``
# produces ``d``, which is not syntax in any pattern here, yet ``<&#100;iv>``
# decoded before the blockquote pass became the paragraph-interrupting ``<div>``
# GitHub never forms (hstack#1535 review round 5). Enumerating the letters of
# every HTML block name is not a fix; running the block passes on undecoded
# source, as GFM does, is.
#
# The delimiters are transcribed from the patterns, not recalled: every entry is
# machine-checked against the compiled pattern by
# ``test_structural_characters_cover_every_pattern_delimiter``, and
# ``test_every_strip_pipeline_pattern_is_registered_or_deliberately_exempt``
# fails if a pattern is neither registered nor classified. Those tests, not this
# table, are what keep the set complete when a pattern grows a new delimiter or
# moves across the decode boundary. The verifier must import cleanly on the system
# interpreter (``/usr/bin/python3``, 3.9.6 on macOS), which has no ``re._parser``,
# so the parsing lives in the tests rather than here.
#
# ``_QUOTED_SPAN_RE`` runs after the decode and is still deliberately EXCLUDED,
# its exclusion pinned by its own test. It models what a reader SEES rather than
# Markdown source: a decoded quote is a quote on screen, so an incident report
# quoting a forgery is reported speech either way.
#
# The transcription covers each pattern's NON-ALPHANUMERIC literals, and the set
# is now WHOLLY derived from this table — no member is added by hand. A letter or
# digit is a word rather than a delimiter, and every pattern for which one COULD
# be syntax (the ordered-list ``1``, the HTML block names) is a block pass that
# now runs before the decode, so it needs no entry. ``_STRUCTURAL_CHARACTERS``
# holding no alphanumeric is therefore an invariant, pinned by
# ``test_no_alphanumeric_is_ever_asked_of_the_refusal_set``: the day one appears,
# a block pass has drifted back across the decode boundary.
_STRUCTURE_PATTERN_DELIMITERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_INLINE_LINK_RE, "\n!()[]"),
    (_REFERENCE_LINK_RE, "\n![]"),
    (_REFERENCE_DEFINITION_RE, "\t\n :[]"),
    (_SHORTCUT_REFERENCE_RE, "\n!([]"),
    (_MARKDOWN_DECORATION_RE, "*_~"),
)
_STRUCTURAL_CHARACTERS = frozenset(
    character for _, delimiters in _STRUCTURE_PATTERN_DELIMITERS for character in delimiters
)
# Unicode's Default_Ignorable_Code_Point property. GitHub renders these code
# points invisibly, so removing them makes the scanner evaluate the same words
# a reviewer sees instead of allowing ``oper<U+200B>ator`` to evade a claim
# pattern. The supplementary range includes tag characters and supplementary
# variation selectors.
_DEFAULT_IGNORABLE_RANGES = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
_HTML_RENDERED_BREAK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "details",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
    }
)
_HTML_NON_CLAIM_TAGS = frozenset({"blockquote", "code", "pre"})
# Elements GitHub PRESERVES whose text a reader does not read AT THAT POSITION in
# the surrounding run: a ruby annotation (``rt``) renders above the base text, a
# ruby fallback parenthesis (``rp``) is ``display:none`` wherever ruby is
# supported, and ``video`` fallback content shows only when the element cannot
# play. Splicing them into the flow puts foreign characters INSIDE a phrase the
# reader reads whole: ``<ruby>The op<rt>annotation</rt>erator</ruby>`` is read as
# "The operator" on the page while the naive node stream says
# "opannotationerator" and the gate saw no claim (hstack#1487 round-28 HIGH).
#
# This set is the answer to a SWEEP, not a patch for ruby. Every element was fed
# through the live ``POST /markdown`` oracle as ``The op<TAG>zz</TAG>erator``:
# ``script``/``style``/``textarea``/``iframe`` come back ESCAPED (the reader sees
# the literal tag text, so the naive stream is already right); ``template``,
# ``select``/``option``, ``bdi``, ``abbr``, ``caption``, ``legend``, ``label``,
# ``dialog``, ``noscript``, ``canvas``, ``object``, ``audio``, ``marquee``,
# ``meter``, ``progress``, ``output``, ``slot``, ``datalist``, ``optgroup``,
# ``rb`` and ``rtc`` are unwrapped or dropped by the sanitizer; ``kbd``, ``q``,
# ``samp``, ``var``, ``sup``, ``sub``, ``del``, ``ins`` and ``span`` survive but
# render INLINE, so the reader does read them in place. ``q`` adds quotation
# marks the stream lacks, which can only BREAK a phrase we join, never hide one.
_HTML_OUT_OF_FLOW_TAGS = frozenset({"rp", "rt", "video"})
# How one parse is assembled into the orders a reader could be looking at.
# ``joined`` is the naive node stream this module always used, kept FIRST and
# always present so this widening can only ADD detections, never drop one.
_HTML_READING_MODES = ("joined", "dropped", "separated")
# The ONLY HTML attributes GitHub's sanitizer preserves that a reviewer reads as
# visible text: ``title`` (a hover tooltip, kept on nearly every element) and
# ``alt`` (an image's replacement text). GitHub strips ``aria-*``, ``placeholder``,
# and ``data-*``; ``value``/``label``/``summary`` survive on a ``<span>`` but have
# no visible rendering there. So a forged claim visible to a reviewer can hide only
# in one of these two, and this set is complete (verified against GitHub's own
# ``/markdown`` renderer; hstack#1483 round 14).
_VISIBLE_TEXT_ATTRS = frozenset({"title", "alt"})
# ``dir`` values that can lay SIBLING BOXES out in reverse. Earlier rounds recorded
# that ``dir`` "sets only base direction, never the glyph order within a Latin run",
# which is true of a paragraph and FALSE of a table: GitHub preserves
# ``<table dir="rtl">``, and a browser then paints the columns right-to-left, so
# ``<td>approved this change.</td><td>The operator</td>`` is READ as "The operator
# approved this change." while the node stream has the two cells the other way and
# the gate saw nothing. Which boxes a direction reverses depends on the display type
# (table, flex, grid each differ), so this is refused for the same reason a bidi
# embedding is — computing it needs a layout engine, and guessing it is a fail-open.
# ``auto`` belongs here too: it takes its direction from the first strong character,
# which the author chooses. Any other value is left-to-right and needs no refusal.
_REORDERING_DIR_VALUES = frozenset({"rtl", "auto"})
# ...but ONLY where there are sibling boxes to reverse. hstack#1483 round 22 measured
# that ``<span dir="rtl">`` and ``<div dir="rtl">`` around one run of Latin leave the
# glyph order alone, and that finding stands: a direction reorders BOXES, not
# characters. So the refusal needs at least two box children under the directed
# element before it can have reordered anything, which leaves round 22's vectors
# (one text run, no box children) passing exactly as they did.
_DIR_REORDER_MIN_CHILDREN = 2


@dataclass
class _DirectionFrame:
    """An open element carrying a reordering ``dir``, and how many box children it
    has taken so far — the count that decides whether it could reorder anything."""

    label: str
    box_children: int = 0


class _VisibleHTMLTextParser(HTMLParser):
    """Collect claim-bearing rendered text while excluding code and quotes."""

    def error(self, message: str) -> NoReturn:
        """Answer a malformed-markup condition instead of inheriting an abstract stub.

        ``HTMLParser`` inherits ``ParserBase.error``, whose body is
        ``raise NotImplementedError("subclasses of ParserBase must override
        error()")``. A subclass that never defines it turns a RECOVERABLE parse
        condition into a bug report about our own class hierarchy — which is
        what hstack#1619 observed at the merge boundary: a PASS / findings=0 PR
        refused with ``ERROR: unexpected failure in operator_signoff:
        NotImplementedError(...)``, handing the operator a Python defect
        message instead of a cause.

        WHETHER THIS IS REACHABLE DEPENDS ON THE INTERPRETER, which is why the
        report could not be reproduced by hand. Measured on the CI host:

            /usr/bin/python3      3.9    ``_markupbase`` calls self.error() 10x
            homebrew python3.12   3.12   0x
            homebrew python3      3.14   0x

        CPython removed those call sites, but the merge gate resolves its
        interpreter from ``/usr/bin/python3`` (``resolve_nonshim_python``), so
        the gate can be running the one version that still reaches here while
        an interactive check on a newer python cannot. Deleting this override
        because "modern Python never calls it" would re-open the gap on exactly
        the interpreter that matters.

        Fails CLOSED, deliberately. ``OperatorSignoffError`` exits 2, which
        every caller treats as a hard error, so a surface whose markup cannot
        be parsed still REFUSES the merge — it just refuses with a cause
        instead of a traceback. Returning "no claim" here would be the one
        unacceptable outcome: a scanner that could not read the markup must
        never be read as having found nothing in it.
        """

        raise OperatorSignoffError(
            "HTML extraction failed on malformed markup: "
            f"{message}. The surface could not be parsed, so its claim status "
            "is UNDETERMINED and the merge is refused rather than assumed "
            "claim-free (hstack#1619)."
        )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[tuple[str, bool]] = []
        self.all_parts: list[tuple[str, bool]] = []
        self.attr_parts: list[str] = []
        self.suppressed_tags: list[str] = []
        self.out_of_flow_tags: list[str] = []
        self.reordering_dirs: list[str] = []
        self.dir_frames: list[_DirectionFrame] = []
        self.ambiguous_suppression = False

    def _open_direction(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Open a frame for a ``dir`` that could reverse the order of sibling boxes.

        Called AFTER the element has been counted against any enclosing frame, so a
        directed element is never counted as a box child of itself.
        """
        for name, value in attrs:
            if name.lower() != "dir":
                continue
            setting = (value or "").strip().lower()
            if setting in _REORDERING_DIR_VALUES:
                self.dir_frames.append(_DirectionFrame(f'{tag.lower()} dir="{setting}"'))
            return

    def _close_direction(self, normalized: str) -> None:
        """Retire the innermost direction frame, keeping it only if it held enough
        box children to have reordered them."""
        if not self.dir_frames or not self.dir_frames[-1].label.startswith(f"{normalized} "):
            return
        frame = self.dir_frames.pop()
        if frame.box_children >= _DIR_REORDER_MIN_CHILDREN:
            self.reordering_dirs.append(frame.label)

    def _count_box_child(self) -> None:
        for frame in self.dir_frames:
            frame.box_children += 1

    def _emit(self, data: str) -> None:
        """Record one run of visible text, tagged with whether the reader reads it
        HERE or somewhere else (a ruby annotation, a media fallback)."""
        piece = (data, bool(self.out_of_flow_tags))
        self.all_parts.append(piece)
        if not self.suppressed_tags:
            self.parts.append(piece)

    def handle_data(self, data: str) -> None:
        self._emit(data)

    def _emit_visible_attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Route ``title``/``alt`` attribute text a reviewer sees to the right place.

        An image ``alt`` renders INLINE at the image's position whenever the image
        fails to load, so it can complete a claim spelled ACROSS the image
        (``The op`` ``![era](url)`` ``tor`` -> ``operator``, hstack#1483 round 17);
        emit it into the flow exactly like a text node, honouring suppression.
        A ``title`` tooltip (and any non-image ``alt``) is its OWN visible region,
        never part of the reading flow — splicing a tooltip inline would instead
        FORGE a join across a benign tag (``op``+``era``+``tor``, round 14) — so
        collect it separately. A tooltip renders even on a ``code``/``blockquote``
        element, so it is collected regardless of suppression. HTMLParser has
        already decoded character references, so an entity-encoded claim is
        revealed either way; the value is plain text, so its own markup stays
        literal.
        """
        for name, value in attrs:
            if not value:
                continue
            lname = name.lower()
            if lname == "alt" and tag.lower() == "img":
                self._emit(value)
            elif lname in _VISIBLE_TEXT_ATTRS:
                self.attr_parts.append(value)

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        self._emit_visible_attrs(tag, attrs)
        normalized = tag.lower()
        if normalized in _HTML_RENDERED_BREAK_TAGS:
            self._count_box_child()
        self._open_direction(tag, attrs)
        if normalized in _HTML_OUT_OF_FLOW_TAGS:
            self.out_of_flow_tags.append(normalized)
        if normalized in _HTML_RENDERED_BREAK_TAGS:
            self.all_parts.append(("\n", False))
        if normalized in _HTML_NON_CLAIM_TAGS:
            if not self.suppressed_tags:
                self.parts.append(("\n", False))
            self.suppressed_tags.append(normalized)
        elif normalized in _HTML_RENDERED_BREAK_TAGS and not self.suppressed_tags:
            self.parts.append(("\n", False))

    def handle_startendtag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        self._emit_visible_attrs(tag, attrs)
        normalized = tag.lower()
        if normalized in _HTML_RENDERED_BREAK_TAGS:
            self._count_box_child()
            self.all_parts.append(("\n", False))
            if not self.suppressed_tags:
                self.parts.append(("\n", False))

    def handle_endtag(self, tag: str) -> None:
        normalized = tag.lower()
        self._close_direction(normalized)
        if self.out_of_flow_tags and self.out_of_flow_tags[-1] == normalized:
            # Only a MATCHING close leaves the annotation; unbalanced markup keeps
            # the flag on, which merely widens what the extra readings cover.
            self.out_of_flow_tags.pop()
        if normalized in _HTML_RENDERED_BREAK_TAGS:
            self.all_parts.append(("\n", False))
        if normalized in _HTML_NON_CLAIM_TAGS:
            if not self.suppressed_tags or self.suppressed_tags[-1] != normalized:
                self.ambiguous_suppression = True
                return
            self.suppressed_tags.pop()
            if not self.suppressed_tags:
                self.parts.append(("\n", False))
        elif normalized in _HTML_RENDERED_BREAK_TAGS and not self.suppressed_tags:
            self.parts.append(("\n", False))


def _parse_visible_html(text: str, *, defang: bool = True) -> list[tuple[str, bool]]:
    """The visible text runs of Markdown's inline HTML, each flagged out-of-flow.

    GitHub renders ``The <strong>operator</strong> approved`` identically to
    the plain-text claim. Parsing markup before claim matching also decodes
    character references, so emphasis and entities cannot split a keyword.
    Content inside HTML ``code``, ``pre``, and ``blockquote`` elements has the
    same non-claim semantics as its Markdown equivalent. If those suppression
    tags are malformed or unbalanced, return every rendered text node instead
    of guessing: a malformed tag must never hide a live claim.
    """
    parser = _VisibleHTMLTextParser()
    # Defanging defaults ON so no caller reaches the quadratic parser by forgetting
    # it; ``defang=False`` is for the one caller whose text arrived through
    # ``_strip_inline_code``, which already did it in its own walk.
    parser.feed(_defang_unformable_tag_starts(text) if defang else text)
    parser.close()
    if parser.ambiguous_suppression or parser.suppressed_tags:
        return parser.all_parts
    return parser.parts


def _assemble_html_reading(parts: Sequence[tuple[str, bool]], mode: str) -> str:
    """Join parsed runs into ONE candidate reading (see ``_HTML_READING_MODES``).

    ``joined`` is the naive node stream. ``dropped`` is the base line a reader
    actually follows, with the out-of-flow text gone. ``separated`` keeps that
    text but fenced off, so a claim written wholly inside an annotation is still
    matched without it splicing into the phrase around it.
    """
    if mode == "joined":
        return "".join(text for text, _out_of_flow in parts)
    if mode == "dropped":
        return "".join(text for text, out_of_flow in parts if not out_of_flow)
    if mode == "separated":
        return "".join(f"\n{text}\n" if out_of_flow else text for text, out_of_flow in parts)
    raise OperatorSignoffError(
        f"operator-signoff: unknown HTML reading mode {mode!r}; "
        f"expected one of {', '.join(_HTML_READING_MODES)}"
    )


def _visible_html_readings(text: str, *, defang: bool = True) -> tuple[str, ...]:
    """Every order a reader could read this markup in, de-duplicated.

    Markup with no out-of-flow element collapses to the single naive reading, so
    ordinary pages are scanned exactly as before.
    """
    parts = _parse_visible_html(text, defang=defang)
    return tuple(dict.fromkeys(_assemble_html_reading(parts, mode) for mode in _HTML_READING_MODES))


def _visible_html_text(text: str, *, defang: bool = True) -> str:
    """The naive node-stream reading -- every visible run, in document order.

    This is the WIDEST reading (it drops nothing), which is what a caller wants
    when it is looking for characters ANYWHERE on the page rather than for a
    phrase a reader follows. For claim matching use ``_visible_html_readings``.
    """
    return _assemble_html_reading(_parse_visible_html(text, defang=defang), "joined")


def _reordering_directions(markup: str) -> list[str]:
    """Every ``dir`` in ``markup`` that can reverse the order sibling boxes are painted.

    Read through the PARSER, never a regex over the raw HTML: ``dir="rtl"`` written
    inside a code span is documentation a reader sees as literal text, not a live
    attribute, and a regex would refuse that benign page.
    """
    parser = _VisibleHTMLTextParser()
    parser.feed(_defang_unformable_tag_starts(markup))
    parser.close()
    unclosed = [
        frame.label
        for frame in parser.dir_frames
        if frame.box_children >= _DIR_REORDER_MIN_CHILDREN
    ]
    return sorted({*parser.reordering_dirs, *unclosed})


def _html_attr_texts(markup: str) -> list[str]:
    """Each ISOLATED visible attribute value in ``markup``, as a DISTINCT region.

    A ``title`` tooltip (and any non-image ``alt``) is a visible region a reviewer
    reads on its own — never as one run — so the caller scans each SEPARATELY.
    Concatenating them (even on newlines) lets a claim regex, which treats any
    whitespace as a word gap, match a phantom claim across two benign attributes
    and refuse a legitimate PR (hstack#1483 round 15). An image ``alt`` is NOT
    here: a broken image shows it INLINE at the image position, so it is emitted
    into the reading flow instead (round 17), where it can complete a genuine
    cross-image claim. Suppression need not be re-applied: in the fast path the
    fenced/inline code is already stripped before parsing, and in the backstop
    GitHub has rendered a code example to escaped text carrying no live attribute.
    """
    parser = _VisibleHTMLTextParser()
    parser.feed(_defang_unformable_tag_starts(markup))
    parser.close()
    return parser.attr_parts


class OperatorSignoffError(Exception):
    """An operational failure that prevents verification from running at all."""


@dataclass(frozen=True)
class Claim:
    """A detected assertion that the operator already authorized something."""

    kind: str
    location: str
    excerpt: str
    source_sha256: str = ""


@dataclass(frozen=True)
class SignoffRecord:
    """A parsed (not yet verified) sign-off record found in the PR thread."""

    repo: str
    pr: int
    head_sha: str
    decision: str
    statement: str
    claims_sha256: str
    signature: str
    location: str


@dataclass(frozen=True)
class VerifiedSignoff:
    """A record whose signature verified against the base-owned allowed signers."""

    record: SignoffRecord
    principal: str


def _markdown_block_code_analysis(
    text: str,
) -> tuple[str, tuple[tuple[int, int], ...]]:
    """Remove CommonMark fenced and indented code while preserving line breaks.

    A regex matching only triple-backtick fences misclassified both ``~~~``
    fences and four-space/tab-indented examples as live authorization prose.
    Track the opening fence character/length so longer fences and embedded
    shorter runs are handled correctly; an unclosed fence consumes the rest of
    the document, as Markdown renderers do.
    """
    scan = _BlockCodeScan()
    cursor = 0
    for line in text.splitlines(keepends=True):
        line_start = cursor
        cursor += len(line)
        scan.feed(line, line_start, cursor)
    if scan.fence_char is not None:
        scan.fenced_ranges.append((scan.fence_start, len(text)))
    return "".join(scan.output), tuple(scan.fenced_ranges)


@dataclass
class _BlockCodeScan:
    """Line-by-line state of ``_markdown_block_code_analysis`` (open fence, list indent, open paragraph)."""

    output: list[str] = field(default_factory=list)
    fenced_ranges: list[tuple[int, int]] = field(default_factory=list)
    fence_char: Optional[str] = None
    fence_length: int = 0
    fence_list_indent: int = 0
    fence_start: int = 0
    list_content_indent: int = 0
    paragraph_open: bool = False

    def feed(self, line: str, line_start: int, cursor: int) -> None:
        content = line.rstrip("\r\n")
        # CommonMark computes list continuation indentation from the complete
        # marker width plus its following padding. Expand tabs for that column
        # arithmetic; source offsets still come from the original line.
        layout_content = content.expandtabs(4)
        newline = line[len(content) :]
        if self.fence_char is not None:
            self._inside_fence(layout_content, newline, cursor)
            return
        if self._opens_fence(line, layout_content, newline, line_start):
            return
        if not content.strip():
            # A blank line does not end a list item: CommonMark permits the
            # following four-space-indented line to be paragraph continuation
            # prose. Retain that context so an authorization claim cannot hide
            # in ``- Decision:\n\n    The operator approved ...``.
            self.paragraph_open = False
            self.output.append(line)
            return
        if layout_content.startswith("    "):
            self._indented_line(layout_content, newline)
            return
        list_match = _LIST_ITEM_RE.match(layout_content)
        self.list_content_indent = list_match.end() if list_match is not None else 0
        self.paragraph_open = True
        self.output.append(line)

    def _inside_fence(self, layout_content: str, newline: str, cursor: int) -> None:
        fence_char = self.fence_char
        assert fence_char is not None
        fence_content = layout_content
        if self.fence_list_indent and layout_content.startswith(" " * self.fence_list_indent):
            fence_content = layout_content[self.fence_list_indent:]
        stripped = fence_content.lstrip(" ")
        indent = len(fence_content) - len(stripped)
        if indent <= 3 and re.fullmatch(
            re.escape(fence_char) + "{" + str(self.fence_length) + ",}[ \\t]*",
            stripped,
        ):
            self.fenced_ranges.append((self.fence_start, cursor))
            self.fence_char = None
            self.fence_length = 0
            self.fence_list_indent = 0
        self.output.append(newline)

    def _opens_fence(self, line: str, layout_content: str, newline: str, line_start: int) -> bool:
        """Whether this line was a fence opener (or a backtick-info pseudo-opener) and is now handled."""
        opener_content = layout_content
        opener_list_indent = 0
        if self.list_content_indent and layout_content.startswith(" " * self.list_content_indent):
            opener_content = layout_content[self.list_content_indent:]
            opener_list_indent = self.list_content_indent
        opener = _FENCE_OPEN_RE.match(opener_content)
        # CommonMark forbids a backtick in the info string of a backtick
        # fence. Treating that visibly-rendered paragraph as a fence would hide
        # every following claim until a closing run and create a scanner bypass.
        if opener is not None and opener.group("fence").startswith("`") and "`" in opener.group("info"):
            opener = None
        if opener is None:
            return False
        fence = opener.group("fence")
        # CommonMark forbids a backtick anywhere in a backtick fence's
        # info string. Treating such a line as an opener hides the visible
        # prose that follows it on GitHub and can turn a live authorization
        # claim into the no-claim sentinel. Tilde info strings have no
        # equivalent restriction.
        if fence[0] == "`" and "`" in opener.group("info"):
            self.output.append(line)
            list_match = _LIST_ITEM_RE.match(layout_content)
            self.list_content_indent = list_match.end() if list_match is not None else 0
            return True
        self.fence_char = fence[0]
        self.fence_length = len(fence)
        self.fence_list_indent = opener_list_indent
        self.paragraph_open = False
        self.fence_start = line_start
        self.output.append(newline)
        return True

    def _indented_line(self, layout_content: str, newline: str) -> None:
        if not (self.list_content_indent or self.paragraph_open):
            self.output.append(newline)
            return
        # Relative list indentation is layout, not an indented code
        # block. CommonMark also does not allow indented code to
        # interrupt an open paragraph, so a directly-continuing
        # indented line remains visible prose. De-indent one level and
        # scan it in either case.
        if self.list_content_indent and layout_content.startswith(" " * self.list_content_indent):
            self.output.append(layout_content[self.list_content_indent:] + newline)
        else:
            self.output.append(layout_content[4:] + newline)
        self.paragraph_open = True


def _strip_markdown_block_code(text: str) -> str:
    """Return visible prose with CommonMark block-code content removed."""
    return _markdown_block_code_analysis(text)[0]


def _matches_outside_enclosing_fences(
    pattern: re.Pattern[str],
    text: str,
) -> list[re.Match[str]]:
    """Return matches that are not nested inside a larger fenced block.

    A top-level record match begins at its own opening fence and remains valid.
    A documentation example nested inside a longer fence begins strictly after
    that enclosing fence, so it is excluded.
    """
    _visible, fenced_ranges = _markdown_block_code_analysis(text)
    return [
        match
        for match in pattern.finditer(text)
        if not any(start < match.start() < end for start, end in fenced_ranges)
    ]


def _official_fence_matches(
    pattern: re.Pattern[str],
    text: str,
) -> list[re.Match[str]]:
    """Return official-record matches that begin at a real Markdown fence.

    Official records may be indented four spaces relative to a containing list
    item. A raw ``^[ ]{0,3}`` expression misses that valid CommonMark fence,
    while blindly accepting arbitrary indentation would misread ordinary
    indented documentation as an authorization record. The block parser
    already distinguishes those cases, so require the regex match to begin at
    a fence range authenticated by that parser.
    """
    _visible, fenced_ranges = _markdown_block_code_analysis(text)
    fence_starts = {start for start, _end in fenced_ranges}
    return [match for match in pattern.finditer(text) if match.start() in fence_starts]


def _remove_default_ignorables(text: str) -> str:
    """Remove code points GitHub renders with no visible glyph."""
    return "".join(
        char
        for char in text
        if not any(start <= ord(char) <= end for start, end in _DEFAULT_IGNORABLE_RANGES)
    )


# Explicit bidi override/embedding/isolate controls. An RTL OVERRIDE (RLO) is the
# only construct that reverses strong-LTR (Latin) character order — embeddings and
# isolates keep a Latin run left-to-right, `<bdo>` is stripped by GitHub, and `dir`
# attributes set base direction only. So reversing a Latin authorization claim into
# the source while a browser displays it forward REQUIRES these controls, which
# GitHub preserves verbatim. This is the complete surface for that class; deleting
# the controls (as _remove_default_ignorables does) made both scan paths read the
# reversed non-claim string and miss the reviewer-visible claim (hstack#1483 r22).
# UAX #9 P1 starts a fresh paragraph — and therefore fresh explicit state, X8 — at
# every bidi class B character: LF, CR, CRLF, U+001C-U+001E, NEL and U+2029. Below are
# those MINUS the soft newlines: a rendered block collapses LF/CR into whitespace, but
# each of these survives into the text node, where the browser does open a new bidi
# paragraph, so BOTH readings break here. U+2028 is deliberately absent — it is class
# WS, not B (confirmed against ICU), and breaking at it DESTROYED the correct reading
# of an override spanning it rather than adding a second reading (measured).
_BIDI_BLOCK_SEPARATORS = "\x1c\x1d\x1e\x85\u2029"
# The RENDERED-BLOCK reading: GitHub opens a new <p> at a Markdown blank line, while a
# soft LF/CR stays inside that block, where an override provably survives it. The
# separator is a captured group so the split can rejoin the text verbatim.
_MARKDOWN_PARAGRAPH_BREAK_RE = re.compile(
    "(\r\n[ \t]*\r\n|\n[ \t]*\n|\r[ \t]*\r|[" + _BIDI_BLOCK_SEPARATORS + "])"
)
# The RAW-TEXT reading: a PR title and an attribute value are displayed verbatim, so
# P1 applies in full and a soft LF/CR IS a paragraph boundary there. Which reading a
# surface gets is not always knowable, so the scan reads BOTH and fails closed on
# their union rather than betting on one — see ``_visible_readings``.
_UNICODE_PARAGRAPH_BREAK_RE = re.compile("(\r\n|[\n\r" + _BIDI_BLOCK_SEPARATORS + "])")
# Explicit-formatting initiators, keyed by code point to (wants an ODD level, forced
# direction). An OVERRIDE forces every character's type; an EMBEDDING only sets a
# base direction, which is why a Latin run inside one still reads forward.
_BIDI_EMBEDDING_INITIATORS = {
    0x202A: (False, None),  # LRE
    0x202B: (True, None),  # RLE
    0x202D: (False, "L"),  # LRO
    0x202E: (True, "R"),  # RLO
}
# LRI / RLI / FSI. FSI picks its direction from the first strong character (X5c);
# it is treated as RLI because both parities put a Latin run at an EVEN display
# level (see ``_display_level``), so the reading is identical either way.
_BIDI_ISOLATE_INITIATORS = {0x2066: False, 0x2067: True, 0x2068: True}
_BIDI_POP_FORMATTING = 0x202C  # PDF
_BIDI_POP_ISOLATE = 0x2069  # PDI
_EXPLICIT_BIDI_CODES = frozenset(
    {
        *_BIDI_EMBEDDING_INITIATORS,
        *_BIDI_ISOLATE_INITIATORS,
        _BIDI_POP_FORMATTING,
        _BIDI_POP_ISOLATE,
    }
)
# UAX #9 X1 caps explicit nesting at max_depth = 125; the pre-Unicode-6.3 algorithm
# capped it at 61. Past the cap an initiator is IGNORED, so a surface that reaches
# it displays differently depending on which cap the reader's renderer implements —
# unknowable from here. Resolving against the SMALLER cap and refusing anything that
# reaches it means the two caps can never disagree on a surface this gate accepts.
_BIDI_MAX_TRUSTED_DEPTH = 61
_BIDI_DEEP_NESTING = f"explicit bidi nesting past depth {_BIDI_MAX_TRUSTED_DEPTH} (UAX #9 X1)"
# UAX #9 L1 drops a SEGMENT SEPARATOR (bidi class S) — and any whitespace run before
# one, or at the end of a line — back to the paragraph level, so an override does not
# reverse across it. Measured against ICU: RLO + "rotarepo ehT" + TAB + ".siht
# devorppa" + PDF displays as "The operator<TAB>approved this." because the tab ends
# the level run, while reversing the span whole yields "approved this.<TAB>The
# operator" and no claim. Class B is deliberately absent: a soft line break may be
# collapsed into the surrounding paragraph by the renderer, which is the disagreement
# ``_visible_readings`` resolves by reading both splits.
_BIDI_SEGMENT_SEPARATORS = frozenset({0x0009, 0x000B, 0x001F})
# Bidi class WS, plus the soft newlines a rendered block collapses into whitespace.
_BIDI_WHITESPACE = frozenset(
    {0x000A, 0x000C, 0x000D, 0x0020, 0x1680, 0x2028, 0x205F, 0x3000, *range(0x2000, 0x200B)}
)
# The invisible controls that survive X9 with a level of their OWN (X5a, X6a), unlike
# the class-BN embedding initiators and PDF, which are removed outright.
_BIDI_RETAINED_CONTROLS = frozenset({*_BIDI_ISOLATE_INITIATORS, _BIDI_POP_ISOLATE})
# L1 groups the isolate formatting characters with whitespace, so an invisible one
# trailing a line or a segment separator drops to the paragraph level with it.
_BIDI_L1_RESETTABLE = _BIDI_WHITESPACE | _BIDI_RETAINED_CONTROLS
# Explicit levels stop deciding the display order as soon as a NEUTRAL run can join
# two right-to-left runs: UAX #9 N1 gives such neutrals the surrounding direction, so
# the two runs reverse as ONE and text crosses between them. Measured against ICU:
# RLO + <"approved this change." reversed> + PDF + " " + RLO + <"The operator"
# reversed> + PDF displays "The operator approved this change." while explicit levels
# alone read the two runs in the opposite order and see nothing. N1 counts European
# and Arabic numbers as right-to-left too, so those bridge a pair of runs as well.
# Computing which way it goes is the full implicit algorithm this module declines to
# approximate, so a paragraph whose reading depends on it is REFUSED like an
# embedding is — a strong-L character between two runs is what proves it does not.
_BIDI_IMPLICIT_CLASSES = frozenset({"R", "AL", "EN", "AN"})
_BIDI_IMPLICIT_DEPENDENT = "override runs a neutral could join (UAX #9 N1)"
# An OVERRIDE (RLO/LRO) forces every character to one direction, so its visible
# order is a deterministic reversal this module computes. An EMBEDDING or ISOLATE
# does something different: it sets a base direction, and the browser then lays out
# each directional RUN in that base order while each run reads internally in its own
# direction. Resolving that needs the full Unicode bidirectional algorithm (UAX#9),
# which no amount of local reordering approximates.
#
# Treating them as order-preserving was a fail-OPEN. Measured: RLE + "this " + RLM +
# "approved " + RLM + "operator " + RLM + "The" + PDF is displayed by a browser as
# "The operator approved this", while the scanner read "this approved operator The"
# and reported the surface claim-free (#1487 round-25 HIGH). The implicit marks
# (RLM/LRM/ALM) belong here for the same reason: they create the run boundaries the
# reordering acts on, and stripping them as ignorables is what left the source order
# looking harmless.
#
# So the gate REFUSES a surface carrying any of these rather than scanning an order
# that may not be the displayed one — sound and cheap, where a partial reordering is
# neither. The cost is a false refusal on genuinely bidirectional prose, with a
# message naming the control to remove; every canonical asset here is English.
_BIDI_UNRESOLVABLE = {
    0x202A: "U+202A LRE",
    0x202B: "U+202B RLE",
    0x2066: "U+2066 LRI",
    0x2067: "U+2067 RLI",
    0x2068: "U+2068 FSI",
    0x200E: "U+200E LRM",
    0x200F: "U+200F RLM",
    0x061C: "U+061C ALM",
}


def _unresolvable_bidi_controls(text: str) -> list[str]:
    """Names of the bidi constructs in ``text`` whose visible order is not computable."""
    seen = {_BIDI_UNRESOLVABLE[ord(ch)] for ch in text if ord(ch) in _BIDI_UNRESOLVABLE}
    seen.update(_unresolvable_bidi_readings(text))
    return sorted(seen)


class _BidiFrame(NamedTuple):
    """One entry of the UAX #9 directional status stack (X1)."""

    level: int
    override: Optional[str]  # "L" / "R" forced by an override, None = neutral
    isolate: bool


@dataclass
class _BidiState:
    """The directional status stack plus the three counters UAX #9 X1 initialises."""

    stack: list[_BidiFrame]
    overflow_isolate: int = 0
    overflow_embedding: int = 0
    valid_isolate: int = 0
    over_depth: bool = False


class _BidiResolution(NamedTuple):
    """Characters that survive X9, their display levels, and the depth verdict."""

    chars: list[str]
    levels: list[int]
    over_depth: bool


def _next_bidi_level(level: int, odd: bool) -> int:
    """The least level greater than ``level`` with the requested parity (X2-X5)."""
    return level + 1 if (level % 2 == 1) != odd else level + 2


def _bidi_open_frame(state: _BidiState, odd: bool, override: Optional[str], isolate: bool) -> None:
    """UAX #9 X2-X5b: push an explicit frame, or count it against the overflow counters.

    Past the depth cap the initiator is IGNORED by the renderer, so no frame exists
    on the page. Opening one anyway is what let an OVERFLOW LRO turn a reversed claim
    into an unreversed atom the scanner then read as gibberish while the reader saw
    the claim forward (hstack#1487 round-27 HIGH 3). Here the cap is also recorded,
    because a surface that reaches it is refused rather than resolved.
    """
    level = _next_bidi_level(state.stack[-1].level, odd)
    fits = level <= _BIDI_MAX_TRUSTED_DEPTH
    if not fits:
        state.over_depth = True
    if fits and not state.overflow_isolate and not state.overflow_embedding:
        state.stack.append(_BidiFrame(level, override, isolate))
        state.valid_isolate += int(isolate)
    elif isolate:
        state.overflow_isolate += 1
    elif not state.overflow_isolate:
        state.overflow_embedding += 1


def _bidi_close_isolate(state: _BidiState) -> None:
    """UAX #9 X6a: a PDI matching NO isolate initiator is ignored, not a generic pop.

    Popping on every PDI let ``RLO + PDI + <reversed claim> + PDF`` cancel the
    override inside the scanner while the reader's browser, ignoring the unmatched
    PDI, kept it and displayed the claim forward (hstack#1487 round-27 HIGH 1).
    """
    if state.overflow_isolate:
        state.overflow_isolate -= 1
        return
    if not state.valid_isolate:
        return
    state.overflow_embedding = 0
    while not state.stack[-1].isolate:
        state.stack.pop()
    state.stack.pop()
    state.valid_isolate -= 1


def _bidi_close_formatting(state: _BidiState) -> None:
    """UAX #9 X7: PDF pops one embedding/override frame, never across an isolate."""
    if state.overflow_isolate:
        return
    if state.overflow_embedding:
        state.overflow_embedding -= 1
        return
    if not state.stack[-1].isolate and len(state.stack) > 1:
        state.stack.pop()


def _display_level(frame: _BidiFrame) -> int:
    """The level a character inside ``frame`` is actually displayed at.

    An OVERRIDE forces the character's type, so its explicit level is final and an
    odd one reverses it. A NEUTRAL frame leaves the character its own type; every
    claim pattern this gate matches is Latin (strong L), and UAX #9 I2 lifts a
    strong-L character off an odd embedding level — which is exactly why a Latin
    run inside an embedding or an isolate still reads FORWARD.
    """
    if frame.override is not None:
        return frame.level
    return frame.level + 1 if frame.level % 2 else frame.level


def _resolve_explicit_bidi(text: str) -> _BidiResolution:
    """Resolve one PARAGRAPH to per-character display levels (UAX #9 X1-X9).

    An embedding/override initiator and PDF are class BN: X9 removes them before
    reordering, so they are dropped here and the runs on either side stay contiguous.
    An ISOLATE initiator and a PDI are NOT — X5a and X6a give each a level of its
    own, so an invisible one still splits the runs around it. Dropping them merged
    runs a browser keeps apart, which measurement against ICU exposed directly.
    They are stripped later as default-ignorables, once the order is settled.
    """
    state = _BidiState(stack=[_BidiFrame(0, None, False)])
    chars: list[str] = []
    levels: list[int] = []
    for char in text:
        code = ord(char)
        if code in _BIDI_EMBEDDING_INITIATORS:
            odd, override = _BIDI_EMBEDDING_INITIATORS[code]
            _bidi_open_frame(state, odd, override, isolate=False)
        elif code in _BIDI_ISOLATE_INITIATORS:
            chars.append(char)  # X5a/X5b: at the level in force BEFORE the push
            levels.append(_display_level(state.stack[-1]))
            _bidi_open_frame(state, _BIDI_ISOLATE_INITIATORS[code], None, isolate=True)
        elif code == _BIDI_POP_FORMATTING:
            _bidi_close_formatting(state)
        else:
            if code == _BIDI_POP_ISOLATE:
                _bidi_close_isolate(state)  # X6a: level read AFTER the pop
            chars.append(char)
            levels.append(_display_level(state.stack[-1]))
    return _BidiResolution(chars, levels, state.over_depth)


def _reorder_by_levels(chars: list[str], levels: Sequence[int]) -> str:
    """UAX #9 L2: from the highest level down to the lowest odd level, reverse every
    contiguous run of characters at that level or above."""
    odd_levels = [level for level in levels if level % 2]
    if not odd_levels:
        return "".join(chars)
    for level in range(max(levels), min(odd_levels) - 1, -1):
        start = 0
        while start < len(levels):
            if levels[start] < level:
                start += 1
                continue
            end = start
            while end < len(levels) and levels[end] >= level:
                end += 1
            chars[start:end] = reversed(chars[start:end])
            start = end
    return "".join(chars)


def _apply_l1_resets(chars: Sequence[str], levels: list[int]) -> None:
    """UAX #9 L1, scanning backwards from the end of the line.

    A segment separator returns to the paragraph level, as does any whitespace run
    that precedes one or ends the line. Skipping this reversed a claim ACROSS a tab
    that a browser leaves in place, so the scanner read the span as one reversed run
    and saw nothing.
    """
    at_reset = True  # the run ending the line resets even with no separator after it
    for index in range(len(chars) - 1, -1, -1):
        code = ord(chars[index])
        if code in _BIDI_SEGMENT_SEPARATORS:
            levels[index] = 0
            at_reset = True
        elif at_reset and code in _BIDI_L1_RESETTABLE:
            levels[index] = 0
        else:
            at_reset = False


def _reorder_bidi_paragraph(text: str) -> str:
    """The visual character order of ONE paragraph of explicit bidi formatting."""
    resolution = _resolve_explicit_bidi(text)
    _apply_l1_resets(resolution.chars, resolution.levels)
    return _reorder_by_levels(resolution.chars, resolution.levels)


def _retained_controls_are_inert(chars: Sequence[str], levels: Sequence[int]) -> bool:
    """True when no run boundary rides on an INVISIBLE isolate control.

    X6a assigns a PDI an explicit level, but the character is a neutral: the implicit
    rules resolve it like any other, and ICU shows it taking a neighbour's level
    instead. Where its level already matches both neighbours that makes no
    difference, and at a paragraph edge it can only shorten a run. Anywhere else the
    run boundary is a guess, and a guessed boundary moves VISIBLE text across it.
    """
    for index, char in enumerate(chars):
        if ord(char) not in _BIDI_RETAINED_CONTROLS or index in (0, len(chars) - 1):
            continue
        if levels[index] not in (levels[index - 1], levels[index + 1]):
            return False
        if levels[index - 1] != levels[index + 1]:
            return False
    return True


def _override_reading_is_exact(chars: Sequence[str], levels: Sequence[int]) -> bool:
    """True when explicit levels alone decide this paragraph's display order.

    Two right-to-left runs separated only by neutrals are joined by UAX #9 N1 and
    then reverse together, moving text between them; a strong-L character between
    them makes that impossible, because L2 never reverses across a lower even level.
    A right-to-left or numeric character anywhere is treated the same way: the
    implicit rules would lift it to an odd level of its own, giving another run a
    neutral could bridge to.
    """
    odd = [index for index, level in enumerate(levels) if level % 2]
    if not odd:
        return True
    if any(unicodedata.bidirectional(char) in _BIDI_IMPLICIT_CLASSES for char in chars):
        return False
    if not _retained_controls_are_inert(chars, levels):
        return False
    return all(
        any(unicodedata.bidirectional(chars[gap]) == "L" for gap in range(before + 1, after))
        for before, after in zip(odd, odd[1:])
        if after > before + 1  # adjacent characters share a run; only GAPS can join
    )


def _unresolvable_bidi_readings(text: str) -> list[str]:
    """Reasons ``text``'s displayed order cannot be computed from explicit levels.

    Both paragraph splits are checked: the scan reads the UNION of the two, so a
    reading that is not exact under either one would be scanned in an order that may
    not be displayed.
    """
    if not any(ord(char) in _EXPLICIT_BIDI_CODES for char in text):
        return []
    reasons: set[str] = set()
    for breaks in (_MARKDOWN_PARAGRAPH_BREAK_RE, _UNICODE_PARAGRAPH_BREAK_RE):
        for index, part in enumerate(breaks.split(text)):
            if index % 2:
                continue
            resolution = _resolve_explicit_bidi(part)
            if resolution.over_depth:
                reasons.add(_BIDI_DEEP_NESTING)
            _apply_l1_resets(resolution.chars, resolution.levels)
            if not _override_reading_is_exact(resolution.chars, resolution.levels):
                reasons.add(_BIDI_IMPLICIT_DEPENDENT)
    return sorted(reasons)


def _reorder_bidi_overrides(
    text: str, breaks: re.Pattern[str] = _MARKDOWN_PARAGRAPH_BREAK_RE
) -> str:
    """Return the visual character order GitHub+browser display for explicit bidi
    formatting, resolving each PARAGRAPH (as delimited by ``breaks``) independently.

    Explicit bidi state does not survive a paragraph boundary (UAX #9 X8). GitHub
    renders each Markdown paragraph as its own block element and the browser resets
    the stack there, which the ``/markdown`` oracle shows directly:
    ``<RLO>x\\n\\n<claim><PDF>`` comes back as two separate ``<p>`` elements, so the
    claim paragraph displays FORWARD and is a visible claim. Carrying the
    unterminated override across the blank line would reverse that paragraph into
    gibberish and report no claim — the gate failing OPEN on a claim the reader
    plainly sees (hstack#1487 round 23).
    """
    parts = breaks.split(text)
    # re.split with one capturing group alternates content, separator, content, ...
    return "".join(
        part if index % 2 else _reorder_bidi_paragraph(part) for index, part in enumerate(parts)
    )


def _visible_readings(prose: str) -> tuple[str, ...]:
    """Every order a reader could see ``prose`` in, default-ignorables stripped.

    A surface reaches a reader one of two ways, and they restart bidi state at
    different places. RENDERED as Markdown, a soft LF/CR is collapsed into one
    ``<p>`` where an override provably stays alive across it, and only a blank line
    opens a new block. Displayed as RAW TEXT — a PR title, an ``alt`` or ``title``
    attribute — UAX #9 P1 applies in full and that same LF/CR IS a boundary. Both
    restart at U+2029 and the other class-B characters, which no Markdown split ever
    saw before (hstack#1487 round-27 HIGH 2).

    Which one governs is not always knowable here (GFM may even turn a soft break
    into a ``<br>``), and picking one is what produced a new bypass each round. So
    both are read and the caller scans the UNION: a claim visible under EITHER is
    reported, failing CLOSED on the disagreement instead of betting on it. Text
    carrying no explicit-formatting character reorders to itself under every split,
    so ordinary prose yields exactly one reading and behaves as before.
    """
    if not any(ord(char) in _EXPLICIT_BIDI_CODES for char in prose):
        return (_remove_default_ignorables(prose),)
    readings = [
        _remove_default_ignorables(_reorder_bidi_overrides(prose, breaks))
        for breaks in (_MARKDOWN_PARAGRAPH_BREAK_RE, _UNICODE_PARAGRAPH_BREAK_RE)
    ]
    return tuple(dict.fromkeys(readings))


def _source_binding_text(text: str) -> str:
    """Return the exact non-record Markdown source the signature binds.

    Claim matching intentionally ignores code and Markdown decoration to avoid
    treating examples as assertions.  Source binding has the opposite trust
    requirement: formatting can decide whether scope is active.  Preserve all
    raw Markdown (including ordinary fences, indentation, strikethrough,
    comments, and Unicode controls) and remove only structurally complete,
    approving record+signature pairs, which are appended after the claims
    digest is signed. An arbitrary ``operator-signoff`` fence is NOT a record:
    unsigned or non-approving fenced prose remains bound so it cannot carry
    mutable scope beside a genuine signature. Binding every other raw code
    point is deliberately strict: invisible or bidi controls can change
    Markdown parsing or browser-visible ordering.
    """
    signatures = _official_fence_matches(_SIGNATURE_RE, text)
    markers = _matches_outside_enclosing_fences(_SIGNOFF_MARKER_RE, text)
    ranges: list[tuple[int, int]] = []
    for field_match in _official_fence_matches(_RECORD_RE, text):
        signed_range = _approving_record_range(text, field_match, signatures, markers)
        if signed_range is not None:
            ranges.append(signed_range)
    parts: list[str] = []
    cursor = 0
    for start, end in sorted(ranges):
        if start < cursor:
            continue
        parts.append(text[cursor:start])
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts).rstrip("\r\n")


def _approving_record_range(
    text: str, field_match: re.Match[str], signatures: list[re.Match[str]], markers: list[re.Match[str]]
) -> Optional[tuple[int, int]]:
    """The span (marker, fields, signature) of one structurally complete approving record, else ``None``."""
    signature = next(
        (
            candidate
            for candidate in signatures
            if candidate.start() >= field_match.end()
            and not text[field_match.end() : candidate.start()].strip()
        ),
        None,
    )
    if signature is None or not signature.group("sig").strip():
        return None
    if not _is_well_formed_approval(field_match.group("fields")):
        return None
    start = field_match.start()
    preceding_marker = next(
        (
            marker
            for marker in reversed(markers)
            if marker.end() <= start and not text[marker.end() : start].strip()
        ),
        None,
    )
    if preceding_marker is not None:
        start = preceding_marker.start()
    return start, signature.end()


def _is_well_formed_approval(raw_fields: str) -> bool:
    try:
        fields = _parse_fields(raw_fields)
        int(fields["pr"])
    except (KeyError, ValueError, TamperedRecordError):
        return False
    required = {"repo", "head_sha", "decision", "claims_sha256"}
    if any(not fields.get(name, "").strip() for name in required):
        return False
    if fields["decision"].casefold() != "approve":
        return False
    return re.fullmatch(r"[0-9a-f]{64}", fields["claims_sha256"]) is not None


def _strip_markdown_blockquotes(text: str) -> str:
    """Remove blockquote paragraphs, including CommonMark lazy continuations.

    A blank line or a block construct that can interrupt a paragraph ends the
    lazy continuation. Preserving those interrupting lines is fail-closed for
    claim detection: a heading/list/HTML block outside the quote remains live
    prose instead of being accidentally discarded with the report it follows.
    """
    output: list[str] = []
    lazy_paragraph_open = False
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        newline = line[len(content) :]
        marker = _BLOCKQUOTE_MARKER_RE.match(content)
        if marker is not None:
            quoted = marker.group("content")
            output.append(newline)
            lazy_paragraph_open = bool(quoted.strip()) and not bool(
                _BLOCKQUOTE_LAZY_INTERRUPT_RE.match(quoted)
            )
            continue
        if lazy_paragraph_open:
            if not content.strip():
                lazy_paragraph_open = False
                output.append(line)
            elif _BLOCKQUOTE_LAZY_INTERRUPT_RE.match(content):
                lazy_paragraph_open = False
                output.append(line)
            else:
                output.append(newline)
            continue
        output.append(line)
    return "".join(output)


def _as_github_reads_references(text: str) -> str:
    """Escape every entity reference GitHub shows literally but Python decodes.

    Such a reference is not a character on GitHub — it is the literal text of the
    reference, with the ampersand escaped. Rewriting it to ``&amp;…`` here makes
    this scanner read exactly what a reviewer sees, and keeps an over-long digit
    run away from the ``int()`` inside ``html.unescape`` that raises past 4300
    digits (hstack#1535).

    Escaping is safe even where the two readings already agree: ``&amp;`` +
    remainder unescapes back to the identical literal text, which is what both
    renderers show.
    """
    return _ENTITY_REFERENCE_RE.sub(
        lambda m: m.group(0) if _github_decodes_reference(m.group(0)) else "&amp;" + m.group(0)[1:],
        text,
    )


def _hold_references_literal(text: str) -> str:
    """Escape every reference once more so the HTML pass hands it back unchanged.

    ``HTMLParser`` decodes character references as an inseparable part of its
    tokenization, and it runs BEFORE the block-structure pass. Prefixing another
    ``&amp;`` makes that decode a no-op round trip — the parser turns
    ``&amp;#100;`` back into the six literal source characters ``&#100;`` — so
    the reference reaches the block pass in the form GitHub's own block parser
    sees, and ``_decode_references`` below is the ONLY place decoding happens.
    """
    return _ENTITY_REFERENCE_RE.sub(lambda m: "&amp;" + m.group(0)[1:], text)


def _decode_references(text: str) -> str:
    """Decode references at the ONE point GFM does: after block structure is fixed.

    GFM resolves block structure over undecoded source and only then decodes
    references while parsing inlines, so a decoded character is text — it cannot
    open a block, and it cannot COMPLETE a block start either. ``<&#100;iv>`` is
    the shape that proves enumeration cannot substitute for this ordering: ``d``
    is not a delimiter in any pattern, yet decoding it before the blockquote pass
    manufactured the paragraph-interrupting ``<div>`` that GitHub never forms,
    ended a lazy blockquote early, and exposed quoted prose to the scanner as a
    live claim (hstack#1535 review round 5). No refusal set can list the letters
    of every HTML block name, so the fix is the ordering, not a longer list.

    ``_as_github_reads_references`` has already rewritten every reference GitHub
    does NOT decode to ``&amp;…``, so this pass reproduces the renderer's reading
    for both kinds and no ``int()`` is attempted on an over-long digit run.
    """
    return unescape(text)


def _visible_prose(
    text: str,
    *,
    strip_quoted_spans: bool,
    strip_inline_code: bool,
    strip_blockquotes: bool,
) -> str:
    """Return normalized-visible prose for matching or source binding.

    Quoted spans are removed only for claim MATCHING because they are reported
    speech. They remain in the source BINDING: a live claim can put its scope in
    quotes (``approved, limited to "logging only"``), and editing that scope
    must invalidate the signature even though the quoted words are not
    themselves scanned as another claim. Inline code follows the same split:
    it cannot create a prose claim, but a code-formatted value that scopes a
    live claim remains authenticated source text.
    """
    without_fences = _strip_markdown_block_code(_as_github_reads_references(text))
    # HTML comments render as zero characters. Replacing one with whitespace
    # would invent a boundary in ``oper<!-- hidden -->ator approved`` and let
    # the rendered claim evade matching.
    without_comments = _strip_html_comments(without_fences)
    # Inline code and HTML tags are stripped in ONE combined left-to-right pass
    # (``_strip_inline_code``) so leftmost-match precedence — GitHub's own rule —
    # decides whether a given ``<`` or backtick opens a tag or a code span. A
    # separate "match code, then drop tags" order cannot: dropping tags first
    # empties a tag-only line into an artificial blank line that ends the span
    # early (round 3), and matching code first treats a backtick inside a tag
    # attribute as a delimiter that re-pairs across the claim (round 4).
    without_code = (
        _strip_inline_code(without_comments) if strip_inline_code else without_comments
    )
    # A tag-like ``<...`` that only closes across a blank line is not a tag GitHub
    # forms; defang its ``<`` so the HTML extractor renders the following prose as
    # visible instead of eating it as attribute text (hstack#1483 round 7).
    without_code = _defang_blank_line_crossing_tags(without_code)
    # ``strip_inline_code`` False means nothing has defanged the unformable tag
    # starts yet, so the extractor must do it rather than feed them to HTMLParser.
    without_code = _visible_html_text(
        _hold_references_literal(without_code), defang=not strip_inline_code
    )
    without_blockquotes = (
        _strip_markdown_blockquotes(without_code) if strip_blockquotes else without_code
    )
    visible = _decode_references(without_blockquotes)
    prose = _QUOTED_SPAN_RE.sub(" ", visible) if strip_quoted_spans else visible
    return _visible_link_text(prose)


def _visible_link_text(prose: str) -> str:
    """Links rendered as their visible label (inline, reference, defined shortcut); decoration removed."""
    reference_labels = {
        " ".join(match.group(1).split()).casefold()
        for match in _REFERENCE_DEFINITION_RE.finditer(prose)
    }
    visible_links = _INLINE_LINK_RE.sub(r"\1", prose)
    visible_links = _REFERENCE_LINK_RE.sub(r"\1", visible_links)

    def shortcut_label(match: re.Match[str]) -> str:
        label = match.group(1)
        normalized = " ".join(label.split()).casefold()
        return label if normalized in reference_labels else match.group(0)

    visible_links = _SHORTCUT_REFERENCE_RE.sub(shortcut_label, visible_links)
    return _MARKDOWN_DECORATION_RE.sub("", visible_links)


def strip_non_prose(text: str) -> str:
    """Remove everything that is not the author asserting something.

    Claims are only meaningful as prose ASSERTIONS. Fenced blocks, HTML
    comments and code spans are code; blockquotes and quoted spans are reported
    speech. Stripping all of them keeps documentation, quoted examples, incident
    reports, and the sign-off record itself from self-triggering the gate — the
    false-positive shape that made this PR block its own merge, since its
    description quotes a real forgery verbatim.
    """
    return _visible_prose(
        text,
        strip_quoted_spans=True,
        strip_inline_code=True,
        strip_blockquotes=True,
    )


_RENDER_MAX_ATTEMPTS = 3
# Backoff between render attempts. A sustained /markdown outage still fail-closes
# within this bounded window; a transient blip is absorbed (hstack#1483 round 16).
_RENDER_RETRY_BACKOFF_SECONDS = (1.0, 2.0)
# hstack#3344: POST /markdown is metered in its OWN window (GET /rate_limit does not show it) and
# every preflight of every open PR on the account spends it. When GitHub says the window is spent,
# the three 1-2 s attempts above are a guaranteed refusal, so wait for the reset instead. The TOTAL
# a process may sleep is capped; past the cap the gate refuses exactly as it always did.
_RENDER_RATE_WAIT_CAP_SECONDS = 900.0
_RENDER_RATE_RESET_GRACE_SECONDS = 5.0


@dataclass
class _RenderLedger:
    """Per-PROCESS /markdown bookkeeping (hstack#3344): the memo, what the scan spent, the rate wait taken."""

    memo: dict[str, str] = field(default_factory=dict)
    posts: int = 0
    memo_hits: int = 0
    rate_waited_seconds: float = 0.0

    def reset(self) -> None:
        """Forget every render and count, as a fresh process would start."""
        self.memo.clear()
        self.posts = self.memo_hits = 0
        self.rate_waited_seconds = 0.0


# The memo lives in THIS process and nowhere else, on purpose (hstack#3344). This gate exists to stop
# a same-UID agent from forging an operator decision, and a render cache in a file or an environment
# variable is exactly what that agent could seed with the benign render of a claim-carrying text.
# Reuse is limited to a byte-identical payload within one run, which is also all a preflight repeats.
_RENDER_LEDGER = _RenderLedger()


class _RenderRateLimited(Exception):
    """GitHub refused a /markdown POST because its rate-limit window is spent until ``reset_epoch``."""

    def __init__(self, status: int, reset_epoch: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.reset_epoch = reset_epoch
        self.detail = detail


class _HttpReply(NamedTuple):
    status: int
    headers: dict[str, str]  # lower-cased names
    body: str


_HTTP_STATUS_LINE_RE = re.compile(r"HTTP/\S+\s+(\d{3})\b")
_GH_HEADER_END_RE = re.compile(r"\r?\n\r?\n")


def _split_gh_http_reply(stdout: str) -> Optional[_HttpReply]:
    """Split ``gh api -i`` stdout (status line, headers, blank line, body); None without a status line.

    Only the header block in front of the body is removed: the body comes back untouched.
    """
    blank = _GH_HEADER_END_RE.search(stdout)
    head = stdout[: blank.start()] if blank else stdout
    body = stdout[blank.end() :] if blank else ""
    lines = head.splitlines()
    status_line = _HTTP_STATUS_LINE_RE.match(lines[0]) if lines else None
    if status_line is None:
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, separator, value = line.partition(":")
        if separator:
            headers[name.strip().lower()] = value.strip()
    return _HttpReply(int(status_line.group(1)), headers, body)


def _rate_limit_refusal(reply: Optional[_HttpReply], detail: str) -> Optional[_RenderRateLimited]:
    """The spent-window refusal ``reply`` carries (403/429, ``X-Ratelimit-Remaining: 0``, a reset), else None."""
    if reply is None or reply.status not in (403, 429) or reply.headers.get("x-ratelimit-remaining") != "0":
        return None
    reset = reply.headers.get("x-ratelimit-reset", "")
    if not (reset.isascii() and reset.isdigit()):
        return None
    return _RenderRateLimited(reply.status, int(reset), detail)


def _render_markdown_once(payload: str) -> tuple[Optional[str], str]:
    """One POST /markdown attempt: (rendered HTML, "") on success, else (None, error).

    Raises ``_RenderRateLimited`` instead of returning when GitHub answers that the /markdown
    window is spent: that failure repeats until the reset, so it must not burn the short backoff
    (hstack#3344). ``-i`` makes gh print the status line and headers before the body.
    """
    try:
        result = subprocess.run(
            ["gh", "api", "/markdown", "-i", "--method", "POST", "--input", "-"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"could not reach GitHub's Markdown renderer: {exc}"
    reply = _split_gh_http_reply(result.stdout)
    if result.returncode != 0:
        detail = result.stderr.strip()[:300]
        limited = _rate_limit_refusal(reply, detail)
        if limited is not None:
            raise limited
        return None, f"render failed (rc={result.returncode}): {detail}"
    if reply is None:
        # No status line: a gh that printed no headers (the pre-#3344 shape, and the stubs that
        # emulate it). Its stdout IS the body, exactly as before.
        return result.stdout, ""
    if not 200 <= reply.status < 300:
        return None, f"render answered HTTP {reply.status} with rc=0: {reply.body.strip()[:300]}"
    return reply.body, ""


def _utc_instant(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _wait_for_rate_reset(limited: _RenderRateLimited, location: str) -> None:
    """Sleep until the /markdown window reopens, or raise when the process may not wait that long."""
    wait = max(0.0, limited.reset_epoch + _RENDER_RATE_RESET_GRACE_SECONDS - time.time())
    budget = _RENDER_RATE_WAIT_CAP_SECONDS - _RENDER_LEDGER.rate_waited_seconds
    reset_at = f"{_utc_instant(limited.reset_epoch)} (X-Ratelimit-Reset={limited.reset_epoch})"
    if wait > budget:
        raise OperatorSignoffError(
            f"operator-signoff: GitHub's /markdown rate-limit window is spent until {reset_at}; waiting "
            f"{wait:.0f}s would exceed the {_RENDER_RATE_WAIT_CAP_SECONDS:.0f}s a process may wait "
            f"({_RENDER_LEDGER.rate_waited_seconds:.0f}s already spent) (fail-closed, hstack#3344): {limited.detail}"
        )
    print(
        f"operator-signoff: /markdown window spent (HTTP {limited.status}) for {location or '<surface>'}; "
        f"it resets at {reset_at}; sleeping {wait:.0f}s",
        file=sys.stderr,
    )
    if wait > 0:
        time.sleep(wait)
    _RENDER_LEDGER.rate_waited_seconds += wait


def _render_attempt(payload: str, location: str) -> tuple[Optional[str], str]:
    """One counted POST; if GitHub says the window is spent, wait for the reset and POST once more."""
    _RENDER_LEDGER.posts += 1
    try:
        return _render_markdown_once(payload)
    except _RenderRateLimited as limited:
        _wait_for_rate_reset(limited, location)
    _RENDER_LEDGER.posts += 1
    try:
        return _render_markdown_once(payload)
    except _RenderRateLimited as again:
        raise OperatorSignoffError(
            f"operator-signoff: GitHub's /markdown rate-limit window is still spent after waiting; it now "
            f"resets at {_utc_instant(again.reset_epoch)} (X-Ratelimit-Reset={again.reset_epoch}) "
            f"(fail-closed, hstack#3344): {again.detail}"
        ) from again


def _render_with_retries(payload: str, location: str) -> str:
    """POST ``payload`` up to ``_RENDER_MAX_ATTEMPTS`` times with backoff; raise (fail CLOSED) if none renders."""
    last_error = ""
    for attempt in range(_RENDER_MAX_ATTEMPTS):
        rendered, last_error = _render_attempt(payload, location)
        if rendered is not None:
            return rendered
        # Never swallow a transient failure silently: log every failed attempt,
        # NAMING the surface, so a blip a later attempt recovers from still says
        # WHICH surface (body / a specific comment / review) flapped.
        print(
            f"operator-signoff: /markdown render attempt {attempt + 1}/{_RENDER_MAX_ATTEMPTS} "
            f"for {location or '<surface>'} failed: {last_error}",
            file=sys.stderr,
        )
        if attempt + 1 < _RENDER_MAX_ATTEMPTS:
            time.sleep(_RENDER_RETRY_BACKOFF_SECONDS[min(attempt, len(_RENDER_RETRY_BACKOFF_SECONDS) - 1)])
    raise OperatorSignoffError(
        f"operator-signoff: GitHub Markdown render failed after {_RENDER_MAX_ATTEMPTS} "
        f"attempts to confirm a claim-bearing surface (fail-closed): {last_error}"
    )


def _render_markdown_via_github(text: str, location: str = "") -> str:
    """Render ``text`` to HTML with GitHub's own GFM renderer (POST /markdown).

    The authoritative answer to "what does a reviewer actually see", used to
    confirm a surface the fast regex path parsed as claim-free (hstack#1483
    option 4). Payload goes on stdin, not argv, so a large surface cannot exceed
    the command-line limit.

    Retries a transient failure up to ``_RENDER_MAX_ATTEMPTS`` times before
    failing CLOSED (hstack#1483 round 16): Option A renders EVERY claim-free
    surface, so without a retry a momentary GitHub blip would block an unrelated
    merge. A sustained outage still fail-closes within the bounded backoff window
    — soundness is preserved, only transient flaps are absorbed. The final error
    raises so the gate refuses rather than silently skip a possible hidden claim.

    A byte-identical payload is rendered once per process (hstack#3344): the
    JSON payload's sha256 keys an in-memory memo, so a body or comment repeated
    within one run costs no second POST. A spent /markdown window is waited out
    (bounded, see ``_wait_for_rate_reset``) rather than refused after three
    attempts that cannot succeed.
    """
    payload = json.dumps({"text": text, "mode": "gfm"})
    key = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    memoised = _RENDER_LEDGER.memo.get(key)
    if memoised is not None:
        _RENDER_LEDGER.memo_hits += 1
        return memoised
    rendered = _render_with_retries(payload, location)
    _RENDER_LEDGER.memo[key] = rendered
    return rendered


def _report_render_spend() -> None:
    """One stderr line per process: the real /markdown POSTs and memo hits the scan cost (hstack#3344)."""
    if _RENDER_LEDGER.posts or _RENDER_LEDGER.memo_hits:
        print(
            f"operator-signoff: /markdown renders={_RENDER_LEDGER.posts} memo_hits={_RENDER_LEDGER.memo_hits}",
            file=sys.stderr,
        )


# Indirection so tests can substitute a frozen offline renderer. Production reads
# GitHub live; the suite pins captured renders (kept identical to live output).
_MARKDOWN_RENDERER = _render_markdown_via_github


def _visible_prose_readings_of_rendered(rendered: str) -> tuple[str, ...]:
    """Every reviewer-visible, claim-matchable FLOW reading of rendered GitHub HTML.

    Reuses the HTML parse to drop the exact non-claim regions (``code`` / ``pre`` /
    ``blockquote``) from the clean HTML. GitHub's rendered text still carries inline
    "quoted" reported speech, which ``strip_non_prose`` removes for MATCHING (an
    incident report quoting a forgery is not the report asserting it); apply the same
    quoted-span removal so the backstop does not upgrade a quoted claim into a live
    one. Attribute text (tooltips / ``alt``) is NOT part of this flow — the caller
    scans each such value as its own region (``_html_attr_texts``).

    Returns MORE THAN ONE reading only where an out-of-flow element makes the node
    stream differ from the line a reader follows (``_HTML_OUT_OF_FLOW_TAGS``); the
    caller scans the union, so a claim visible under any of them is reported.
    """
    return tuple(
        dict.fromkeys(
            _QUOTED_SPAN_RE.sub(" ", reading) for reading in _visible_html_readings(rendered)
        )
    )


def _rendered_unresolvable_bidi(rendered: str, attr_texts: Sequence[str]) -> list[str]:
    """Unresolvable bidi controls GitHub DECODED into the surface a reviewer reads.

    ``_unresolvable_bidi_controls`` on the Markdown SOURCE sees only literal control
    characters, so ``&#x202B;this &#x200F;approved &#x200F;operator &#x200F;The&#x202C;``
    passed the refusal untouched: both scan paths kept the harmless source order and
    reported no claim, while GitHub decoded the references and a browser displayed
    "The operator approved this" (#1487 round-26 HIGH). The refusal must therefore
    key on what the READER sees, which is only known after the render.

    Checking the DECODED output is also what keeps the mirror-image bug away: a
    literal ``&#x202B;`` written inside a code span is documentation, and GitHub never
    decodes a character reference there (it comes back as ``&amp;#x202B;``), so no
    control character exists to refuse. Decoding the source ourselves would instead
    refuse that benign page — the very "code spans are literal" property this whole
    module exists to respect.

    Read on the WIDER visible text rather than on the quoted-span-stripped prose:
    an embedding opened inside a ``"quoted"`` span is not terminated by the closing
    quote, so its reordering still governs the prose that follows. Stripping the
    quoted span first would delete the control while its effect on the scanned text
    remained — a fail-open of exactly the shape above.

    A reordering ``dir`` is reported alongside the control characters: it is the
    same problem one level up, moving BOXES instead of glyphs, and it arrives on the
    same refusal so a caller need not tell the two apart.
    """
    controls = _unresolvable_bidi_controls("\n".join([_visible_html_text(rendered), *attr_texts]))
    return sorted({*controls, *_reordering_directions(rendered)})


def _claims_in_prose(prose: str, location: str, source_sha256: str) -> list[Claim]:
    claims: list[Claim] = []
    for kind, pattern in _CLAIM_PATTERNS:
        for match in pattern.finditer(prose):
            if _is_conditional(prose, match):
                continue
            start = max(0, match.start() - 60)
            end = min(len(prose), match.end() + 60)
            excerpt = " ".join(prose[start:end].split())
            claims.append(
                Claim(
                    kind=kind,
                    location=location,
                    excerpt=excerpt,
                    source_sha256=source_sha256,
                )
            )
    return claims


def _dedupe_claims(claims: Iterable[Claim]) -> list[Claim]:
    """Collapse the same finding surfaced by two readings into one entry.

    Every reading-union scan funnels through here, so scanning more orders never
    multiplies what an operator reads or what ``canonical_claims_sha256`` digests.
    """
    seen: set[tuple[str, str]] = set()
    unique: list[Claim] = []
    for claim in claims:
        if (claim.kind, claim.excerpt) not in seen:
            seen.add((claim.kind, claim.excerpt))
            unique.append(claim)
    return unique


def _claims_in_visible_reading(prose: str, location: str, source_sha256: str) -> list[Claim]:
    """Scan ``prose`` in the VISUAL order a reviewer reads it, not in source order.

    Reads every order a renderer could display (``_visible_readings``) and reports
    their union, de-duplicated, so a claim visible under either paragraph model is
    caught while the surface still yields one claim per distinct finding.
    """
    return _dedupe_claims(
        claim
        for reading in _visible_readings(prose)
        for claim in _claims_in_prose(reading, location, source_sha256)
    )


def _unresolvable_bidi_claim(controls: Sequence[str], location: str, source_sha256: str) -> Claim:
    """The refusal for a surface whose DISPLAYED order this gate cannot compute.

    Returned instead of a scan result, from either the source check or the rendered
    check, so both paths refuse in the same words and a caller cannot tell (or need
    to tell) which one fired.
    """
    return Claim(
        kind="unresolvable-bidi",
        location=location,
        excerpt=(
            "surface carries bidirectional formatting this gate cannot resolve to the order a "
            f"reader SEES ({', '.join(controls)}); remove the bidi control characters from it. "
            "Resolving what is displayed here needs the implicit half of the Unicode "
            "bidirectional algorithm, which reorders directional RUNS rather than reversing "
            "characters — refusing instead of scanning an order that may not be the displayed one"
        ),
        source_sha256=source_sha256,
    )


def _claims_in_rendered(text: str, location: str, source_sha256: str) -> list[Claim]:
    """Scan a fast-path-clean surface exactly as GitHub's own renderer displays it.

    The rendered HTML is the first point at which character references have been
    DECODED, so it is also the first point at which an entity-encoded bidi control
    is visible as a control — hence the refusal check lives here as well as on the
    source (see ``_rendered_unresolvable_bidi``).

    Scans EVERY flow reading the page admits, not just the node stream: an
    out-of-flow element renders its text away from the position it occupies in that
    stream, so the naive concatenation can splice foreign characters through a
    phrase the reader follows unbroken (hstack#1487 round-28 HIGH).
    """
    try:
        rendered = _MARKDOWN_RENDERER(text, location)
    except OperatorSignoffError as exc:
        # Name the surface so a fail-closed render error is diagnosable across
        # many comments/reviews (hstack#1483 round 10).
        raise OperatorSignoffError(f"{exc} [surface: {location}]") from exc
    attr_texts = _html_attr_texts(rendered)
    decoded_bidi = _rendered_unresolvable_bidi(rendered, attr_texts)
    if decoded_bidi:
        return [_unresolvable_bidi_claim(decoded_bidi, location, source_sha256)]
    regions = [*_visible_prose_readings_of_rendered(rendered), *attr_texts]
    # A ``title`` tooltip or image ``alt`` GitHub preserves is reviewer-visible but is
    # not part of the flow; each is scanned as its OWN region so a claim cannot span
    # two independent attributes (hstack#1483 rounds 14-15).
    return _dedupe_claims(
        claim
        for region in regions
        for claim in _claims_in_visible_reading(region, location, source_sha256)
    )


def find_claims(text: str, location: str, *, plain_text: bool = False) -> list[Claim]:
    """Detect operator-authorization claims in ``text`` for the merge gate.

    CONTRACT — binary presence, NOT exhaustive enumeration. The gate asks "is
    this surface claim-bearing?" and, if so, demands a signature; it does not need
    every claim listed. So when the fast regex path already finds a claim, the
    surface is known claim-bearing and the render is skipped even though the
    rendered pass might surface an ADDITIONAL hidden claim (hstack#1483 round 17).
    That omission is immaterial to soundness: every returned ``Claim`` carries
    ``source_sha256`` over the COMPLETE source (``_source_binding_text``) and the
    signed payload commits to it, so a hidden claim cannot be added or altered
    without changing ``source_sha256`` and invalidating the signature. Whenever
    the fast path finds NOTHING, the surface IS rendered and scanned in full.

    The regex strip (``strip_non_prose``) is a fast APPROXIMATION of GitHub's
    GFM rendering and can hide a claim GitHub shows as visible prose (the
    hstack#1483 round-8 bypass class: escaped backticks, raw-HTML blocks, inline
    links, HTMLParser leniency, ...). When that fast path finds no claim, confirm
    with GitHub's own renderer, exact by construction. There is no sound
    syntactic pre-filter to gate the round-trip on -- a 4-space line is code at
    top level but a VISIBLE paragraph inside a list item or blockquote
    (hstack#1483 round 16) -- so every claim-free surface is rendered; only a
    claim the fast path FOUND skips the network (Option A).

    ``plain_text`` surfaces (the PR TITLE) are the exception: GitHub shows a
    title VERBATIM, applying no Markdown, so its visible text is the raw text.
    Running the Markdown pipeline on one turned a title ``> The operator approved
    this`` into a suppressed blockquote and missed a header-visible claim
    (hstack#1483 round 13); scan the raw text instead.
    """
    # The surface is named on ANY parse failure, wrapped around the WHOLE
    # body because that is where the parsing actually happens: the fast path
    # parses inside ``strip_non_prose``, the rendered path inside
    # ``_html_attr_texts`` and ``_visible_prose_readings_of_rendered``, and
    # both run before the visible-reading step. An earlier revision wrapped
    # only that last step, which cannot raise the parser error at all -- so
    # the CLI still omitted the surface, and the test that "proved" it was
    # monkeypatching a function into raising something it never raises
    # (review of hstack#1636).
    try:

        # Bind the signed claim set to the complete semantically significant Markdown
        # source, not only the short diagnostic excerpt around the matching phrase.
        # Otherwise an agent can keep the literal "operator approved" words unchanged
        # while broadening what they authorize in a fence, formatting marker, or text
        # outside the excerpt window.
        binding_text = _source_binding_text(text)
        source_sha256 = hashlib.sha256(binding_text.encode("utf-8")).hexdigest()

        # Literal control characters are refused before anything else, including before
        # the network: a code span does not make one benign, since GitHub preserves it
        # verbatim there. Their ENTITY-ENCODED form does not exist yet at this point and
        # is caught after the render instead (``_rendered_unresolvable_bidi``).
        unresolvable = _unresolvable_bidi_controls(text)
        if unresolvable:
            return [_unresolvable_bidi_claim(unresolvable, location, source_sha256)]

        if plain_text:
            return _claims_in_visible_reading(text, location, source_sha256)
        claims = _claims_in_visible_reading(strip_non_prose(text), location, source_sha256)
        if not claims:
            # The fast regex path found no claim; confirm against GitHub's own
            # renderer, exact by construction. There is no sound syntactic pre-filter
            # to gate this on: a 4-space line is code at top level but a VISIBLE
            # paragraph inside a list item or blockquote (hstack#1483 round 16), so a
            # construct char-set trigger can never be both complete and selective.
            # Render every claim-free surface; only a claim the fast path FOUND skips
            # the network. No cheap re-guess of GFM (that pre-filter was itself an
            # unbounded approximation, rounds 9-10) and no record-stripping (the
            # renderer decides, which is what a fence inside raw HTML needs).
            claims = _claims_in_rendered(text, location, source_sha256)
        return claims

    except OperatorSignoffError as exc:
        if f"[surface: {location}]" in str(exc):
            raise
        raise OperatorSignoffError(f"{exc} [surface: {location}]") from exc

def canonical_claims_sha256(claims: Sequence[Claim]) -> str:
    """Digest every live claim, including its source location and visible prose."""
    encoded = json.dumps(
        [
            {
                "kind": claim.kind,
                "location": claim.location,
                "excerpt": claim.excerpt,
                "source_sha256": claim.source_sha256,
            }
            for claim in claims
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


EMPTY_CLAIMS_SHA256 = canonical_claims_sha256([])


def canonical_payload(
    repo: str,
    pr: int,
    head_sha: str,
    decision: str,
    statement: str,
    claims_sha256: str = EMPTY_CLAIMS_SHA256,
) -> bytes:
    """Build the exact byte string that gets signed and verified.

    Canonicalized from parsed FIELDS rather than the raw markdown so that
    GitHub's whitespace handling cannot change what was signed. The payload
    commits to repo + PR + head SHA + the complete current claim set. That makes
    a genuine sign-off non-replayable onto another PR, onto new code, or onto a
    broader claim an agent adds later without changing the head SHA.
    """
    statement_digest = hashlib.sha256(statement.encode("utf-8")).hexdigest()
    lines = (
        PAYLOAD_VERSION,
        f"repo={repo}",
        f"pr={pr}",
        f"head_sha={head_sha}",
        f"decision={decision}",
        f"statement_sha256={statement_digest}",
        f"claims_sha256={claims_sha256}",
    )
    return ("\n".join(lines) + "\n").encode("utf-8")


class TamperedRecordError(Exception):
    """A sign-off fence carries content the signature does not commit to.

    Distinct from a merely malformed block (skipped as "no record", which fails
    closed anyway): this is positive evidence that a signed record was edited
    after signing, so it is surfaced loudly rather than swallowed.
    """


# The exact field set ``canonical_payload`` commits to, plus ``statement``
# (committed as its sha256). A key outside this set is content the signature
# says nothing about.
_KNOWN_FIELDS = frozenset({"repo", "pr", "head_sha", "decision", "statement", "claims_sha256"})


def _parse_fields(raw: str) -> dict[str, str]:
    """Parse a record's fields, refusing anything the signature cannot cover.

    Silently taking the LAST duplicate (the historical behaviour) let an agent
    PREPEND a second ``statement:`` — or any unknown field — inside a genuine
    signed fence: the parser kept the signed value and verification passed,
    while a human reading the fence saw the injected line first. The signature
    covers the canonical payload, NOT the markdown, so a display/verify split
    is exactly the forgery this module exists to stop. Both shapes are now a
    loud refusal.
    """
    fields: dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        name, value = _signed_field(stripped, fields)
        fields[name] = value
    return fields


def _signed_field(stripped: str, fields: dict[str, str]) -> tuple[str, str]:
    """``(name, value)`` of one fence line; refuses a non-field, duplicate or unknown line."""
    if ":" not in stripped:
        # A colon-less line inside a signed fence is not a field, so the
        # signature says nothing about it — yet a reader sees it as part of
        # the record. Same unsigned-content-in-a-signed-fence class as a
        # duplicate/unknown field; refuse rather than silently drop it.
        raise TamperedRecordError(
            f"non-field line {stripped!r} inside a signed operator-signoff "
            f"fence. The signature covers only the canonical fields, so free "
            f"text here is unsigned content presented as if it were signed — "
            f"refusing the record."
        )
    key, _, value = stripped.partition(":")
    name = key.strip().lower()
    if name in fields:
        raise TamperedRecordError(
            f"duplicate '{name}' field inside a signed operator-signoff fence. "
            f"The signature commits to ONE value per field, so a second line "
            f"is content no signature covers — refusing the record rather "
            f"than silently picking one."
        )
    if name not in _KNOWN_FIELDS:
        raise TamperedRecordError(
            f"unknown '{name}' field inside a signed operator-signoff fence. "
            f"Only {sorted(_KNOWN_FIELDS)} are covered by the signature; "
            f"anything else is unsigned content presented as if it were "
            f"signed — refusing the record."
        )
    return name, value.strip()


def parse_records(text: str, location: str) -> list[SignoffRecord]:
    """Parse every sign-off record present in ``text``.

    A record is a fields fence IMMEDIATELY followed by a signature fence (only
    whitespace between). A fields fence with no adjacent signature is not a
    record — it surfaces later as an unbacked claim, which fails closed.

    Pairing is by ADJACENCY, not ordinal index. Zipping the Nth fields fence to
    the Nth signature fence (the old approach) mispairs whenever an unsigned or
    example fields fence precedes a genuine record: the real signature binds to
    the wrong fields and the genuine record is dropped, so a valid operator
    sign-off would be silently refused (hstack#1427 MEDIUM).
    """
    records: list[SignoffRecord] = []
    sig_matches = _official_fence_matches(_SIGNATURE_RE, text)
    for field_match in _official_fence_matches(_RECORD_RE, text):
        # The signature fence must start right after this fields fence, with
        # only whitespace between — that adjacency is what makes them one
        # record rather than two unrelated blocks elsewhere in the thread.
        gap_end = field_match.end()
        sig_match = next(
            (s for s in sig_matches if s.start() >= gap_end and not text[gap_end : s.start()].strip()),
            None,
        )
        if sig_match is None:
            continue
        records.append(_signed_record(field_match.group("fields"), sig_match.group("sig"), location))
    return records


def _signed_record(raw_fields: str, raw_signature: str, location: str) -> SignoffRecord:
    """One adjacent fields+signature pair as a record; refuses a malformed signed sibling."""
    fields = _parse_fields(raw_fields)
    required = ("repo", "pr", "head_sha", "decision", "claims_sha256")
    missing = [key for key in required if key not in fields]
    if missing:
        raise TamperedRecordError(
            f"signed operator-signoff record in {location} is missing required "
            f"field(s): {', '.join(missing)}; a malformed signed sibling must "
            "never be skipped beside a genuine record"
        )
    try:
        pr_number = int(fields["pr"])
    except ValueError as exc:
        raise TamperedRecordError(
            f"signed operator-signoff record in {location} has non-integer "
            f"pr={fields['pr']!r}; refusing the malformed signed record"
        ) from exc
    return SignoffRecord(
        repo=fields["repo"],
        pr=pr_number,
        head_sha=fields["head_sha"],
        decision=fields["decision"],
        statement=fields.get("statement", ""),
        claims_sha256=fields["claims_sha256"],
        signature=raw_signature.strip(),
        location=location,
    )


def has_signoff_record_attempt(text: str) -> bool:
    """Return true when text contains a purported approving record.

    The prose scanner deliberately strips code fences, but a complete sign-off
    record is itself an authorization assertion. Treat even a malformed or
    invalid-signature record as an obligation so ``has-claims`` cannot skip the
    verifier merely because the forgery lives entirely inside the fences.

    Any approving fields fence is also an obligation before a signature is
    attached. The HTML marker is only presentation metadata: deleting it and
    the signature together must not turn an official approval into "no claim"
    and bypass verification entirely.
    """
    return any(
        _APPROVE_FIELD_RE.search(_remove_default_ignorables(attempt.group("fields")))
        for attempt in _official_fence_matches(_RECORD_RE, text)
    )


def unsigned_official_approval_attempts(text: str) -> int:
    """Count approving records whose adjacent signature was removed.

    The record fence itself is the security-relevant assertion; its optional
    HTML marker is not authenticated syntax. Once ``decision: approve`` is
    present, deleting the marker and signature is positive tampering evidence.
    A second genuine record must not mask it.
    """
    signatures = _official_fence_matches(_SIGNATURE_RE, text)
    unsigned = 0
    for attempt in _official_fence_matches(_RECORD_RE, text):
        normalized_fields = _remove_default_ignorables(attempt.group("fields"))
        if _APPROVE_FIELD_RE.search(normalized_fields) is None:
            continue
        if not any(
            signature.start() >= attempt.end() and not text[attempt.end() : signature.start()].strip()
            for signature in signatures
        ):
            unsigned += 1
    return unsigned


def _run(
    cmd: Sequence[str],
    stdin_bytes: Optional[bytes] = None,
    pass_fds: Sequence[int] = (),
) -> subprocess.CompletedProcess[bytes]:
    """Run a subprocess, never swallowing its failure."""
    return subprocess.run(  # noqa: S603
        list(cmd),
        input=stdin_bytes,
        capture_output=True,
        check=False,
        pass_fds=tuple(pass_fds),
    )


def _require_ssh_keygen() -> str:
    if not SSH_KEYGEN_PATH.is_file() or not os.access(SSH_KEYGEN_PATH, os.X_OK):
        raise OperatorSignoffError(
            f"trusted ssh-keygen is missing or not executable at {SSH_KEYGEN_PATH} — "
            "operator sign-off signatures cannot be verified. Refusing to treat an "
            "unverifiable sign-off as valid."
        )
    return str(SSH_KEYGEN_PATH)


def verify_record(
    record: SignoffRecord,
    allowed_signers: str,
    expected_repo: str,
    expected_pr: int,
    expected_head_sha: str,
    expected_claims_sha256: str,
) -> tuple[Optional[VerifiedSignoff], Optional[str]]:
    """Verify one record. Returns ``(verified, error)`` — exactly one is non-None."""
    where = f"{record.location} (PR #{expected_pr})"
    binding_error = _record_binding_error(record, where, expected_repo, expected_pr, expected_head_sha)
    if binding_error is not None:
        return None, binding_error
    return _check_signature(record, allowed_signers, where, expected_claims_sha256)


def _check_signature(
    record: SignoffRecord, allowed_signers: str, where: str, expected_claims_sha256: str
) -> tuple[Optional[VerifiedSignoff], Optional[str]]:
    """Verify ``record``'s signature over its canonical payload against the enrolled principals."""
    ssh_keygen = _require_ssh_keygen()
    payload = canonical_payload(
        repo=record.repo, pr=record.pr, head_sha=record.head_sha, decision=record.decision,
        statement=record.statement, claims_sha256=record.claims_sha256,
    )
    # Anonymous, inherited descriptors close the final same-UID pathname race:
    # a watcher can inspect ssh-keygen's argv, but there is no named file it can
    # unlink or replace between our authenticated read and ssh-keygen's read.
    with tempfile.TemporaryFile() as signers_file, tempfile.TemporaryFile() as sig_file:
        signers_file.write(allowed_signers.encode("utf-8"))
        sig_file.write((record.signature + "\n").encode("utf-8"))
        signers_file.seek(0)
        sig_file.seek(0)
        principals = _enrolled_principals(ssh_keygen, signers_file, sig_file, where)
        if isinstance(principals, str):
            return None, principals
        outcome, last_error = _verify_against_principals(
            ssh_keygen, signers_file, sig_file, payload, principals,
            record=record, where=where, expected_claims_sha256=expected_claims_sha256,
        )
        if outcome is not None:
            return outcome
    return None, (
        f"operator sign-off in {where} carries an INVALID signature over its own "
        f"(repo={record.repo}, pr={record.pr}, head_sha={record.head_sha[:12]}) payload "
        f"under namespace '{SIGNATURE_NAMESPACE}' — the record's text and its signature "
        f"disagree (ssh-keygen: {last_error or 'verification failed'}); refusing."
    )


def _record_binding_error(record: SignoffRecord, where: str, expected_repo: str, expected_pr: int,
                          expected_head_sha: str) -> Optional[str]:
    """Why ``record`` is not bound to this repo/PR/head/approval/digest shape, or ``None`` when it is."""
    if record.repo != expected_repo:
        return (
            f"operator sign-off in {where} is bound to repo '{record.repo}' but this "
            f"merge is for repo '{expected_repo}' — a sign-off is not transferable "
            f"between repositories; refusing."
        )
    if record.pr != expected_pr:
        return (
            f"operator sign-off in {where} is bound to PR #{record.pr} but this merge "
            f"is for PR #{expected_pr} — a sign-off is not transferable between PRs; "
            f"refusing."
        )
    if record.head_sha != expected_head_sha:
        return (
            f"operator sign-off in {where} is bound to head SHA {record.head_sha[:12]} "
            f"but the current head is {expected_head_sha[:12]} — the code changed after "
            f"the operator signed. Re-request a sign-off for the current head; refusing."
        )
    if record.decision != "approve":
        return f"operator sign-off in {where} carries decision '{record.decision}', not 'approve' — refusing."
    if not re.fullmatch(r"[0-9a-f]{64}", record.claims_sha256):
        return (
            f"operator sign-off in {where} carries malformed claims_sha256 "
            f"{record.claims_sha256!r}; expected a lowercase 64-hex digest of every "
            "authorization claim and its location. Refusing."
        )
    return None


def _enrolled_principals(
    ssh_keygen: str, signers_file: IO[bytes], sig_file: IO[bytes], where: str
) -> list[str] | str:
    """The principals ``ssh-keygen -Y find-principals`` names for the signing key, or the refusal text."""
    inherited_fds = (signers_file.fileno(), sig_file.fileno())
    found = _run(
        [ssh_keygen, "-Y", "find-principals", "-s", f"/dev/fd/{sig_file.fileno()}",
         "-f", f"/dev/fd/{signers_file.fileno()}"],
        pass_fds=inherited_fds,
    )
    if found.returncode != 0:
        detail = found.stderr.decode("utf-8", errors="replace").strip()
        return (
            f"operator sign-off in {where} is signed by a key that is NOT enrolled in "
            f"the base-owned '{ALLOWED_SIGNERS_PATH}' — only a key the base branch "
            f"designates as the operator's can authorize a design decision "
            f"(ssh-keygen: {detail or 'no matching principals'}); refusing."
        )
    principals = [line.strip() for line in found.stdout.decode("utf-8").splitlines() if line.strip()]
    if not principals:
        return (
            f"operator sign-off in {where}: ssh-keygen found no principal for the "
            f"signing key in '{ALLOWED_SIGNERS_PATH}'; refusing."
        )
    return principals


def _verify_against_principals(
    ssh_keygen: str, signers_file: IO[bytes], sig_file: IO[bytes], payload: bytes, principals: list[str],
    *, record: SignoffRecord, where: str, expected_claims_sha256: str,
) -> tuple[Optional[tuple[Optional[VerifiedSignoff], Optional[str]]], str]:
    """``(verdict for the first principal whose signature verifies, "")``, else ``(None, last stderr)``."""
    last_error = ""
    inherited_fds = (signers_file.fileno(), sig_file.fileno())
    for principal in principals:
        signers_file.seek(0)
        sig_file.seek(0)
        verified = _run(
            [ssh_keygen, "-Y", "verify", "-f", f"/dev/fd/{signers_file.fileno()}", "-I", principal,
             "-n", SIGNATURE_NAMESPACE, "-s", f"/dev/fd/{sig_file.fileno()}"],
            stdin_bytes=payload,
            pass_fds=inherited_fds,
        )
        if verified.returncode == 0:
            return _verified_claims_outcome(record, principal, where, expected_claims_sha256), ""
        last_error = verified.stderr.decode("utf-8", errors="replace").strip()
    return None, last_error


def _verified_claims_outcome(
    record: SignoffRecord, principal: str, where: str, expected_claims_sha256: str
) -> tuple[Optional[VerifiedSignoff], Optional[str]]:
    if record.claims_sha256 != expected_claims_sha256:
        return None, (
            f"operator sign-off in {where} is cryptographically valid but "
            f"binds claim set {record.claims_sha256}, while the current PR "
            f"metadata has claim set {expected_claims_sha256}. A claim was "
            "added, removed, edited, or moved after the operator signed; "
            "re-request sign-off for the complete current claim set. Refusing."
        )
    return VerifiedSignoff(record=record, principal=principal), None


@dataclass(frozen=True)
class Source:
    """One piece of PR prose to scan: the body, a comment, or the title.

    ``plain_text`` marks a surface GitHub shows VERBATIM rather than rendering as
    Markdown — the PR title. Its visible text is the raw text, so it must be
    scanned without the Markdown strip/render pipeline (see ``find_claims``).
    """

    location: str
    text: str
    plain_text: bool = False


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    claims: list[Claim]
    verified: list[VerifiedSignoff]
    errors: list[str]


def verify_sources(
    sources: Sequence[Source],
    allowed_signers: Optional[str],
    repo: str,
    pr: int,
    head_sha: str,
) -> VerificationResult:
    """The gate.

    An authorization claim anywhere in the PR prose creates an obligation to
    prove it. No claim → no obligation → pass (this is why an un-adopting repo
    pays nothing). A claim with no verified record → loud refusal.
    """
    claims, binding_claims, records, tampered = _scan_sources(sources)
    # A signed fence edited after signing is unambiguous evidence of forgery,
    # so it refuses on its own — independent of the claim/obligation rule
    # below. It cannot fire on a repo that does not use this feature: no
    # operator-signoff fence, no error.
    if tampered:
        return _tampered_result(claims, tampered, pr=pr, head_sha=head_sha)

    if not claims:
        return VerificationResult(ok=True, claims=[], verified=[], errors=[])

    claim_summary = "; ".join(f'[{c.kind}] {c.location}: "{c.excerpt}"' for c in claims)

    if allowed_signers is None or not allowed_signers.strip():
        return _no_trust_root_result(claims, claim_summary, pr=pr, head_sha=head_sha)

    expected_claims_sha256 = canonical_claims_sha256(binding_claims)
    verified, errors, invalid_record_errors = _verify_records(
        records, allowed_signers, repo=repo, pr=pr, head_sha=head_sha, expected_claims_sha256=expected_claims_sha256,
    )
    if not verified:
        errors.append(_unverified_claims_error(claims, claim_summary, repo=repo, pr=pr, head_sha=head_sha,
                                               expected_claims_sha256=expected_claims_sha256))
        return VerificationResult(ok=False, claims=claims, verified=[], errors=errors)

    # Every displayed record must authenticate. An authentic earlier-head
    # record is merely superseded; a forged earlier-head record is still forged
    # prose and cannot be hidden beside a genuine current approval.
    if invalid_record_errors:
        return VerificationResult(ok=False, claims=claims, verified=verified, errors=invalid_record_errors)
    return VerificationResult(ok=True, claims=claims, verified=verified, errors=[])


def _tampered_result(claims: list[Claim], tampered: list[str], *, pr: int, head_sha: str) -> VerificationResult:
    return VerificationResult(
        ok=False,
        claims=claims,
        verified=[],
        errors=[
            f"PR #{pr} (head {head_sha[:12]}) carries an operator-signoff record whose "
            f"fence contains content no signature covers — {'; '.join(tampered)}. The "
            f"signature commits to the canonical payload, not to the markdown, so "
            f"unsigned lines inside a signed fence read as authorized while being "
            f"nothing of the kind. Refusing (hstack#1427)."
        ],
    )


def _scan_sources(sources: Sequence[Source]) -> tuple[list[Claim], list[Claim], list[SignoffRecord], list[str]]:
    """``(claims incl. record attempts, binding claims, parsed records, tampered-fence reasons)``."""
    claims: list[Claim] = []
    binding_claims: list[Claim] = []
    records: list[SignoffRecord] = []
    tampered: list[str] = []
    for source in sources:
        source_claims = find_claims(source.text, source.location, plain_text=source.plain_text)
        claims.extend(source_claims)
        binding_claims.extend(source_claims)
        if has_signoff_record_attempt(source.text):
            claims.append(_record_attempt_claim(source.location))
        try:
            records.extend(parse_records(source.text, source.location))
        except TamperedRecordError as exc:
            tampered.append(f"{source.location}: {exc}")
        unsigned_attempts = unsigned_official_approval_attempts(source.text)
        if unsigned_attempts:
            tampered.append(
                f"{source.location}: {unsigned_attempts} official approving "
                "operator-signoff record(s) have no adjacent signature fence"
            )
    return claims, binding_claims, records, tampered


def _record_attempt_claim(location: str) -> Claim:
    return Claim(
        kind="operator-signoff-record",
        location=location,
        excerpt="complete operator-signoff record asserts decision=approve",
    )


def _no_trust_root_result(claims: list[Claim], claim_summary: str, *, pr: int, head_sha: str) -> VerificationResult:
    return VerificationResult(
        ok=False,
        claims=claims,
        verified=[],
        errors=[
            f"PR #{pr} (head {head_sha[:12]}) asserts operator authorization "
            f"{len(claims)} time(s) — {claim_summary} — but the base branch carries no "
            f"'{ALLOWED_SIGNERS_PATH}', so NO operator sign-off can be verified for this "
            f"repo. An asserted operator decision that cannot be verified is exactly the "
            f"forgery this gate exists to stop (hstack#1427). Either enroll the operator's "
            f"signing key on the base branch and attach a signed record, or remove the "
            f"authorization claim and escalate with 'USER DECISION REQUIRED:' instead. "
            f"Refusing."
        ],
    )


def _unverified_claims_error(
    claims: list[Claim], claim_summary: str, *, repo: str, pr: int, head_sha: str, expected_claims_sha256: str
) -> str:
    return (
        f"PR #{pr} (head {head_sha[:12]}) asserts operator authorization {len(claims)} "
        f"time(s) — {claim_summary} — with NO verified operator sign-off record for this "
        f"head. Per CLAUDE.md a DESIGN_CONFLICT / design decision requires an actual "
        f"operator decision, and prose is not one: every agent posts under the operator's "
        f"own credentials, so an unsigned assertion carries zero evidence (hstack#1427). "
        f"Attach a record signed with a key enrolled in the base-owned "
        f"'{ALLOWED_SIGNERS_PATH}' (generate with: scripts/operator_signoff.py sign "
        f"--repo {repo} --pr {pr} --head-sha {head_sha} --claims-sha256 "
        f"{expected_claims_sha256} --key <operator-key>), or drop "
        f"the claim. Refusing."
    )


def _verify_records(
    records: list[SignoffRecord], allowed_signers: str, *, repo: str, pr: int, head_sha: str,
    expected_claims_sha256: str,
) -> tuple[list[VerifiedSignoff], list[str], list[str]]:
    """``(verified current-head records, every error, the invalid-record errors)``."""
    verified: list[VerifiedSignoff] = []
    errors: list[str] = []
    invalid_record_errors: list[str] = []
    for record in records:
        is_current_record = (
            record.repo == repo and record.pr == pr and record.head_sha == head_sha
        )
        # Superseded records may remain in the PR thread, but "stale" is not a
        # license to carry forged prose. Authenticate an old record against its
        # own signed identity and claim digest. Only an authentic stale record
        # is harmless; an invalid sibling must not be masked by one genuine
        # current-head approval.
        ok_record, error = _verify_record_in_context(
            record, allowed_signers, is_current_record, errors,
            repo=repo, pr=pr, head_sha=head_sha, expected_claims_sha256=expected_claims_sha256,
        )
        if ok_record is not None and is_current_record:
            verified.append(ok_record)
        elif error is not None:
            errors.append(error)
            invalid_record_errors.append(error)
    return verified, errors, invalid_record_errors


def _verify_record_in_context(
    record: SignoffRecord, allowed_signers: str, is_current_record: bool, errors: list[str], *,
    repo: str, pr: int, head_sha: str, expected_claims_sha256: str,
) -> tuple[Optional[VerifiedSignoff], Optional[str]]:
    """Verify a current record against this head, or a stale one against its OWN signed identity."""
    if is_current_record:
        return verify_record(record=record, allowed_signers=allowed_signers, expected_repo=repo, expected_pr=pr,
                             expected_head_sha=head_sha, expected_claims_sha256=expected_claims_sha256)
        # Keep the useful replay/head-mismatch diagnostic for the case
        # where no current record exists, then independently prove that
        # this displayed stale record is at least authentic in its own
        # context before permitting a genuine current sibling to mask it.
    _ignored, context_error = verify_record(
        record=record, allowed_signers=allowed_signers, expected_repo=repo, expected_pr=pr,
        expected_head_sha=head_sha, expected_claims_sha256=expected_claims_sha256,
    )
    ok_record, error = verify_record(
        record=record, allowed_signers=allowed_signers, expected_repo=record.repo, expected_pr=record.pr,
        expected_head_sha=record.head_sha, expected_claims_sha256=record.claims_sha256,
    )
    if ok_record is not None and context_error is not None:
        errors.append(context_error)
    return ok_record, error


def _read_authenticated_text(
    path: Path,
    expected_sha256: Optional[str],
    label: str,
) -> str:
    """Read once, authenticate those exact bytes, then decode them."""
    data = path.read_bytes()
    if expected_sha256 is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise OperatorSignoffError(f"{label} snapshot digest is malformed: {expected_sha256!r}")
        actual = hashlib.sha256(data).hexdigest()
        if actual != expected_sha256:
            raise OperatorSignoffError(
                f"{label} snapshot changed after capture (expected sha256="
                f"{expected_sha256}, observed={actual}); refusing mutable PR metadata"
            )
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise OperatorSignoffError(f"{label} snapshot is not valid UTF-8: {exc}") from exc


def _read_json_sources(
    body_file: Optional[Path], comments_file: Optional[Path], title: Optional[str] = None,
    reviews_file: Optional[Path] = None, review_comments_file: Optional[Path] = None,
    body_sha256: Optional[str] = None, comments_sha256: Optional[str] = None,
    reviews_sha256: Optional[str] = None, review_comments_sha256: Optional[str] = None,
) -> list[Source]:
    """Collect every author-controlled surface a claim can hide in.

    A claim (or a forged record) in the PR TITLE or a PR REVIEW body is just as
    binding as one in the body, but earlier only body+comments were scanned —
    so a title/review claim bypassed the gate entirely (hstack#1427 HIGH). The
    scanned set is deliberately: title, body, issue comments, review bodies,
    and inline diff-thread comments. NOT commit messages or linked issues —
    those are not part of the
    PR-thread authorization surface; that boundary is intentional, not an
    oversight, so a future finding on them is a scope decision, not a bug.

    NO surface is skipped and NO region of one is redacted. Every byte of every
    scanned surface — bot-published or agent-writable, the CI reviewer's own
    Agent Review verdict included — reaches the scanner.

    That completeness was bought upstream rather than here. Always-rendering a
    claim-free surface made the gate read the reviewer's verdict comments, which
    quote the very authorization phrases they warn about, so the gate refused its
    own PR; earlier shapes of this function answered that by skipping, then by
    redacting, the reviewer's severity sections. Both left a region the gate never
    read, and ``github-actions[bot]`` is the login of EVERY Actions workflow in the
    repo, so a ``pull_request`` workflow added by the PR itself could publish into
    it. ``agent-review.sh`` now renders every finding description as an inline code
    span (hstack#1524), so a verdict no longer READS as a claim and there is
    nothing left to exempt.
    """
    sources: list[Source] = []
    if title:
        sources.append(Source(location="PR title", text=title, plain_text=True))
    if body_file is not None:
        sources.append(Source(location="PR body", text=_read_authenticated_text(body_file, body_sha256, "PR body")))
    if comments_file is not None:
        sources.extend(_json_surface_sources(
            comments_file, comments_sha256, digest_label="issue comments", file_label="comments file",
            object_noun="comment", location_prefix="comment", skip_blank=False,
        ))
    if reviews_file is not None:
        sources.extend(_json_surface_sources(
            reviews_file, reviews_sha256, digest_label="PR reviews", file_label="reviews file",
            object_noun="review", location_prefix="review", skip_blank=True,
        ))
    if review_comments_file is not None:
        sources.extend(_json_surface_sources(
            review_comments_file, review_comments_sha256, digest_label="inline review comments",
            file_label="review comments file", object_noun="comment", location_prefix="inline review comment",
            skip_blank=True,
        ))
    return sources


def _json_surface_sources(
    path: Path, sha256: Optional[str], *, digest_label: str, file_label: str, object_noun: str,
    location_prefix: str, skip_blank: bool,
) -> list[Source]:
    """One Source per entry of an authenticated JSON list of ``{id, body, user}`` objects."""
    raw = json.loads(_read_authenticated_text(path, sha256, digest_label))
    if not isinstance(raw, list):
        raise OperatorSignoffError(
            f"{file_label} '{path}' must contain a JSON list of {object_noun} objects; got {type(raw).__name__}"
        )
    sources: list[Source] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise OperatorSignoffError(f"{file_label} '{path}' contains a non-object entry: {entry!r}")
        body = entry.get("body")
        if not isinstance(body, str):
            raise OperatorSignoffError(
                f"{file_label} '{path}' entry {entry.get('id')!r} has "
                f"non-string or missing body: {type(body).__name__}"
            )
        if skip_blank and not body.strip():
            continue
        user = entry.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        who = login if isinstance(login, str) else "unknown"
        sources.append(Source(location=f"{location_prefix} {entry.get('id')} by @{who}", text=body))
    return sources


def _statement_token_outcome(token: str, result: VerificationResult) -> tuple[str, int]:
    """Scan the verified records for ``token``: ("named"|"enumerated"|"absent", n).

    EXACTLY ONE, and it must be this one. A plain substring test let a single
    signed statement carry arbitrarily many candidate tokens, so an actor could
    enumerate a window of them, obtain ONE signature over the lot, and then
    publish or edit a verdict matching any member of it (agent-review HIGH on
    hstack#1748 round 18). Counting the PREFIX rather than the digest is what
    makes the check refuse the enumeration itself rather than merely the tokens
    it failed to guess.

    Records are walked in verification order and the FIRST one that decides
    ends the scan, so an enumerating statement is refused even when a later
    record would have named the token cleanly.
    """
    prefix = token.rsplit(":", 1)[0] + ":"
    for item in result.verified:
        statement = item.record.statement
        if statement.count(prefix) == 1 and statement.count(token) == 1:
            return "named", 1
        if statement.count(prefix) > 1:
            return "enumerated", statement.count(prefix)
    return "absent", 0


def _report_statement_token_refusal(
    outcome: str, named: int, token: str, result: VerificationResult, pr: int, head_sha: str
) -> None:
    """Print the refusal that matches the scan outcome. Never returns success."""
    if outcome == "enumerated":
        print(
            f"ERROR: a VERIFIED sign-off on PR #{pr} head {head_sha[:12]} "
            f"names {named} verdict tokens in one statement. A sign-off is a "
            f"decision about ONE verdict; a statement enumerating several is a "
            f"signature over whichever of them turns out to be convenient, and "
            f"is refused.",
            file=sys.stderr,
        )
        return
    print(
        f"ERROR: no VERIFIED operator sign-off on PR #{pr} head {head_sha[:12]} "
        f"carries {token!r} in its statement. "
        f"{len(result.verified)} record(s) verified here, and none of them is a "
        f"signature over that fact. Re-sign with a --statement containing it.",
        file=sys.stderr,
    )


def _require_statement_token(token: str, result: VerificationResult, pr: int, head_sha: str) -> int:
    """0 iff a record that VERIFIED here carries ``token`` in its statement.

    This is the whole point of ``--require-statement-token``: the caller's
    discharge decision becomes the EXIT STATUS of a signature check performed
    over statement bytes this process just authenticated, instead of the
    presence of a substring inside a handoff file some earlier process wrote.
    A same-UID watcher that rewrites such a file cannot rewrite this answer
    without producing a signature over the token (agent-review HIGH on
    hstack#1748).
    """
    if not token.strip():
        print(
            "ERROR: --require-statement-token was given an empty token. An empty "
            "token matches every statement, which would turn this check into a "
            "no-op; refusing.",
            file=sys.stderr,
        )
        return 1
    outcome, named = _statement_token_outcome(token, result)
    if outcome == "named":
        return 0
    _report_statement_token_refusal(outcome, named, token, result, pr, head_sha)
    return 1


def _sources_from_args(args: argparse.Namespace) -> list[Source]:
    """Every scanned PR surface named by the snapshot arguments ``verify``/``has-claims``/``claims-digest`` share."""
    return _read_json_sources(
        args.body_file,
        args.comments_file,
        args.title,
        args.reviews_file,
        args.review_comments_file,
        args.body_sha256,
        args.comments_sha256,
        args.reviews_sha256,
        args.review_comments_sha256,
    )


def _cmd_verify(args: argparse.Namespace) -> int:
    allowed_signers = _allowed_signers_from_args(args)
    sources = _sources_from_args(args)
    result = verify_sources(sources=sources, allowed_signers=allowed_signers, repo=args.repo, pr=args.pr,
                            head_sha=args.head_sha)
    for error in result.errors:
        print(f"ERROR: {error}", file=sys.stderr)
    if not result.ok:
        return 1
    if args.require_statement_token is not None:
        token_rc = _require_statement_token(
            args.require_statement_token, result, args.pr, args.head_sha
        )
        if token_rc != 0:
            return token_rc
    if result.verified:
        for item in result.verified:
            print(
                f"operator sign-off VERIFIED for PR #{args.pr} head "
                f"{args.head_sha[:12]} — principal '{item.principal}' via "
                f"{item.record.location}"
            )
    else:
        print(f"no operator-authorization claim asserted on PR #{args.pr} — gate not engaged")
    return 0


def _allowed_signers_from_args(args: argparse.Namespace) -> Optional[str]:
    signers_path: Optional[Path] = args.allowed_signers
    if signers_path is None:
        return None
    # An EXPLICITLY passed path that cannot be read is an operational
    # failure, not "this repo has no trust root". Conflating them made the
    # diagnostic lie — it told the operator the base carries no signers
    # file when the real fault was a bad path or permissions, sending them
    # to enroll a key that is already enrolled.
    try:
        return _read_authenticated_text(signers_path, args.allowed_signers_sha256, "allowed signers")
    except OSError as exc:
        raise OperatorSignoffError(
            f"--allowed-signers '{signers_path}' was supplied but could not be "
            f"read: {exc.strerror or exc}. Refusing rather than proceeding as if "
            f"the base branch carried no operator signers file, which would "
            f"report a missing trust root instead of this unreadable path."
        ) from exc


def _cmd_has_claims(args: argparse.Namespace) -> int:
    """Report whether the PR asserts operator authorization.

    rc=0 → a claim is present (the caller must verify).
    rc=NO_CLAIMS_EXIT_CODE (10) → evaluated cleanly, no claim.
    anything else → an error the caller MUST treat as fail-closed.

    The distinct no-claims sentinel is load-bearing. Exit 1 must NOT mean "no
    claim": Python exits 1 for failures BEFORE main() can remap them (a syntax
    error in the module, a failed import, argparse internals), and the caller
    reads "no claim → skip verification". Overloading 1 would turn any such
    crash into a silent fail-OPEN. With 10 reserved for the only clean
    no-claim answer, every crash path (1/2/3/127/…) lands in the caller's
    fail-closed branch by construction.

    Lets the caller honour "no claim → no obligation" BEFORE resolving the
    base-owned trust root: the gate previously fetched the signers file first,
    so a transient fetch failure refused a PR that never claimed anything.
    has-claims resolves NO trust root and checks NO signature. It is not
    network-free, though: under Option A (hstack#1483 round 16) a claim-free
    surface is confirmed against GitHub's renderer, since no syntactic
    pre-filter can soundly rule out a hidden claim without rendering.
    """
    sources = _sources_from_args(args)
    claims: list[Claim] = []
    for source in sources:
        claims.extend(find_claims(source.text, source.location, plain_text=source.plain_text))
        if has_signoff_record_attempt(source.text):
            claims.append(_record_attempt_claim(source.location))
    if not claims:
        return NO_CLAIMS_EXIT_CODE
    for claim in claims:
        print(f'claim [{claim.kind}] {claim.location}: "{claim.excerpt}"')
    return 0


def _cmd_claims_digest(args: argparse.Namespace) -> int:
    """Print the digest a sign-off must bind for the supplied PR snapshot."""
    sources = _sources_from_args(args)
    claims = [
        claim
        for source in sources
        for claim in find_claims(source.text, source.location, plain_text=source.plain_text)
    ]
    print(canonical_claims_sha256(claims))
    return 0


def _require_single_line_statement(statement: str) -> None:
    """Refuse a statement the emitted record could not carry back intact.

    The signature commits to the statement's ORIGINAL bytes, but the record
    serialises it as one ``statement: <text>`` line which the parser reads back
    with ``.strip()``. So a statement containing a newline, or with leading or
    trailing whitespace, signs one byte string and publishes another: the
    operator would hand over a record that this module then rejects as an
    INVALID SIGNATURE — the single most alarming possible output, produced by
    correct operator behaviour. Fail here, where the fix is obvious, rather
    than at verification time where it looks like an attack.
    """
    if statement != statement.strip():
        raise OperatorSignoffError(
            "--statement has leading or trailing whitespace, which the record "
            "parser strips — the signature would cover bytes the published "
            "record does not carry, and verification would reject it as an "
            "invalid signature. Re-run with the surrounding whitespace removed."
        )
    if statement and statement.splitlines(keepends=True) != [statement]:
        raise OperatorSignoffError(
            "--statement contains a line break, but a record serialises it as a "
            "single 'statement:' line — everything after the break would be "
            "dropped from the published record while the signature still covers "
            "it, so verification would reject it as an invalid signature. "
            "Re-run with the statement on one line."
        )


def _cmd_sign(args: argparse.Namespace) -> int:
    ssh_keygen = _require_ssh_keygen()
    _require_single_line_statement(args.statement)
    if not re.fullmatch(r"[0-9a-f]{64}", args.claims_sha256):
        raise OperatorSignoffError(
            "--claims-sha256 must be the lowercase 64-hex digest emitted by "
            "operator_signoff.py claims-digest for the complete current PR metadata"
        )
    payload = canonical_payload(
        repo=args.repo,
        pr=args.pr,
        head_sha=args.head_sha,
        decision="approve",
        statement=args.statement,
        claims_sha256=args.claims_sha256,
    )
    signature = _ssh_sign(ssh_keygen, payload, key=args.key, pr=args.pr)
    _print_signed_record(args, signature)
    return 0


def _ssh_sign(ssh_keygen: str, payload: bytes, *, key: Path, pr: int) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        payload_file = Path(tmp) / "payload"
        payload_file.write_bytes(payload)
        signed = _run(
            [
                ssh_keygen,
                "-Y",
                "sign",
                "-f",
                str(key),
                "-n",
                SIGNATURE_NAMESPACE,
                str(payload_file),
            ]
        )
        if signed.returncode != 0:
            detail = signed.stderr.decode("utf-8", errors="replace").strip()
            raise OperatorSignoffError(
                f"ssh-keygen failed to sign the operator sign-off payload for PR "
                f"#{pr} with key '{key}': {detail or 'unknown error'}"
            )
        return (payload_file.with_suffix(".sig")).read_text(encoding="utf-8").strip()


def _print_signed_record(args: argparse.Namespace, signature: str) -> None:
    print("<!-- hstack:operator-signoff:v2 -->")
    print("```operator-signoff")
    print(f"repo: {args.repo}")
    print(f"pr: {args.pr}")
    print(f"head_sha: {args.head_sha}")
    print("decision: approve")
    print(f"statement: {args.statement}")
    print(f"claims_sha256: {args.claims_sha256}")
    print("```")
    print("```operator-signoff-signature")
    print(signature)
    print("```")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    verify = sub.add_parser("verify", help="verify asserted operator sign-off on a PR")
    verify.add_argument("--repo", required=True, help="owner/name")
    verify.add_argument("--pr", required=True, type=int)
    verify.add_argument("--head-sha", required=True)
    verify.add_argument(
        "--allowed-signers",
        type=Path,
        default=None,
        help=f"path to the base-ref copy of {ALLOWED_SIGNERS_PATH}",
    )
    verify.add_argument("--allowed-signers-sha256", default=None)
    _add_snapshot_args(verify, with_help=True)
    verify.add_argument(
        "--require-statement-token",
        default=None,
        help=(
            "succeed only when a record that VERIFIED carries this token in its "
            "statement; the caller then reads the ANSWER off this exit status "
            "rather than off a mutable handoff file"
        ),
    )
    verify.set_defaults(func=_cmd_verify)
    _add_claim_parsers(sub)
    _add_sign_parser(sub)
    return parser


def _add_snapshot_args(parser: argparse.ArgumentParser, *, with_help: bool) -> None:
    """The PR-metadata snapshot arguments (files + their captured digests), in their historical order."""

    def helped(text: str) -> dict[str, str]:
        return {"help": text} if with_help else {}

    parser.add_argument("--body-file", type=Path, default=None, **helped("file containing the PR body"))
    parser.add_argument("--body-sha256", default=None)
    parser.add_argument("--comments-file", type=Path, default=None, **helped("JSON list of issue comments"))
    parser.add_argument("--comments-sha256", default=None)
    parser.add_argument("--title", default=None, **helped("the PR title"))
    parser.add_argument("--reviews-file", type=Path, default=None, **helped("JSON list of PR reviews"))
    parser.add_argument("--reviews-sha256", default=None)
    parser.add_argument(
        "--review-comments-file", type=Path, default=None, **helped("JSON list of inline PR review comments")
    )
    parser.add_argument("--review-comments-sha256", default=None)


def _add_claim_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    has_claims = sub.add_parser(
        "has-claims",
        help="exit 0 if the PR asserts operator authorization, 10 if it claims nothing",
    )
    _add_snapshot_args(has_claims, with_help=True)
    has_claims.set_defaults(func=_cmd_has_claims)

    claims_digest = sub.add_parser(
        "claims-digest",
        help="print the digest of every authorization claim in a PR metadata snapshot",
    )
    _add_snapshot_args(claims_digest, with_help=False)
    claims_digest.set_defaults(func=_cmd_claims_digest)


def _add_sign_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    sign = sub.add_parser("sign", help="produce a signed sign-off record (operator use)")
    sign.add_argument("--repo", required=True, help="owner/name")
    sign.add_argument("--pr", required=True, type=int)
    sign.add_argument("--head-sha", required=True)
    sign.add_argument("--key", required=True, type=Path, help="operator signing key")
    sign.add_argument("--statement", required=True, help="what is being authorized, in the operator's words")
    sign.add_argument(
        "--claims-sha256",
        required=True,
        help="digest emitted by claims-digest for the complete current PR metadata",
    )
    sign.set_defaults(func=_cmd_sign)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result: int = args.func(args)
        return result
    except OperatorSignoffError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        # An UNEXPECTED exception must never share an exit code with a
        # meaningful result. `has-claims` uses rc=0 (claim present) and rc=10
        # (no claim); Python's default uncaught-exception exit is 1. Mapping any
        # unexpected failure to 3 keeps a crash out of BOTH meaningful codes, so
        # the gate never reads it as a verdict — a crashed scanner fails CLOSED
        # (every caller treats rc>=2 as a hard error) rather than fail-OPEN as
        # "no claim → skip verification". The rc=10 sentinel is what makes this
        # airtight even for failures BEFORE main() runs (which still exit 1).
        print(f"ERROR: unexpected failure in operator_signoff: {exc!r}", file=sys.stderr)
        return 3
    finally:
        # Every claim scan (verify, has-claims, claims-digest) ends here, refusal or not, so
        # the janitor's /markdown spend is visible per preflight (hstack#3344).
        _report_render_spend()


if __name__ == "__main__":
    sys.exit(main())
