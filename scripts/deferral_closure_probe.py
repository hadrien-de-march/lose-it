#!/usr/bin/env python3
"""HOW a deferral tracker was closed, for ``audit_deferral_trackers``.

Split out of ``deferral_tracker_probe`` when that module crossed the 400-line
budget (review of hstack#1576). The seam is the one the audit already works
in two steps: FIND the trackers, then ask of each how it was closed. This is
the second step.

What is left here is the TIMELINE reasoning -- which closure of a tracker's
history speaks for it -- plus the decoding of one event down to its closer
type. Each closer type is then a module of its own, on the seam the closure
categories already draw: ``deferral_commit_closure`` for a Commit closer and
``deferral_pull_request_closure`` for a PullRequest one. Each of those asks a
different question of a different connection, and keeping both here put this
file back over the 400-line budget (round-18 review of hstack#1576).

Everything here imports from ``deferral_tracker_probe``,
``deferral_closure_fetch`` and the two closer modules, and none of them imports
back, so the shared field validators have one definition.
"""

from __future__ import annotations

from functools import partial

from disposition_evidence import DispositionError, merged_disposition

from _deferral_theme_sections import ACTIONS_BOT_LOGINS
from deferral_audit_fields import AuditError, _nullable_field, _unreadable
from deferral_closure_fetch import (
    _closed_at_of,
    _event_id_of,
    _fetch_closed_events,
    _gh,
    _is_closed_event,
    _last_close_event,
    _last_reopen,
    _node_typename,
)
from deferral_commit_closure import _commit_closure
from deferral_marks_closure import every_section_marked_done
from deferral_pull_request_closure import _pull_request_closure
from deferral_tracker_probe import (
    ACCOUNTED_FOR,
    CLOSURE_CATEGORIES,
    Closure,
)

# Re-exported: every test in this suite substitutes ``deferral_tracker_probe
# ._gh``, and both halves of the split must go on reaching the SAME function
# object through it (hstack#1576).
__all__ = [
    "classify_closure",
    "_closed_at_of",
    "_event_id_of",
    "_fetch_closed_events",
    "_gh",
    "_last_close_event",
    "_last_reopen",
    "_node_typename",
]


def classify_closure(repo: str, number: int) -> Closure:
    """How this tracker was closed, as one of ``CLOSURE_CATEGORIES``.

    EVERY ``ClosedEvent`` is examined — not just the first, and not just a tail
    window. An issue closed by hand, reopened, then closed by a merged PR is
    accounted for, and so is one whose merged-PR closure is older than any number
    of later manual closures; the timeline is paged to exhaustion.
    """
    state, nodes, default_branch = _fetch_closed_events(repo, number)
    if state != "CLOSED":
        closed_at, event_id = _last_close_event(repo, number, nodes)
        return Closure("open", "", "", closed_at, event_id)
    closure = _strongest_closer(repo, number, nodes, default_branch)
    if closure.kind in ACCOUNTED_FOR:
        return closure
    try:
        proof = merged_disposition(_gh, repo, number)
    except DispositionError as exc:
        raise AuditError(str(exc)) from exc
    if proof:
        return Closure("disposition", closure.actor, proof, closure.closed_at, closure.event_id)
    # The marks answer for the watchdog's own close only: it names no closer and its actor is the Actions bot. A reopen
    # says that the closure settled nothing, marks included.
    if closure.kind != "manual" or closure.actor not in ACTIONS_BOT_LOGINS or _last_reopen(repo, number, nodes):
        return closure
    marks = every_section_marked_done(_gh, repo, number)
    return Closure("sections-done", closure.actor, marks, closure.closed_at, closure.event_id) if marks else closure


