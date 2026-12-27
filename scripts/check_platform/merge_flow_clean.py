"""Row ``merge_flow_clean_reviews_open``: each open pull request whose current head has a PASS review, and its wait.

``merge_flow_green_to_merge_latency`` grades the pull requests that merged; one that never merges is in no figure. Here
each is named with the time since its verdict, and what holds it: ``do-not-merge``, a draft, a conflict, a live writer
lease, a merge hold of the repository. One that nothing known here holds is WARN past the same bound,
``merge_flow.green_to_merge_minutes``. A review with findings is not clean: its pull request waits for its author.

Reads: the listing of ``review_delivery`` and the page of ``merge_hold``, both from the board's cache in a full run, and
this host's writer leases. A lease on another host is not seen here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final

from check_platform import merge_hold_row, review_delivery
from check_platform.context import Context, parse_instant
from check_platform.review_refusals import listed
from check_platform.reviews_listing import fail, objects
from check_platform.rows import VALUE_CHARS, Row, Status

ROW: Final = "merge_flow_clean_reviews_open"
SECTION: Final = "merge_flow"
HOLD_LABEL: Final = "do-not-merge"
NO_LEASES: Final = "writer leases not measured: this checkout ships no lease reader"
ACTION: Final = ("run `bash scripts/pr-merge-preflight.sh <pr>` for each pull request named as not held: it says what "
                 "stops the merge; when nothing does, read the merge janitor's last tick (section `daemons`)")
UNMEASURED_ACTION: Final = "read what each line names as not measured on the pull request itself, or rerun the board"
Lease = Callable[[int], str | None]


@dataclass(frozen=True)
class Kind:
    """What one row names: its id, what its pull requests are, its target and what to do about one not held."""

    row: str
    noun: str
    target: Callable[[int], str]
    action: str


@dataclass(frozen=True)
class Waiting:
    number: int
    minutes: float
    held: tuple[str, ...]
    #: What could not be read about it: it is then neither held nor forgotten.
    unread: tuple[str, ...]

    def line(self) -> str:
        wait = f"{self.minutes:.0f} min" if self.minutes < 120 else f"{self.minutes / 60:.1f} h"
        why = [*self.held, *(f"not measured: {cause}" for cause in self.unread)]
        return f"#{self.number} {wait}" + (f" ({'; '.join(why)})" if why else "")


def target(bound: int) -> str:
    return (f"no pull request with a clean review stays open over {bound} min with nothing holding it "
            "(merge_flow.green_to_merge_minutes)")


CLEAN: Final = Kind(ROW, "open with a clean review", target, ACTION)


def writer_leases(ctx: Context) -> Lease | None:
    """The live writer lease on a number, from this host's store; None where the checkout ships no lease module."""
    try:
        import codex_own_pr.pr_writer_lease  # noqa: F401, PLC0415 - scripts/, what the reader below imports late
        from followup_drain.owners import lease_reader  # noqa: PLC0415 - scripts/
    except ModuleNotFoundError:
        return None
    return lease_reader(ctx.repo_root)


def _lease(number: int, lease: Lease | None) -> tuple[list[str], list[str]]:
    if lease is None:
        return [], []
    try:
        found = lease(number)
    except Exception as exc:  # noqa: BLE001 - named on the pull request as not measured, never read as "no lease"
        return [], [f"its writer lease ({type(exc).__name__}: {exc})"]
    return ([f"writer lease {found}"] if found else []), []


def _marks(pr: Mapping[str, object], number: int) -> list[str]:
    """What the pull request itself says: a draft, or the hold label."""
    if not isinstance(pr.get("draft"), bool):
        raise fail(f"PR #{number} carries no boolean isDraft")
    labels = {str(label.get("name")) for label in objects(pr.get("labels"), f"PR #{number} labels")}
    return [*(["draft"] if pr["draft"] else []), *([HOLD_LABEL] if HOLD_LABEL in labels else [])]


def _conflict(mergeable: object) -> tuple[list[str], list[str]]:
    if mergeable == "MERGEABLE":
        return [], []
    return (["conflict"], []) if mergeable == "CONFLICTING" else ([], ["its conflicts (GitHub had not computed them)"])


def measured(ctx: Context, pr: Mapping[str, object], since: datetime, lease: Lease | None) -> Waiting:
    """One open pull request, its wait since *since* and what holds it."""
    number = int(str(pr.get("pr")))
    (dirty, unsettled), (leased, unread) = _conflict(pr.get("mergeable")), _lease(number, lease)
    minutes = max(0.0, (ctx.now - since).total_seconds() / 60)  # a verdict may come while the board runs
    return Waiting(number, minutes, (*_marks(pr, number), *dirty, *leased), (*unsettled, *unread))


def under_hold(ctx: Context, found: Sequence[Waiting]) -> list[Waiting]:
    """*found*, each one held by the repository's merge hold while there is one."""
    if found and merge_hold_row.build(ctx):
        return [replace(one, held=(*one.held, "merge hold, row merge_hold")) for one in found]
    return list(found)


def waiting(ctx: Context, prs: Sequence[Mapping[str, object]], lease: Lease | None) -> list[Waiting]:
    """The open pull requests whose current head's newest review is a PASS, longest wait first."""
    found: list[Waiting] = []
    for pr in prs:
        current = review_delivery.on_head(pr)
        if not current or current[-1]["label"] != "PASS":
            continue
        found.append(measured(ctx, pr, parse_instant(str(current[-1]["at"])), lease))
    return sorted(found, key=lambda one: -one.minutes)


def grade(found: Sequence[Waiting], unseen: Sequence[str], bound: int, note: str = "", kind: Kind = CLEAN) -> Row:
    late = [one for one in found if not one.held and not one.unread and one.minutes > bound]
    groups = (("not held", late), ("held", [one for one in found if one.held]),
              ("not measured", [one for one in found if one.unread and not one.held]),
              (f"under {bound} min", [one for one in found if not one.held and not one.unread and one not in late]))
    lines = [f"{name}: {one.line()}" for name, ones in groups for one in ones]
    lines += [f"no review in its newest comments, older ones not read: {pr}" for pr in unseen]
    counts = ", ".join(f"{len(ones)} {name}" for name, ones in groups if ones)
    value = f"{len(found)} {kind.noun}" + (f": {counts}" if counts else "") + (f"; {note}" if note else "")
    value += f"; {len(unseen)} whose review may be in older comments not measured" if unseen else ""
    if found:
        value += f"; {listed([one.line() for _, ones in groups for one in ones], VALUE_CHARS - len(value) - 2)}"
    if unseen or any(one.unread and not one.held and one.minutes > bound for one in found):
        return Row(kind.row, SECTION, Status.UNMEASURED, value, kind.target(bound), tuple(lines), UNMEASURED_ACTION)
    if late:
        return Row(kind.row, SECTION, Status.WARN, value, kind.target(bound), tuple(lines), kind.action)
    return Row(kind.row, SECTION, Status.PASS if found else Status.NA, value, kind.target(bound), tuple(lines))


def unseen_reviews(prs: Sequence[Mapping[str, object]]) -> list[str]:
    """The pull requests whose review may stand in the older comments, which the listing did not take."""
    return [f"#{pr.get('pr')}" for pr in prs if pr.get("cut") and not review_delivery.on_head(pr)]


def build(ctx: Context, bound: int) -> Row:
    prs = review_delivery.open_prs(ctx)
    lease = writer_leases(ctx)
    found = under_hold(ctx, waiting(ctx, prs, lease))
    return grade(found, unseen_reviews(prs), bound, "" if lease or not found else NO_LEASES)
