#!/usr/bin/env python3
"""Fetching and decoding a deferral tracker's ``ClosedEvent`` timeline.

Split out of ``deferral_closure_probe`` when that module crossed the 400-line
budget (hstack#1576). The seam is the one the probe already works in
two steps: ASK GitHub what the timeline is, then decide what it means. This is
the first step, and it knows nothing about closure categories -- it validates
the response shape and hands back raw nodes.

It also owns the readers that pull one FIELD off a timeline node -- the event
instant, the event id, the node type, the last reopen -- because those read the
response rather than interpret it. ``deferral_closure_probe`` re-exports them,
and ``_gh``, so a test that substitutes any of them keeps one substitution
surface across the split.
"""

from __future__ import annotations

import json
from datetime import datetime

import deferral_tracker_probe as _probe
from deferral_audit_fields import AuditError, _bool_field, _unreadable
from deferral_tracker_probe import (
    _CLOSER_PAGE_SIZE,
    _MAX_CLOSER_PAGES,
    ASSOCIATED_PR_PAGE_SIZE,
    CLOSER_COMMIT_PAGE_SIZE,
)


def _gh(args: list[str]) -> str:
    """Call the probe's ``gh`` wrapper THROUGH the module, not a bound copy.

    ``from deferral_tracker_probe import _gh`` would capture the function
    object at import time, so a test that replaces ``deferral_tracker_probe
    ._gh`` -- which every test here does -- would leave this module still
    calling the real one. One indirection keeps the source module the single
    substitution surface across the split (hstack#1576).
    """

    return _probe._gh(args)

#: What the audit asks about one tracker. A fragment, so that a question about one tracker and a question about many
#: (``deferral_closure_batch``) cannot ask for different things.
_TRACKER_FRAGMENT = """
fragment Tracker on Issue {
  state
  timelineItems(first: $size, after: $cursor, itemTypes: [CLOSED_EVENT, REOPENED_EVENT]) {
    pageInfo { hasNextPage endCursor }
    nodes {
      __typename
      ... on ReopenedEvent {
        createdAt
      }
      ... on ClosedEvent {
        id
        createdAt
        actor { login }
        closer {
          __typename
          ... on PullRequest {
            number merged
            mergeCommit { oid }
            commits(last: $commits) {
              totalCount
              nodes { commit { oid } }
            }
          }
          ... on Commit {
            oid
            associatedPullRequests(first: $assoc) {
              pageInfo { hasNextPage }
              nodes { number merged baseRefName mergeCommit { oid } }
            }
          }
        }
      }
    }
  }
}
"""

_CLOSER_QUERY = """
query($owner:String!, $name:String!, $number:Int!, $size:Int!, $assoc:Int!,
      $commits:Int!, $cursor:String) {
  repository(owner:$owner, name:$name) {
    defaultBranchRef { name }
    issue(number:$number) { ...Tracker }
  }
}
""" + _TRACKER_FRAGMENT



def _fetch_closed_events(
    repo: str, number: int, first_page: str | None = None
) -> tuple[str, list[dict[str, object]], str]:
    """Issue state plus its COMPLETE ``ClosedEvent`` list, following every cursor.

    ``first_page`` is GitHub's answer for the first page when a batch asked for it already.
    """
    owner, _, name = repo.partition("/")
    base = [
        "api", "graphql", "-f", f"query={_CLOSER_QUERY}", "-F", f"owner={owner}",
        "-F", f"name={name}", "-F", f"number={number}", "-F", f"size={_CLOSER_PAGE_SIZE}",
        "-F", f"assoc={ASSOCIATED_PR_PAGE_SIZE}",
        "-F", f"commits={CLOSER_COMMIT_PAGE_SIZE}",
    ]
    nodes: list[dict[str, object]] = []
    cursor: str | None = None
    for _page in range(_MAX_CLOSER_PAGES):
        args = base if cursor is None else [*base, "-F", f"cursor={cursor}"]
        answer = first_page if cursor is None and first_page is not None else _gh(args)
        state, page_nodes, cursor, default_branch = _decode_closer_probe(repo, number, answer)
        nodes.extend(page_nodes)
        if cursor is None:
            return state, nodes, default_branch
    raise AuditError(
        f"{repo}#{number}: its ClosedEvent timeline still reported more pages after "
        f"{_MAX_CLOSER_PAGES} pages of {_CLOSER_PAGE_SIZE}, so the closure history could not be "
        f"exhausted. Reporting over a truncated history would call an unseen merged fix PR a "
        f"dropped deferral, so the audit refuses."
    )