def _no_readable_closure(repo: str, number: int, reopened_at: str) -> AuditError:
    """The refusal for a CLOSED issue whose timeline explains no closure.

    Split out of ``_strongest_closer`` for the 30-line cap (review of
    hstack#1576). Two messages rather than one, because the two states are
    genuinely different evidence: an empty timeline is an unreadable response,
    while a timeline whose every closure predates the last reopen says the
    issue was closed AFTER that reopen by an event this probe never saw.
    """
    if reopened_at:
        return _unreadable(
            repo,
            number,
            f"the issue is CLOSED and was reopened at {reopened_at}, but its "
            "exhaustively-paged timeline holds no ClosedEvent after that reopen. "
            "A closed issue reached its state somehow, so a timeline that cannot "
            "say how is one this probe could not read",
        )
    return _unreadable(
        repo,
        number,
        "the issue is CLOSED but its exhaustively-paged timeline contains no "
        "ClosedEvent. Classifying that as a manual closure invented an actor-less "
        "'manual:::' fingerprint that could then be ACKNOWLEDGED, permanently "
        "silencing a tracker whose closure this probe never actually read",
    )


def _strongest_closer(
    repo: str, number: int, nodes: list[dict[str, object]], default_branch: str
) -> Closure:
    """The strongest evidence across the tracker's whole ``ClosedEvent`` history.

    Only the CURRENT closure episode counts, and within it RANK beats time for
    exactly one category while TIME decides every other.

    The episode is what a REOPEN delimits. A reopen is a human saying in the
    open that the previous closure did not settle the matter, so evidence from
    before it is spent: a tracker closed by a merged fix PR, reopened because
    that fix was incomplete, then closed by hand with nothing landed used to
    report ``pull-request`` and exit clean over a dropped deferral (review of
    hstack#1576, filed across four rounds).

    This does NOT reverse what this PR set out to pin. The promise is that a
    merged fix PR survives any number of later closures, and it still does --
    a bot re-closing an already-fixed tracker as a duplicate is not a reopen,
    so the merged PR stays in the episode and still wins, and the false RED
    that promise exists to prevent is still prevented. What changes is only the
    case where somebody REOPENED the tracker, which is the one case where the
    earlier closure has been explicitly disowned.

    Within the episode, ``pull-request`` -- the only member of ``ACCOUNTED_FOR``
    -- is the one category where rank beats time, for that same false-RED
    reason.

    Every other category is a REPORTED PROBLEM, so there is no evidence to
    preserve and no policy served by preferring an older one. Ranking them
    anyway was a real hole: a tracker closed by a commit and acknowledged, then
    reopened and manually closed, still reported the old ``commit-closer``
    fingerprint, so the acknowledgement granted for it matched and the audit
    exited clean over a closure nobody had looked at (review of hstack#1576).
    The newest problem is the one a reader has to answer for.

    Within a kind the LATEST event wins for the same reason: ``setdefault`` kept
    the earliest, which defeated the very fingerprint this PR adds.
    """
    reopen_key = _last_reopen_key(repo, number, nodes)
    best: dict[str, tuple[tuple[str, int], Closure]] = {}
    for index, node in enumerate(nodes):
        if not _is_closed_event(repo, number, node):
            continue
        # The instant is read and the cutoff applied BEFORE the event is
        # decoded. Decoding first meant an unreadable event the reopen had
        # already disowned raised and killed the whole audit -- the run
        # exiting 2 over evidence it was about to discard, while the current
        # closure sat there readable (round-20 review). Nothing that fails
        # this test is looked at any further.
        key = (_closed_at_of(repo, number, node), index)
        if key <= reopen_key:
            # Superseded by a reopen: disowned evidence, not weak evidence.
            continue
        closure = _closure_of_event(repo, number, node, default_branch)
        previous = best.get(closure.kind)
        if previous is None or key >= previous[0]:
            best[closure.kind] = (key, closure)
    for kind in ACCOUNTED_FOR:
        if kind in best:
            return best[kind][1]
    problems = [best[kind] for kind in CLOSURE_CATEGORIES if kind in best]
    if problems:
        return max(problems, key=lambda entry: entry[0])[1]
    raise _no_readable_closure(repo, number, reopen_key[0])


