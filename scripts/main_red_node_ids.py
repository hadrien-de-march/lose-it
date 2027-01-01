"""The names of the failing tests, read from the short summary of pytest in a job log.

Apart from the bisect policy (:mod:`main_red_attribution`): this module knows the log's grammar and nothing of commits.
A line that does not show where its test's name ends is never guessed at. :func:`failing_node_ids` refuses the whole
log for it; :func:`read_failing_names` leaves that line out and names it, so one such line never costs the names beside
it (ported from the reference consumer, whose alert stayed without a culprit for it).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

FAILED_ANCHOR_RE = re.compile(r"(?:^|\s)FAILED\s+")
r"""Where a ``FAILED <nodeid>`` entry starts in pytest's short summary.

Not anchored at the start of the line: a job log line arrives prefixed with the
job name, step name and an ISO timestamp, so ``^FAILED`` would match nothing in
the very logs this reads. The node id itself is NOT part of this pattern — it
is recovered by :func:`_scan_node_id`, a bracket-depth scan rather than a
regex, because no fixed-nesting regex can preserve a pytest parameter's
contents. ``\S+::\S+`` (the original form) stopped at the first space and
captured ``test_x[foo`` out of ``test_x[foo bar]``, which then probes as a
nonexistent test, reads back as ``UNRUNNABLE`` and blocks the attribution of a
failure the log named correctly. Widening it to allow
ONE level of bracket nesting (``test_x[a-[1, 2]]``) still truncated
``test_x[foo::bar baz]`` to ``test_x[foo::bar`` (the ``::`` inside the
parameter was read as a node separator) and ``test_x[foo]bar]`` to
``test_x[foo]`` (a value containing a literal ``]`` closed the match early) —
both are real pytest parameter shapes, since pytest never escapes a
parametrize id's own repr.
"""


COLOUR = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
"""A terminal colour code. A run that forces colour writes one right before ``FAILED`` and others inside the name.
pytest escapes a control character of a parameter, so none of them belongs to a name."""

LINE_BOUNDARY = "\r\n"
"""Characters that END a node-id scan whatever its bracket depth.