def _decode_closer_probe(
    repo: str, number: int, raw: str
) -> tuple[str, list[dict[str, object]], str | None, str]:
    """``(state, nodes, next_cursor, default_branch)``; cursor ``None`` on the last page.

    The SUCCESSFUL shape is validated, not coerced: an unexpected ``state`` would
    otherwise be classified as open and could exit 0 for a recent tracker, and a
    ``nodes`` that is not a list would fail somewhere downstream with the exit
    code that means findings rather than the one that means "I could not read".
    """
    try:
        repository = json.loads(raw)["data"]["repository"]
        branch_ref = repository["defaultBranchRef"]
        issue = repository["issue"]
        page_info = issue["timelineItems"]["pageInfo"]
        end_cursor = page_info["endCursor"]
        cursor: str | None = None
        if _bool_field(repo, number, page_info, "hasNextPage"):
            if not isinstance(end_cursor, str):
                raise TypeError(f"hasNextPage is true but endCursor is {end_cursor!r}")
            cursor = end_cursor
        state = issue["state"]
        nodes = issue["timelineItems"]["nodes"]
    except (ValueError, KeyError, TypeError) as exc:
        raise _unreadable(repo, number, str(exc)) from exc
    if state not in ("OPEN", "CLOSED"):
        raise _unreadable(repo, number, f"issue state is {state!r}, expected 'OPEN' or 'CLOSED'")
    if not isinstance(nodes, list):
        raise _unreadable(repo, number, f"timelineItems.nodes is {type(nodes).__name__}, not a list")
    default_branch = branch_ref.get("name") if isinstance(branch_ref, dict) else None
    if not isinstance(default_branch, str) or not default_branch:
        # Without it, "did this merge reach the branch the commit had to reach"
        # has no answer, and guessing "main" would quietly mis-clear a commit in
        # any repo that names it otherwise (hstack#1576).
        raise _unreadable(repo, number, f"repository defaultBranchRef is {branch_ref!r}")
    return str(state), nodes, cursor, default_branch


#: The only two timeline kinds this query asks for. Anything else in the
#: response is a kind this probe was not written to interpret.
_CLOSED_EVENT = "ClosedEvent"
_REOPENED_EVENT = "ReopenedEvent"


def _is_closed_event(repo: str, number: int, node: object) -> bool:
    """Whether this node is a ClosedEvent, refusing a kind we do not know.

    The filters used to be NEGATIVE -- "not a ReopenedEvent" -- so every other
    typename fell through and was read as a closure. A timeline kind this probe
    has never seen, arriving with a ``createdAt``, would then be classified as a
    real closure and produce findings or an all-clear instead of the exit 2 that
    means "I could not read this" (hstack#1576).

    I keyed it negatively on purpose when the reopen probe went in, so that
    adding it could not change any answer that did not involve a reopen -- with
    the fixtures of the time not carrying ``__typename`` at all. A later round
    made them carry it, which turned that caution into the hole above.
    """
    typename = _node_typename(repo, number, node)
    if typename == _CLOSED_EVENT:
        return True
    if typename == _REOPENED_EVENT:
        return False
    raise _unreadable(
        repo,
        number,
        f"a timeline node is a {typename!r}, which this probe does not interpret; "
        f"only {_CLOSED_EVENT} and {_REOPENED_EVENT} are requested",
    )