def _last_reopen_key(
    repo: str, number: int, nodes: list[dict[str, object]]
) -> tuple[str, int]:
    """When the tracker was last REOPENED, as (instant, timeline index).

    The instant alone cannot do this job. GitHub stamps the timeline at SECOND
    resolution, so a close, a reopen and a manual close inside one second all
    carry the same value: every closure then compared ``<=`` the reopen, all of
    them were discarded as superseded, and the audit raised over a tracker
    whose current closure was sitting right there (round-20 review).

    No comparison on that value fixes it -- the value does not distinguish the
    events -- so this adds the one other signal the response carries: GitHub
    returns timeline events in order, so the INDEX separates what the clock
    cannot. The instant stays PRIMARY, which is what the original comment here
    was protecting: "the newest" must not depend on how the response happened
    to be paged, and it still does not, because the index only ever decides
    between events already equal on the instant.

    ``("", -1)`` for a tracker never reopened, which sorts below every real
    event, so nothing is discarded when there is no reopen to disown it.
    """
    key = ("", -1)
    for index, node in enumerate(nodes):
        if _is_closed_event(repo, number, node):
            continue
        candidate = (_closed_at_of(repo, number, node), index)
        if candidate > key:
            key = candidate
    return key

def _closer_actor(repo: str, number: int, actor_node: object) -> str:
    """The login that closed the tracker, or an unreadable-response error.

    ``None`` is legitimate -- GitHub reports a deleted or app actor that way,
    and the audit says "an unknown actor". Anything ELSE is a response this
    probe could not read, and coercing it produced a report naming a
    fabricated actor at exit 1 instead of exit 2 (review of hstack#1576).
    """

    if actor_node is None:
        return ""
    if not isinstance(actor_node, dict):
        raise _unreadable(repo, number, f"a ClosedEvent actor is {actor_node!r}")
    login = _nullable_field(actor_node, "login", partial(_unreadable, repo, number))
    if login is None:
        return ""
    if not isinstance(login, str):
        raise _unreadable(repo, number, f"a ClosedEvent actor login is {login!r}")
    return login


def _closure_of_event(
    repo: str, number: int, node: object, default_branch: str
) -> Closure:
    """One ``ClosedEvent``, validated. A shape this script cannot read is an error.

    An unrecognised closer ``__typename`` — and an UNMERGED pull request — is
    reported as itself rather than folded into "no closing reference", which
    would hide the real mechanism behind a category that means the opposite.

    Every branch carries the event's IDENTITY -- its instant and its node id --
    alongside its classification, because an acknowledgement is granted for one
    close event and the classification alone cannot say which (round-18 review
    of hstack#1576). The id is read once, here, so no classifier below can
    return a closure that names an instant without the event that produced it.
    """
    if not isinstance(node, dict):
        raise _unreadable(repo, number, f"a ClosedEvent node is {node!r}, expected an object")
    # ``actor`` and ``closer`` are null for a deleted actor and a manual close,
    # but an OMITTED one is an unreadable response, not either (hstack#1713).
    refuse = partial(_unreadable, repo, number)
    actor = _closer_actor(repo, number, _nullable_field(node, "actor", refuse))
    closed_at = _closed_at_of(repo, number, node)
    event_id = _event_id_of(repo, number, node)
    closer = _nullable_field(node, "closer", refuse)
    if closer is None:
        return Closure("manual", actor, "", closed_at, event_id)
    if not isinstance(closer, dict):
        raise _unreadable(repo, number, f"a ClosedEvent closer is {closer!r}, expected an object")
    typename = closer.get("__typename")
    if not isinstance(typename, str) or not typename:
        # An absent or non-string __typename is an unreadable RESPONSE, not an
        # unfamiliar closer. Falling through reported it as an other-closer
        # FINDING at exit 1, which says "this tracker was closed oddly" when
        # the truth is that the probe could not read the reply (review of
        # hstack#1576).
        raise _unreadable(repo, number, f"a ClosedEvent closer reports __typename={typename!r}")
    if typename == "Commit":
        return _commit_closure(
            repo, number, closer, actor, default_branch, closed_at, event_id
        )
    if typename != "PullRequest":
        return Closure(
            "other-closer", actor, f"a closer of type {typename!r}", closed_at, event_id
        )
    return _pull_request_closure(
        repo, number, closer, actor, default_branch, closed_at, event_id
    )