A node id never spans lines — that is a fact about pytest's grammar, not a
tolerance — so the scan stops here even mid-bracket. Without this bound an
unmatched ``[`` keeps depth above zero forever and every subsequent newline is
just more whitespace, so ONE malformed line swallows the entire remainder of
the job log into a single bogus id. The old
fixed-nesting regex could not run past a line; a scan can, so the bound has to
be written down.
"""


def _scan_node_id(text: str, start: int) -> tuple[str, bool]:
    """The node id beginning at ``start``, found by SCANNING, not matching.

    Returns ``(token, unterminated)``: the scanned text, and whether the scan
    ended with an open bracket still unclosed.

    A node id ends at the first whitespace character encountered while its
    bracket depth is back to zero, at a LINE BOUNDARY whatever the depth, or at
    the end of ``text``. Depth counts ``[`` against ``]``, clamped at zero so
    that a parameter value which itself contains an unmatched ``]``
    (``test_x[foo]bar]``) is read as an ordinary character rather than driving
    the count negative and ending the scan early — the failure mode a
    fixed-nesting regex could not avoid, because it treats every bracket as
    structural. A space is only a boundary OUTSIDE brackets: inside them
    (``test_x[foo bar]``) it is part of the opaque parameter, and once depth
    returns to zero pytest's own ``- AssertionError: ...`` tail starts with a
    space, so it is correctly excluded without special-casing it. The suffix's
    contents are never interpreted — only whitespace, line boundaries and
    bracket depth decide where it ends.

    An unmatched ``[`` is reported rather than resolved. Truncating such a
    token at the newline and returning it quietly would swap an unbounded
    over-read for a confidently WRONG id, which probes as ``UNRUNNABLE`` and
    blocks or misattributes the red — the class this scan exists to
    prevent. The caller surfaces it, naming the line.
    """
    depth = 0
    pos = start
    length = len(text)
    while pos < length:
        char = text[pos]
        if char in LINE_BOUNDARY:
            break
        if char == "[":
            depth += 1
        elif char == "]":
            depth = max(depth - 1, 0)
        elif char.isspace() and depth == 0:
            break
        pos += 1
    return text[start:pos], depth > 0


UNBALANCED_BRACKET = (
    "pytest short-summary line has an unbalanced '[' in its node id, so the "
    "scan reached the end of the line with a bracket still open and "
    "cannot tell where the id ends: {token!r} (in line {line!r}). Refusing to "
    "return a truncated id: probing the wrong node reads back as UNRUNNABLE "
    "and blocks or misattributes the red."
)
"""Loud refusal for a node id whose bracket never closes on its own line."""

AMBIGUOUS_PARAM_END = (
    "pytest short-summary line carries a parameterized node id {token!r} and "
    "its remainder {tail!r} contains another '] - ', so the id may end at that "
    "later bracket instead (a parameter id may hold ']' and ' - '): {line!r}. "
    "Refusing to return it: the text alone cannot say which ']' closes the id, "
    "and a shorter id may name a DIFFERENT test, so bisecting on it attributes "
    "the red to the wrong PR."
)

AMBIGUOUS_TAIL = (
    "pytest short-summary line continues after the scanned node id with "
    "{tail!r}, which is not the end of the line, pytest's ' - ' separator or another FAILED "
    "entry, so a parameter id holding '] ' was cut short: {token!r} (in "
    "line {line!r}). Refusing to return it: a shorter id may name a DIFFERENT "
    "test, and bisecting on that one attributes the red to the wrong PR."
)
"""Loud refusal for a node id the line does not delimit unambiguously."""


def _is_the_whole_entry(node_id: str) -> bool:
    """Whether an id that ran to its line's end with a bracket open is the entry itself, with no message behind it.

    An entry is ``FAILED <id>`` or ``FAILED <id> - <message>``, and an id with a parameter ends in ``]``. A text that
    ends in ``]`` and holds neither ``] - `` nor another entry leaves no second reading.
    """
    return node_id.rstrip().endswith("]") and "] - " not in node_id and " FAILED " not in node_id


def _entries(log_text: str) -> Iterator[tuple[str, str, str | None]]:
    """Each entry that names a test: the name, its whole line, and why the name cannot be trusted (else ``None``)."""
    log_text = COLOUR.sub("", log_text)
    for match in FAILED_ANCHOR_RE.finditer(log_text):
        node_id, unterminated = _scan_node_id(log_text, match.end())
        if "::" not in node_id:
            continue
        # The entry's own line: the match may begin with the line break before it.
        start, end = log_text.rfind("\n", 0, match.end()) + 1, log_text.find("\n", match.end())
        line = log_text[start:] if end < 0 else log_text[start:end]
        tail = line[match.end() - start + len(node_id):].rstrip("\r")
        yield node_id.rstrip(), line, _delimiting_refusal(line, tail, node_id, unterminated)


def _delimiting_refusal(
    line: str, tail: str, node_id: str, unterminated: bool,
) -> str | None:
    """Why ``node_id`` cannot be trusted as the WHOLE id on its line, or ``None``."""
    if unterminated:
        if _is_the_whole_entry(node_id):
            return None
        return UNBALANCED_BRACKET.format(token=node_id, line=line)
    if tail.strip() and not tail.startswith((" - ", " FAILED ")):
        return AMBIGUOUS_TAIL.format(tail=tail, token=node_id, line=line)
    # A later "] - " is another place where pytest's own separator could
    # follow the id's closing bracket, so the line has two readings and the
    # text cannot choose. A ']' elsewhere in the message (assert [1] == [2])
    # is not followed by the separator and stays part of the message.
    if node_id.endswith("]") and "] - " in tail:
        return AMBIGUOUS_PARAM_END.format(tail=tail, token=node_id, line=line)
    return None


def failing_node_ids(log_text: str) -> tuple[str, ...]:
    """Every ``FAILED <nodeid>`` in a job log, deduplicated, in log order.

    ``::`` is REQUIRED in the scanned token so that prose containing the word
    FAILED (e.g. "the deploy gate FAILED because ...") cannot contribute a
    phantom node id — a bare word has no ``::`` and is silently skipped. That
    same filter runs BEFORE the unbalanced-bracket refusal below, so ordinary
    prose carrying a stray ``[`` is still prose and not a hard failure; only a
    token that would otherwise be RETURNED as a node id can raise.

    Raises:
        ValueError: a ``::``-bearing token whose ``[`` never closes before the
            end of its line, or one followed by anything but the end of the
            line, pytest's `` - `` separator or the next ``FAILED``. Returning either would
            hand the driver a truncated id, which may be a DIFFERENT test.
    """
    entries = list(_entries(log_text))
    for _node_id, _line, refusal in entries:
        if refusal is not None:
            raise ValueError(refusal)
    return tuple(dict.fromkeys(node_id for node_id, _line, _refusal in entries))


#: The reason of a red whose log names failing tests, none of them readably.
NO_READABLE_NAME = "tests failed, but the log gives no failing test's name that can be read, so nothing is bisected"
#: Lines quoted in a note, which goes into a comment of bounded length; its count covers them all.
MAX_LINES = 3
#: The END of a line is quoted: a job log's own prefix stands at its start.
MAX_LINE_CHARS = 400


@dataclass(frozen=True)
class FailingNames:
    """The names a log gives, and a clause on the lines left out that follows a reason (empty when all were read)."""

    node_ids: tuple[str, ...]
    note: str


def _quoted(line: str) -> str:
    """The end of a log line as inline code, so nothing in it is a mention or a link of the comment it goes into."""
    return "`" + line.strip()[-MAX_LINE_CHARS:].replace("`", "'") + "`"


def read_failing_names(log_text: str) -> FailingNames:
    """:func:`failing_node_ids`, with each unreadable line counted and quoted in the note instead of ending the read. No
    name of such a line is kept: a second entry in it may be a part of the first one's parameter."""
    entries = list(_entries(log_text))
    unread = dict.fromkeys(line for _node_id, line, refusal in entries if refusal is not None)
    readable = tuple(dict.fromkeys(node_id for node_id, line, _refusal in entries if line not in unread))
    if not unread:
        return FailingNames(readable, "")
    shown = "; ".join(_quoted(line) for line in list(unread)[:MAX_LINES])
    return FailingNames(readable, f". Left out, because the end of the test's name cannot be told: {len(unread)} "
                                  f"failure line(s): {shown}")
