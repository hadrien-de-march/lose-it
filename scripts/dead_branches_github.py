"""What ``dead_branches.py`` asks GitHub, its one write, and the count of what a decision covered, kept there too."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final

from check_platform import github_growth_reads as reads
from check_platform.context import Context
from check_platform.rows import MeasureError
from dead_branches_decision import Decision
from dead_branches_record import NO_REF, Branch

HEADS: Final = "refs/heads/"
#: The tag that marks a decision some run has begun under, and the name of the one that carries its count.
BEGAN: Final = "began"
COUNT: Final = re.compile(r"[1-9][0-9]*")


def repository(ctx: Context, fields: str) -> Mapping[str, object]:
    """``fields`` of this repository, asked now: no answer is taken from a cache."""
    owner, name = ctx.repo.split("/", 1)
    answer = ctx.gh.graphql_uncached(
        f"query{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{id {fields}}}}}", {})
    data = answer.get("data") if isinstance(answer, dict) else None
    found = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(found, dict):
        raise MeasureError("gh api graphql", f"no repository in the answer: {str(answer)[:200]}")
    return found


def part(answer: object, key: str, about: str) -> object:
    """``answer[key]``; an answer without it is an error that names what was asked about, never a guess."""
    if not isinstance(answer, dict) or key not in answer:
        raise MeasureError("gh api graphql", f"the answer about {about} carries no `{key}`: {str(answer)[:120]}")
    return answer[key]


def question(index: int, branch: Branch) -> str:
    """The fields that say whether ``branch`` may go; one in the default branch is compared with that branch's tip."""
    ref, name = json.dumps(HEADS + branch.branch), json.dumps(branch.branch)
    pulls = " ".join(f"p{index}_{n}:pullRequest(number:{n}){{state headRefOid}}" for n in branch.pulls)
    return (f"r{index}:ref(qualifiedName:{ref}){{target{{oid}} branchProtectionRule{{id}}}} "
            f"h{index}:pullRequests(states:OPEN,headRefName:{name}){{totalCount}} "
            f"b{index}:pullRequests(states:OPEN,baseRefName:{name}){{totalCount}} "
            + (pulls or f"m{index}:defaultBranchRef{{compare(headRef:{ref}){{aheadBy}}}}"))


def tip_of(answer: Mapping[str, object], index: int, name: str) -> str | None:
    """The branch's tip now, or ``None`` when GitHub has no such branch."""
    ref = part(answer, f"r{index}", name)
    return None if ref is None else str(part(part(ref, "target", name), "oid", name))


def why_it_stays(answer: Mapping[str, object], index: int, branch: Branch) -> str | None:
    """What GitHub says now against deleting ``branch``; ``None`` when nothing does."""
    name = branch.branch
    tip = tip_of(answer, index, name)
    if tip is None:
        return "already gone"
    if tip != branch.tip:
        return "its tip moved since the listing"
    if part(answer[f"r{index}"], "branchProtectionRule", name) is not None:
        return "GitHub protects it"
    for key in (f"h{index}", f"b{index}"):
        if reads.count(answer.get(key), "totalCount", f"gh api graphql ({name})"):
            return "an open pull request uses it now"
    if not branch.pulls:
        compared = part(part(answer, f"m{index}", name), "compare", name)
        return "the default branch lacks commits of it" if part(compared, "aheadBy", name) != 0 else None
    pulls = [part(answer, f"p{index}_{number}", name) for number in branch.pulls]
    if any(part(pull, "state", name) not in ("CLOSED", "MERGED") for pull in pulls):
        return "its pull request is open again"
    if all(part(pull, "headRefOid", name) != branch.tip for pull in pulls):
        return "its tip is no longer its pull request's head"
    return None


def update_refs(ctx: Context, repository_id: str, changes: Sequence[tuple[str, str, str]]) -> None:
    """Move each ``(ref, tip before, tip after)`` in ONE all-or-nothing call, sent once and never retried."""
    updates = ",".join(f"{{name:{json.dumps(name)},beforeOid:{json.dumps(before)},afterOid:{json.dumps(after)}}}"
                       for name, before, after in changes)
    named = f"updateRefs of {len(changes)} refs, {changes[0][0]} to {changes[-1][0]}"
    try:
        answer = ctx.gh.graphql_uncached(
            f"mutation{{updateRefs(input:{{repositoryId:{json.dumps(repository_id)},refUpdates:[{updates}]}})"
            "{clientMutationId}}", {})
    except MeasureError as exc:
        raise MeasureError(named, exc.detail) from exc
    data = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(answer, dict) or not isinstance(data, dict) or answer.get("errors") \
            or data.get("updateRefs") is None:
        raise MeasureError(named, f"GitHub did not confirm it: {str(answer)[:300]}")


@dataclass(frozen=True)
class Ledger:
    """How many branches were deleted under one decision, as GitHub holds it: two tags below ``tags``.

    ``began`` is made once and never moves, so two first runs cannot both start at zero. The other tag's name is the
    count. Both move in the call that deletes: when another run moved the count since it was read, GitHub refuses the
    whole call, deletes included.
    """

    tags: str
    tip: str
    count: int

    def moved(self, deleted: int) -> tuple[list[tuple[str, str, str]], Ledger]:
        """The ref changes that count ``deleted`` more branches, and the ledger once GitHub made them."""
        after = replace(self, count=self.count + deleted)
        taken = (self.tags + str(self.count), self.tip, NO_REF) if self.count else (self.tags + BEGAN, NO_REF, self.tip)
        return [taken, (self.tags + str(after.count), NO_REF, self.tip)], after


def read_ledger(ctx: Context, decision: Decision) -> Ledger:
    """The count under ``decision``, read now. Tags that do not say one number are an error, never a zero."""
    answer = repository(ctx, f"defaultBranchRef{{target{{oid}}}} refs(refPrefix:{json.dumps(decision.tags)},first:10)"
                             "{nodes{name target{oid}}}")
    nodes = part(part(answer, "refs", decision.tags), "nodes", decision.tags)
    if not isinstance(nodes, list):
        raise MeasureError("gh api graphql", f"the tags under {decision.tags} are no list: {str(nodes)[:120]}")
    tips = {str(part(node, "name", decision.tags)): str(part(part(node, "target", decision.tags), "oid", decision.tags))
            for node in nodes}
    if not tips:
        default = part(part(answer, "defaultBranchRef", ctx.repo), "target", ctx.repo)
        return Ledger(decision.tags, str(part(default, "oid", ctx.repo)), 0)
    counts = [name for name in tips if COUNT.fullmatch(name)]
    if len(counts) != 1 or set(tips) != {BEGAN, *counts} or len(set(tips.values())) != 1:
        raise MeasureError(f"read {decision.tags}", f"its tags give no single count: {sorted(tips)}; ask for a new yes")
    return Ledger(decision.tags, tips[BEGAN], int(counts[0]))