def _node_typename(repo: str, number: int, node: object) -> str:
    """The GraphQL ``__typename`` of a timeline node, validated.

    The timeline carries two node kinds, so the reader must say which one it is
    holding rather than assume -- and must refuse a node that will not say.
    """

    if not isinstance(node, dict):
        raise _unreadable(repo, number, f"a timeline node is {node!r}, expected an object")
    typename = node.get("__typename")
    if not isinstance(typename, str) or not typename:
        # The query ASKS for __typename, so its absence is an unreadable
        # response rather than an unfamiliar node. Coercing it to "" made a
        # malformed ReopenedEvent read as a closure, which does not end the
        # closure episode -- so an older merged-PR closure stayed selected and
        # the audit exited 0 over a tracker whose timeline it could not read
        # (hstack#1576).
        raise _unreadable(repo, number, f"a timeline node __typename is {typename!r}")
    return typename


# GitHub emits every timestamp as a UTC instant, and every caller of
# ``_closed_at_of`` ORDERS the values it returns. Lexicographic order is
# chronological order for exactly this form -- fixed-width fields, no offset --
# so the form is REQUIRED rather than normalised: normalising would rewrite the
# instants that already appear in stored acknowledgement fingerprints, and a
# fingerprint that changes shape silently un-acknowledges every prior state.
_INSTANT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _last_reopen(repo: str, number: int, nodes: list[dict[str, object]]) -> str:
    """When the tracker was most recently REOPENED; ``""`` if it never was.

    A reopen is the boundary of the current closure episode: it is a human
    stating that the closure before it did not settle the matter, so every
    closure older than it has been disowned and must not be selected as
    evidence (hstack#1576).
    """

    stamps = [
        _closed_at_of(repo, number, node)
        for node in nodes
        if not _is_closed_event(repo, number, node)
    ]
    return max(stamps, default="")


def _closed_at_of(repo: str, number: int, node: object) -> str:
    """One ``ClosedEvent``'s instant, validated.

    The instant identifies the EVENT, where kind/actor/reference only describe
    how it happened. An absent or non-string value is an unreadable RESPONSE,
    not an unfamiliar closure: accepting it would put two distinct closures back
    under one fingerprint, which is the defect this field exists to close
    (hstack#1576).

    Shared with the OPEN path, which needs the instant and nothing else, so a
    timeline this probe cannot read is refused identically whether the tracker
    is open or closed.
    """

    if not isinstance(node, dict):
        raise _unreadable(repo, number, f"a ClosedEvent node is {node!r}, expected an object")
    closed_at = node.get("createdAt")
    if not isinstance(closed_at, str) or not closed_at:
        raise _unreadable(repo, number, f"a ClosedEvent createdAt is {closed_at!r}")
    try:
        # Presence was the only test, and every caller ORDERS these values --
        # ``max`` here, ``>=`` and ``<=`` in _strongest_closer. String order is
        # chronological order only for the canonical form, so a value like
        # "zzz" sorted as the NEWEST closure and was selected as the evidence:
        # a pre-reopen merged-PR closure then beat both the reopen that
        # disowned it and the later manual close, and the audit exited 0 over a
        # tracker whose timeline it had misread.
        parsed = datetime.strptime(closed_at, _INSTANT_FORMAT)
    except ValueError as exc:
        raise _unreadable(
            repo,
            number,
            f"a ClosedEvent createdAt is {closed_at!r}, which is not the UTC "
            f"instant GitHub emits ({_INSTANT_FORMAT}): {exc}. These values are "
            f"COMPARED, and only that form compares chronologically",
        ) from exc
    # Parsing is NOT the whole check: strptime does
    # not require fixed-width fields, so "2026-1-20T00:00:00Z" parses happily
    # -- and compares as GREATER than "2026-02-02T00:00:00Z", because "1"
    # sorts after "0". A January closure therefore landed after a February
    # reopen and returned an all-clear.
    #
    # The round trip is what settles it, and it settles both questions at
    # once: strftime emits the canonical padded spelling, so any value that
    # does not reproduce itself is by construction not one GitHub sent. Same
    # shape as the ``str(int(field))`` test in the stamp-name grammar -- the
    # writer IS the specification, rather than a pattern maintained alongside
    # it, which would drift from it.
    if parsed.strftime(_INSTANT_FORMAT) != closed_at:
        raise _unreadable(
            repo,
            number,
            f"a ClosedEvent createdAt is {closed_at!r}, which parses but is not "
            f"the canonical spelling {parsed.strftime(_INSTANT_FORMAT)!r} that "
            f"GitHub emits. These values are COMPARED as text, and an unpadded "
            f"field sorts wrongly against a padded one",
        )
    return closed_at


