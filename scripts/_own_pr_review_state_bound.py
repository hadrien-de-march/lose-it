"""From its third review round, a follow-up of an unmanifested tracker may defer (hstack#4891).

DECIDED (operator, 2026-11-25, option B on hstack#4891). Safeguard 1 of hstack#4702
refuses a deferral to a follow-up whose tracker carries no originals manifest
(``tracker_unmanifested``), because nothing can grade that tracker's originals.
With no bound, such a follow-up fixed every MEDIUM in place at every round:
#4887 went 12 MEDIUM-only rounds, each one finding a new edge case. hstack sets
``review.grades_originals: false``, so every hstack follow-up takes this path.

From review round :data:`UNMANIFESTED_DEFER_ROUND` on, the unmanifested trackers
are set aside. Whatever else refuses still refuses:

* an UNRESOLVED original (``deferral_block`` checks it first);
* a manifest tracker beside them whose originals the verdict did not grade
  completely, or graded in another inventory;
* an unknown chain depth (safeguard 2 fails closed at every round).

The tracker this deferral files follows ``review.grades_originals`` as usual.
Forcing a manifest was rejected: hstack's own reviewer never grades originals, so
the stale-inventory rule would refuse every verdict of the next follow-up.

DECIDED (operator, 2026-11-26, hstack#4959
comment 7185702906). Safeguard 2 stopped the chain at depth 2: a follow-up of a
follow-up fixed its MEDIUMs in place with no round bound, and #4959 went nine
review rounds that way. From review round :data:`DEPTH_DEFER_ROUND`, the same
round as the bound above and counted the same way, ``depth_limit`` no longer
refuses either, so a MEDIUM-only verdict at depth >= 2 routes to
``medium_only_defer`` (a tracker plus the cross-link). Every other safeguard
still refuses, an unknown depth included.

Rounds 1-2 keep the in-place fix, and a HIGH or a DESIGN_CONFLICT is routed
before this module is read: always fixed, never deferred.

The review round is counted the way ``agent-review.sh`` (``read_history``) counts
it: 1 plus the number of DISTINCT earlier heads that carry a trusted verdict. A
rerun on one head is one round. Only the publications the runner reads count: a
trusted body that opens with ``## Agent Review``, comment or submitted review.
An ``Automated … review`` never counts a head (hstack#5256). A canonical
verdict's head is read with the runner's own rule (:func:`_runner_head`),
whatever its verdict word, so an INFRASTRUCTURE verdict counts its head too
(hstack#4915). Counting a head never
makes a verdict stand for the review of the current head: that selection is
``_review_publication_sha``'s, which still drops INFRASTRUCTURE. When a trusted
canonical verdict does not read, the runner reports the round ``unknown``; so
does the classifier (``review_round: null``, with ``review_round_unprovable``
naming the comment), and a follow-up whose route that round decides refuses
the deferral as ``round_unknown`` (fails closed).
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from typing import NamedTuple

from _deferral_theme_sections import ThemeSectionError
from _own_pr_review_state_followup import (
    DEPTH_DEFER_ROUND,
    DEPTH_LIMIT,
    DEPTH_UNKNOWN,
    EMPTY_INVENTORY,
    ROUND_UNKNOWN,
    TRACKER_UNMANIFESTED,
    FollowupContext,
    OriginalGrades,
    deferral_block,
)
from _own_pr_review_state_locate import _bounded_sha_matches
from _own_pr_review_state_parse import JsonObject
from _theme_inventory_scope import pr_body_sections

#: The review round from which a ``tracker_unmanifested`` follow-up may defer
#: (hstack#4891). The operator's 2026-11-26 ruling lifted ``depth_limit`` from
#: the same round, so both bounds read one value.
UNMANIFESTED_DEFER_ROUND = DEPTH_DEFER_ROUND

#: The runner's round count lives in an embedded Python block of
#: ``templates/scripts/agent-review.sh`` (the effort ladder), which cannot be
#: imported, so its rule is mirrored here. Keep these in step with it:
#: ``HEADING`` (line 7730), ``FIELD_PATTERNS`` (lines 7778-7786),
#: ``LABEL_LINE_RE`` (line 7819), ``uncode`` (line 7854), ``delimit`` (line 7878),
#: ``metadata_token`` (line 7894), ``DECLARATION_RE`` and ``COUNT_TOKEN_RE``
#: (lines 7940 and 7950), ``declared_finding_counts`` (line 7953),
#: ``trusted_verdict_body`` (line 8050), ``verdict_head`` (line 8066), ``prior_reviewed_heads`` (line 8082) and
#: ``same_sha`` (line 7738), as ``read_history`` (line 8102) calls them.
_RUNNER_HEADING = "## Agent Review"
_RUNNER_LABEL_LINE_RE = re.compile(r"^\*\*([A-Za-z][A-Za-z ]*):\*\*[ \t]*(.*?)[ \t]*$", re.M)
_RUNNER_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")
_RUNNER_VERDICT_RE = re.compile(r"[A-Za-z_]+")
_RUNNER_DECLARATION_RE = re.compile(r"^###[ \t]+(DESIGN_CONFLICT|HIGH|MEDIUM|LOW)(?![A-Za-z0-9_])(.*)$", re.M)
_RUNNER_COUNT_TOKEN_RE = re.compile(r"\A\((.*?)\)(?=\s|\Z)")
_RUNNER_FINDING_COUNT_RE = re.compile(r"\d+")


class UnprovableRound(ValueError):
    """A trusted canonical verdict does not read, so the round cannot be proven (the runner's ``Unprovable``)."""


class RoundReading(NamedTuple):
    """:func:`review_round`, or ``None`` with what stopped it when the history is unprovable."""

    number: int | None
    unprovable: str = ""


def read_review_round(publications: list[JsonObject], head_sha: str) -> RoundReading:
    """:func:`review_round` as a value: an unprovable history is ``number=None``, never a guessed round."""
    try:
        return RoundReading(review_round(publications, head_sha))
    except UnprovableRound as exc:
        return RoundReading(None, str(exc))


def review_round(publications: list[JsonObject], head_sha: str) -> int:
    """1 + the distinct earlier heads that carry a trusted canonical verdict in *publications*.

    Raises :class:`UnprovableRound` when any trusted canonical verdict, on any
    head, does not read: the runner's ``read_history`` then reports the round
    ``unknown``. A head is the current one when the two SHAs agree on a common
    prefix of at least 7 digits (``same_sha``). Earlier heads are told apart
    exactly, lower-cased (``prior_reviewed_heads``), so an abbreviation and the
    full SHA of one earlier head are two rounds, as the runner counts them.
    """
    earlier: set[str] = set()
    for index, publication in enumerate(publications):
        sha = _round_head(publication, _where(index, publication))
        if sha is not None and not _bounded_sha_matches(sha, head_sha):
            earlier.add(sha)
    return 1 + len(earlier)


def _where(index: int, publication: JsonObject) -> str:
    """The trusted publication an unprovable round names: its URL, else its position and timestamp."""
    url = publication.get("url")
    if isinstance(url, str) and url:
        return f"trusted Agent Review publication {url}"
    stamp = publication.get("createdAt") or publication.get("submittedAt") or "no timestamp"
    return f"trusted Agent Review publication #{index} ({stamp})"


def _round_head(publication: JsonObject, where: str) -> str | None:
    """The lower-cased head of a canonical verdict, else ``None`` (``trusted_verdict_body``).

    Only a body that opens with ``## Agent Review`` is a verdict the runner
    reads, as an issue comment or a submitted review alike, and it is read by
    the runner's rule whatever its verdict word. An ``Automated … review`` body
    (the shape QTP submits) is skipped by the runner, so it never counts a head
    here either (hstack#5256); it may still be the current-head verdict, which
    ``_review_publication_sha`` selects.
    """
    body = publication.get("body")
    if isinstance(body, str) and body.lstrip().startswith(_RUNNER_HEADING):
        return _runner_head(body, where)
    return None


def _runner_head(body: str, where: str) -> str:
    """The lower-cased head a canonical verdict names, read as ``verdict_head`` reads it.

    The ``**SHA:**`` and ``**Verdict:**`` tokens must read, and so must every
    declared severity count; otherwise :class:`UnprovableRound` names *where*.
    """
    sha = _runner_token(body, "SHA", _RUNNER_SHA_RE, first_word=False, where=where)
    _runner_token(body, "Verdict", _RUNNER_VERDICT_RE, first_word=True, where=where)
    _check_declared_counts(body, where)
    return sha.lower()


def _runner_token(body: str, label: str, pattern: re.Pattern[str], *, first_word: bool, where: str) -> str:
    """``metadata_token``: the one token every ``**<label>:**`` line carries.

    The token is the whole line (or its first word), stripped of ONE balanced
    pair of backticks, and must match *pattern* end to end. A missing line, a
    malformed token, or two lines with different tokens raise.
    """
    seen: str | None = None
    for line_label, remainder in _RUNNER_LABEL_LINE_RE.findall(body):
        if line_label != label:
            continue
        words = remainder.strip().split() if first_word else [remainder.strip()]
        token = _uncode(words[0]) if words else ""
        if pattern.fullmatch(token) is None:
            raise UnprovableRound(
                f"{where}: the **{label}:** token {token!r} is not a complete well-formed value "
                f"(it must match /{pattern.pattern}/ end to end), so the review round cannot be proven"
            )
        if seen is not None and seen != token:
            raise UnprovableRound(f"{where} carries two different **{label}:** lines ({seen!r} and {token!r})")
        seen = token
    if seen is None:
        raise UnprovableRound(f"{where} announces an Agent Review verdict but carries no readable **{label}:** line")
    return seen


def _check_declared_counts(body: str, where: str) -> None:
    """``declared_finding_counts``: every declared severity section once, with a readable ``(<count>)``."""
    declared: set[str] = set()
    for match in _RUNNER_DECLARATION_RE.finditer(body):
        section, rest = match.group(1), match.group(2)
        if section in declared:
            raise UnprovableRound(f"{where}: section '### {section}' is declared more than once")
        declared.add(section)
        located = _RUNNER_COUNT_TOKEN_RE.match(rest.lstrip())
        if located is None or _RUNNER_FINDING_COUNT_RE.fullmatch(located.group(1)) is None:
            raise UnprovableRound(
                f"{where}: section '### {section}' carries no readable (<count>) token ({rest.strip()!r}), "
                "so the review round cannot be proven"
            )


def _uncode(token: str) -> str:
    """*token* without ONE balanced pair of surrounding backticks, like the runner's ``uncode``."""
    if len(token) >= 2 and token.startswith("`") and token.endswith("`"):
        return token[1:-1].strip()
    return token


def _unmanifested_set_aside(grades: OriginalGrades, context: FollowupContext) -> str | None:
    """:func:`deferral_block` with the unmanifested trackers left out.

    With no manifest tracker at all (the empty inventory), there is nothing to
    grade, so only the depth can still refuse. When manifest trackers sit beside
    the unmanifested ones, their originals must still be completely graded in
    the current inventory.
    """
    if context.inventory == EMPTY_INVENTORY and grades.inventory is None:
        return DEPTH_UNKNOWN if context.depth is None else None
    return deferral_block(grades, context.depth, context.inventory)


def bounded_block(grades: OriginalGrades, context: FollowupContext, round_no: int | None) -> str | None:
    """``FollowupContext.block``, with both round bounds applied from round 3 on.

    From :data:`UNMANIFESTED_DEFER_ROUND` the unmanifested trackers are set
    aside (hstack#4891) and ``depth_limit`` no longer refuses (operator
    2026-11-26). :func:`deferral_block` returns ``depth_limit`` only once every
    other safeguard has passed, so dropping it leaves them all in force.
    *round_no* ``None`` is an unprovable round (:func:`read_review_round`).
    """
    if round_no is None:
        return _unknown_round_block(grades, context)
    block = context.block(grades)
    if round_no < UNMANIFESTED_DEFER_ROUND:
        return block
    if block == TRACKER_UNMANIFESTED:
        block = _unmanifested_set_aside(grades, context)
    return None if block == DEPTH_LIMIT else block


def _unknown_round_block(grades: OriginalGrades, context: FollowupContext) -> str | None:
    """An unprovable round refuses as ``round_unknown`` only where the round decides the route.

    That is where rounds 1-2 refuse and round 3 would allow. Where both allow,
    or both refuse, the round changes nothing and the usual answer stands.
    """
    early = bounded_block(grades, context, 1)
    if early is None or bounded_block(grades, context, UNMANIFESTED_DEFER_ROUND) is not None:
        return early
    return ROUND_UNKNOWN


def depth_needed(
    grades: OriginalGrades, counts: Mapping[str, int], context: FollowupContext, round_no: int | None
) -> bool:
    """Whether the chain depth can change this verdict's route (a ``gh`` lookup per parent).

    MEDIUM-only, and :func:`bounded_block` would allow at depth 1. *context*
    carries the CURRENT inventory and unmanifested trackers, already read. From
    round 3 a known depth of 2 allows too, but an unknown one still refuses, so
    the depth is still read. An unprovable round (``None``) reads the depth as
    round 3 would, so the refusal names the round rather than the depth.
    """
    if counts.get("high", 0) or counts.get("design_conflict", 0) or not counts.get("medium", 0):
        return False
    as_round = UNMANIFESTED_DEFER_ROUND if round_no is None else round_no
    return bounded_block(grades, context._replace(depth=1), as_round) is None


def named_sections(pr_data: JsonObject) -> frozenset[int] | None:
    """The parents on the PR body's ``Sections:`` line, whose sections alone the chain depth is read from.

    ``None`` reads every counted section of the list: the body has no such line, or one that does not parse,
    which is said on stderr.
    """
    try:
        return pr_body_sections(pr_data.get("body"))
    except ThemeSectionError as exc:
        print(f"own_pr_review_state: PR {pr_data.get('url') or '(no url)'}: its chain depth counts every section of "
              f"its theme tracker, because its `Sections:` declaration does not parse: {exc}", file=sys.stderr)
        return None
