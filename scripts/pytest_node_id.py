"""Read pytest node ids out of free text, or say the text could not be read.

ONE PRIMITIVE, AND FOUR REVIEW ROUNDS OF THE SAME DEFECT. A pytest node id is
``path/to/test.py::Class::test_name[param]``, and the bracketed parameter is
OPAQUE TEXT: it may contain ``::``, ``=``, spaces, commas and brackets, none of
which are node separators. Every reader that treats a character inside the
suffix as structural produces a DIFFERENT, syntactically valid node id, which is
why the failure is never loud:

* ``scripts/main_red_attribution.py`` (issue #8529) truncated the suffix and
  probed the wrong test, attributing a ``main`` red to the wrong commit.
* ``scripts/ci_janitor_lane_evidence.py`` (#8408 round 5) truncated
  ``t[value=1]`` and ``t[value=2]`` to one signature, MANUFACTURING the
  repetition that marks a head deterministic and refusing its reruns forever.
* This module's first version (#8408 round 6) split on whitespace, so
  ``t[foo] bar]`` and ``t[foo] baz]`` both yielded the balanced prefix
  ``t[foo]`` — the same manufactured repetition, one layer down.

WHY THIS VERSION IS SHAPED DIFFERENTLY, and not simply patched again. Rounds 2,
3, 5 and 6 were all the same class arriving by different routes, because
"did we account for the whole text?" was tracked by CONVENTION — a boolean
beside a set of ids, which every present and future caller has to remember to
consult. Two things are structural here instead:

1. **THE RESULT IS A SUM, NOT A FLAG.** ``parse`` returns ``Resolved`` OR
   ``Unresolved``. There is no third state holding *some* ids and a quietly
   dropped remainder, and ``Unresolved`` has no ``.ids`` attribute at all — a
   caller cannot read a partial set by forgetting a check, because there is no
   partial set to read. A judgement built on an incompletely enumerated failure
   set must be indeterminate, and that is now enforced by the type rather than
   by everyone remembering it.

2. **TOKENISING IS BRACKET-AWARE.** Splitting on whitespace cannot see that a
   parameter was split; a depth scan can. Whitespace separates fields only at
   depth 0, a stray ``]`` (depth < 0) or an unclosed ``[`` (depth > 0 at the
   end) means the text cannot be decomposed, and the whole parse is
   ``Unresolved``. This also RECOVERS the case the previous version had to give
   up on: ``t[foo bar]`` is now read correctly as one id, because the scanner
   knows the space is inside the parameter.

The suffix's CONTENTS are still never inspected — only its delimiters are
counted. Reading the contents is the defect this module exists to abolish.

TWO PARAMETRISED IDS ON ONE LINE are read as two ids: the label script joins ids
with spaces, so that is a normal line. The same string could also be ONE id whose
parameter holds ``] ... [``. The set of FILES is safe either way (the one-id
reading names no file that the several-ids reading leaves out), but a single id
is not: a caller that compares ids between two texts asks ``one_id_reading``
first. The opposite case, a field that the scan keeps whole although it could be
several ids (``t[[] b.py::u[]]``), WOULD leave out a file, so it is refused.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: A field that is a node id: a ``.py`` path, optionally ``::`` then ANYTHING.
#: The tail is deliberately ``.*`` and not ``\S*``. The suffix is opaque, so
#: nothing inside it may terminate the match — INCLUDING whitespace, because the
#: bracket-aware scanner has already decided where this field ends and a
#: parameter legitimately contains spaces (``t[foo bar]``). A ``\S*`` tail
#: rejected exactly those fields and sent them to the unresolved branch, which
#: is a needless loss of a case this design can read.
_CANDIDATE = re.compile(r"^[A-Za-z0-9_./+-]+\.py(?:::.*)?$", re.DOTALL)

#: The same shape, but requiring ``::`` — a bare file path is a FILE, not a node
#: id, and the two are not interchangeable to every caller.
_HAS_TEST_PART = re.compile(r"\.py::")

_OPEN, _CLOSE = "[", "]"

#: A second node id INSIDE one scanned field: ``t[[] b.py::u[]]`` is one field by
#: depth, and also the two ids ``t[[]`` and ``b.py::u[]]``. Both readings are
#: possible only when the last bracket before the inner id closes (the first id
#: can end there) and the next one is the inner id's own opener, so
#: ``t[see b.py::u[1]]`` and ``t[a[b] in c.py]`` stay one id. An id or a bare file
#: without brackets needs no rule: a later id has to close the field, and that
#: one is found.
_INNER_ID = re.compile(r"\][^\[\]]*\s\(?[A-Za-z0-9_./+-]+\.py::[^\s\[\]]*\[")

#: The producer's OWN elisions, which no parser can undo.
#:
#: ``scripts/ci-publish-pytest-failed-labels.sh`` keeps only the first
#: ``CI_FAILED_LABEL_MAX_IDS`` (default 3) node ids and appends ``(+N more)``
#: (lines 53-55); ``scripts/ci-lane-fail-fast.sh`` then caps the whole
#: description at 140 characters with a trailing ``...`` (line 84). Either
#: marker means ids were dropped BEFORE the text was written, so no reading of
#: it can be complete however carefully the remainder parses.
_ELIDED_IDS = re.compile(r"\(\+(\d+) more\)")
_TRUNCATED_TAIL = "..."


@dataclass(frozen=True)
class Resolved:
    """Every field of the text was accounted for; ``ids`` is COMPLETE.

    Where ``one_id_reading(text)`` gives a reason, ``ids`` is the several-ids
    reading of a text that could also be one id. ``files`` misses no file of
    any reading: a text where it would is ``Unresolved``.
    """

    ids: frozenset[str]

    @property
    def files(self) -> frozenset[str]:
        """The ``.py`` file of each id, suffix and test name discarded."""
        return frozenset(node_id_file(node) for node in self.ids)


@dataclass(frozen=True)
class Unresolved:
    """Some field could not be accounted for, so NO id set is offered.

    Deliberately without an ``ids`` attribute. A partial set is exactly what the
    previous designs leaked, and the only reliable way to stop a caller reading
    one is for there to be nothing to read.
    """

    reason: str


ParseResult = Resolved | Unresolved


def node_id_file(node_id: str) -> str:
    """The ``.py`` path of a node id. ``tests/a.py::t[x]`` -> ``tests/a.py``."""
    return node_id.split("::", 1)[0]


def fields(text: str) -> list[str] | None:
    """Whitespace-separated fields, splitting only OUTSIDE a parameter suffix.

    ``None`` means the text cannot be decomposed at all: a ``]`` with nothing
    open (so a suffix boundary is unknowable) or an unclosed ``[`` at the end
    (so a field ran off the text). Both are the shapes a split parameter leaves
    behind, and neither can be repaired — greedy matching swallows the NEXT id,
    lazy matching truncates THIS one.
    """
    out: list[str] = []
    current: list[str] = []
    depth = 0
    for char in text or "":
        if char == _OPEN:
            depth += 1
        elif char == _CLOSE:
            depth -= 1
            if depth < 0:
                return None
        elif char.isspace() and depth == 0:
            if current:
                out.append("".join(current))
                current = []
            continue
        current.append(char)
    if depth != 0:
        return None
    if current:
        out.append("".join(current))
    return out


def elision_reason(text: str) -> str | None:
    """Why this text CANNOT hold a complete id list — or ``None``.

    The invariant #8408 round 7 established is that no input fragment is ever
    silently dropped. That round closed the parser side; this is the PRODUCER
    side of the same defect, and it is the more common one. An elided list is a
    dropped fragment whether the parser did the dropping or the producer did.

    Measured on the merged round-7 code, both of these returned ``Resolved``:

        'FAILED: lane: tests/a.py::t tests/b.py::u tests/c.py::v (+4 more)'
            -> Resolved with 3 ids, silently missing 4
        'FAILED: lane: tests/a.py::t...'
            -> Resolved with the mangled id 'tests/a.py::t...'

    A complete-looking set that is missing input is exactly what lets
    ``ci_janitor_head_ownership.decide`` answer ``untouched`` and prescribe a
    base merge for a regression the head itself introduced — and it happens at
    MORE THAN THREE failing tests, which is the common case for the very shape
    the stale-base escalation targets.

    The reason NAMES which elision was found. A generic "could not parse" would
    leave the operator no better off than the silent drop did: these two have
    different causes, and one of them (the 140-char cap) is a knob.
    """
    match = _ELIDED_IDS.search(text or "")
    if match is not None:
        return (
            f"the producer kept only its first few node ids and appended "
            f"{match.group(0)!r} (scripts/ci-publish-pytest-failed-labels.sh, "
            f"CI_FAILED_LABEL_MAX_IDS): {match.group(1)} id(s) were dropped "
            f"before this text was written"
        )
    if (text or "").rstrip().endswith(_TRUNCATED_TAIL):
        return (
            "the description was capped at 140 characters with a trailing "
            "'...' (scripts/ci-lane-fail-fast.sh): its tail, possibly including "
            "whole node ids, was dropped before this text was written"
        )
    return None


def parse(text: str, *, require_test_part: bool = True) -> ParseResult:
    """Every node id in ``text``, or the reason the text could not be read.

    ``require_test_part`` keeps a bare ``tests/a.py`` out of the result; callers
    that only care about FILES pass False.
    """
    # Checked BEFORE the fields are scanned, and deliberately so: a 140-char
    # cut can land mid-parameter, which would surface as "the brackets do not
    # balance" — true, but it names the symptom instead of the cause, and the
    # cause is the one an operator can act on.
    elided = elision_reason(text)
    if elided is not None:
        return Unresolved(f"{text!r} is an INCOMPLETE list: {elided}")
    scanned = fields(text)
    if scanned is None:
        return Unresolved(
            f"the parameter brackets in {text!r} do not balance, so a node id "
            f"was split by the producer's own formatting and cannot be recovered"
        )
    return _classify_fields(scanned, text, require_test_part=require_test_part)


def _classify_fields(
    scanned: list[str], text: str, *, require_test_part: bool
) -> ParseResult:
    """Classify each scanned field as a node id, ignorable prose, or a refusal.

    Split from ``parse`` for the code-size cap; ``parse`` keeps the whole-text
    refusals (elision, unbalanced brackets) and this decides field by field. ANY
    field that cannot be accounted for makes the WHOLE text ``Unresolved`` — no
    partial id set is ever returned.
    """
    found: set[str] = set()
    for field in scanned:
        candidate = _unwrap(field)
        if _CANDIDATE.match(candidate):
            if require_test_part and not _HAS_TEST_PART.search(candidate):
                continue
            if _INNER_ID.search(candidate):
                return Unresolved(
                    f"the field {field!r} could be one node id or several, because "
                    f"a second one starts inside its brackets, so {text!r} may name "
                    f"a test file that would be left out"
                )
            found.add(candidate)
        elif ".py" in candidate:
            # A field that mentions a test file but is not one. Reported, never
            # repaired: guessing which part is the id is the truncation defect.
            return Unresolved(
                f"the field {field!r} names a .py file but is not a node id, so "
                f"{text!r} could not be fully accounted for"
            )
        elif _OPEN in candidate or _CLOSE in candidate:
            # A BALANCED bracket group that is not part of any node id — the
            # last shape a whitespace-split parameter suffix can leave behind,
            # and the one `fields` cannot see.
            #
            # `fields` splits at depth 0, so it cuts `tests/a.py::t[foo] bar [x]`
            # — one id whose parameter is `foo] bar [x` — into three fields, the
            # first of which is itself a perfectly well-formed node id. Nothing
            # downstream can tell that apart from `tests/a.py::t[foo]` followed
            # by the prose words `bar [x]`, because the two are the SAME STRING.
            # Resolving it truncates the id, and truncation is what manufactures
            # repetition: `...t[foo] bar [x]` and `...t[foo] baz [y]` are
            # different test cases that both collapse to `tests/a.py::t[foo]`,
            # so two attempts failing two DIFFERENT cases read as one case
            # failing twice and the rerun is refused forever.
            #
            # The unbalanced shapes are already refused upstream: `fields`
            # returns None on a stray closer or an unclosed opener. This is the
            # balanced remainder, which reaches here looking like ordinary prose.
            # A plain word cannot produce the same ambiguity — for `bar` to be
            # INSIDE the id the suffix must close after it, which leaves the
            # stray `]` that `fields` already rejects — so only bracket-bearing
            # fields are ambiguous, and only they are refused. A bracket field
            # that IS a node id is read as the next id of the list; what that
            # leaves open is said by `one_id_reading`, not refused here.
            #
            # Refusing costs a rerun suppression at worst (an `[gw3]` xdist
            # marker in the prose makes the text unreadable and the janitor
            # falls open, which is its documented direction). Resolving costs a
            # permanent, silent refusal to rerun a lane. Those are not
            # symmetric, and this is the safe side.
            return Unresolved(
                f"the field {field!r} carries a parameter bracket but is not a "
                f"node id, so a suffix in {text!r} may have been split by the "
                f"producer's own whitespace and cannot be attributed"
            )
    return Resolved(frozenset(found))


def one_id_reading(text: str) -> str | None:
    """Why ``text``, read as several ids, could also be ONE id — or ``None``.

    For a caller that compares single ids between two texts. ``t[foo] u.py::v[x]``
    and ``t[foo] u.py::v[y]`` share the id ``t[foo]`` when each is read as two
    ids, and share nothing when each is one id with a long parameter; counting
    the shared id as a repetition would be a guess. Says nothing about a text
    that ``parse`` refuses: unbalanced brackets, or an id inside a field.
    """
    span = _continuable_suffix(fields(text) or [])
    if span is None:
        return None
    return (
        f"the parameter suffix opened in {span[0]!r} could continue across "
        f"whitespace to the bracket closed in {span[1]!r}, so {text!r} may "
        f"hold one node id or several"
    )


def _continuable_suffix(scanned: list[str]) -> tuple[str, str] | None:
    """The first ``(opener, closer)`` field pair one split suffix could span.

    A suffix is opaque, so ``tests/a.py::t[foo] tests/b.py::u[x]`` is EITHER two
    ids OR the single id whose parameter is ``foo] tests/b.py::u[x`` — the same
    string, and no scan can tell which. Any field holding ``[`` followed by any
    later field holding ``]`` is that shape; a field with no ``[`` cannot open a
    suffix (test names hold no whitespace), so nothing earlier can span it.
    """
    opener: str | None = None
    for field in scanned:
        if opener is not None and _CLOSE in field:
            return opener, field
        if opener is None and _OPEN in field:
            opener = field
    return None


def _unwrap(field: str) -> str:
    """Remove prose parentheses that enclose a field, never the id's own.

    Only UNMATCHED delimiters are stripped: a field cannot close a group it
    never opened, so a leading ``(`` with no ``)`` — or a trailing ``)`` with no
    ``(`` — belongs to the sentence. ``tests/a.py::t[(1,2)]``, which holds both,
    is left exactly as it arrived. This is a rule about delimiters, never about
    the suffix's contents.
    """
    out = field
    if (
        len(out) > 1
        and out.startswith("(")
        and out.endswith(")")
        and out.count("(") == 1
        and out.count(")") == 1
    ):
        return out[1:-1]
    if out.startswith("(") and ")" not in out:
        out = out[1:]
    if out.endswith(")") and "(" not in out:
        out = out[:-1]
    return out