def _event_id_of(repo: str, number: int, node: object) -> str:
    """One ``ClosedEvent``'s own node id, validated.

    The INSTANT was supposed to make an event identifiable, and it cannot:
    GitHub stamps the timeline at second resolution, and this probe's own
    timeline logic is built around close/reopen/re-close inside one second
    (``_last_reopen_key``, and the tie-break by timeline index). A
    same-actor same-second re-close therefore produced a fingerprint identical
    to the closure before it, so an acknowledgement granted for the first
    silently suppressed the second -- the stale-acknowledgement hole the
    fingerprint exists to close, one second wide (hstack#1576).

    ``id`` is the forge's own globally unique name for the event, which is what
    "this event, not another one that looks like it" requires. An absent or
    non-string value is an unreadable RESPONSE: the query ASKS for it, so a
    reply without one is not an event that has no id. Falling back to the
    instant would restore the same one-second collision, silently, for exactly
    the responses this probe could not read.

    The timeline INDEX is not a substitute either -- it orders events within one
    response and says nothing across two runs, so it cannot name an event a
    stored acknowledgement was granted for.
    """

    if not isinstance(node, dict):
        raise _unreadable(repo, number, f"a ClosedEvent node is {node!r}, expected an object")
    event_id = node.get("id")
    if not isinstance(event_id, str) or not event_id:
        raise _unreadable(repo, number, f"a ClosedEvent id is {event_id!r}")
    return event_id


def _last_close_event(
    repo: str, number: int, nodes: list[dict[str, object]]
) -> tuple[str, str]:
    """How an OPEN tracker was most recently closed: ``(instant, event id)``.

    An open tracker has no closure, so every stale-open state used to fingerprint
    as ``open:::`` -- indistinguishable from every other. Acknowledge one, and a
    tracker later closed against an INCOMPLETE fix and reopened produced the
    identical evidence, so the old acknowledgement suppressed a state nobody had
    looked at (hstack#1576). Reopening is the whole mechanism by which
    a stale-open tracker becomes a NEW stale-open tracker, so the closure it was
    last given is exactly what separates the two.

    Read only for its identity: the closer is irrelevant here, because the
    tracker is open regardless of how it was once closed.

    ``("", "")`` for a tracker that has never been closed -- there is no event
    to name, and inventing one would make the fingerprint claim an event that
    never happened.

    The selection is ordered by ``(instant, timeline index)``, the same key
    ``_last_reopen_key`` uses, because GitHub stamps the timeline at SECOND
    resolution: ``max`` over instants alone returns the FIRST of several
    same-second closures, so a stale-open tracker closed and reopened twice
    inside one second would be identified by the closure that came first. The
    event id is read for the SELECTED event only, so a superseded event this
    probe cannot read does not fail a scan that was about to discard it.
    """

    # Keyed on the POSITIVE signal -- exclude what is explicitly a reopen --
    # rather than on requiring ``__typename`` to be present. A node the forge
    # types is filtered exactly; one it does not is treated as the closure it
    # always was, so adding the reopen probe cannot change any answer that did
    # not involve a reopen.
    best = ("", -1)
    selected: object = None
    for index, node in enumerate(nodes):
        if not _is_closed_event(repo, number, node):
            continue
        candidate = (_closed_at_of(repo, number, node), index)
        if candidate > best:
            best, selected = candidate, node
    if selected is None:
        return "", ""
    return best[0], _event_id_of(repo, number, selected)
