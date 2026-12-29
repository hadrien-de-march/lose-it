"""The delivered reviewer against its launch: what the session's own log says was started, on which model, with which
words.

An edited reviewer's log can say anything of itself. The launch is written by the harness in another log, so each of its
facts that contradicts the evidence counts against the review. A fact that is not there raises doubt at most.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping

from session_review_audit_logs import Launch, ReviewerLog
from session_review_brief import REVIEWER_MODEL

EFFORT, SYNTHETIC_MODEL = "medium", "<synthetic>"
Evidence = Mapping[str, object]
#: A sentence, and whether it is a contradiction (else a doubt).
Remark = tuple[str, bool]


def maps(value: object) -> list[Evidence]:
    """The objects of a list, whatever the evidence put there."""
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def ran_on(evidence: Evidence) -> set[tuple[str, str]]:
    """The models and efforts behind the reviewer's rows; the harness's own rows have none."""
    ran = {(str(row.get("model")), str(row.get("effort"))) for row in maps(evidence.get("messages"))}
    return {one for one in ran if one[0] != SYNTHETIC_MODEL}


def _plain(model: object) -> str:
    """A model's name without the date or the context size that some places add."""
    return re.sub(r"(?:-\d{8})?(?:\[[^\]]*\])?$", "", str(model or "").strip())


def _wrong_model(launch: Launch, evidence: Evidence) -> Iterator[Remark]:
    """The harness notes the model it chose; without that note, the model that was asked for must fit the rows."""
    rows = {_plain(model) for model, _effort in ran_on(evidence)}
    asked, chosen = launch.given.get("model"), _plain(launch.answered.get("resolvedModel"))
    fits = not asked or asked == "inherit" or all(_plain(asked) in model for model in rows)
    if chosen and rows != {chosen}:
        yield "its launch ran on another model than the evidence says", True
    elif not fits:  # a setting of the machine may choose another model than the one asked for
        yield "its launch asked for another model than the evidence says", not chosen
    elif not chosen and not asked:
        yield "its launch does not say on which model it ran", False


def _wrong_call(launch: Launch, log: ReviewerLog, evidence: Evidence) -> Iterator[Remark]:
    kind, effort = launch.given.get("subagent_type"), launch.given.get("effort")
    told = str(launch.given.get("prompt") or "").strip()
    if kind is None:
        yield "its launch names no agent type", False
    elif kind != evidence.get("agent_type"):
        yield "its launch started another type of agent than the evidence says", True
    if told and not f"{log.prompt.strip()}\n".startswith(f"{told}\n"):
        yield "its launch gave it other words than its log says", True
    if effort and {said for _model, said in ran_on(evidence)} != {str(effort)}:
        yield "its launch asked for another effort than the evidence says", True


def remarks(launch: Launch, log: ReviewerLog, evidence: Evidence, accepted: bool) -> list[Remark]:
    """What the launch says against the delivered review. Evidence that the review job refuses for its prompt or its
    model hides nothing, so there a difference is a doubt: the harness may have changed the model on its own."""
    if not launch.started or not launch.reviewer:
        said = "started another agent" if launch.started else "was refused by the harness"
        return [(f"the launch that its log names {said}", True)]
    good = accepted or (bool(evidence.get("prompt")) and ran_on(evidence) == {(REVIEWER_MODEL, EFFORT)})
    found = [(why, wrong and good) for why, wrong in (*_wrong_call(launch, log, evidence),
                                                      *_wrong_model(launch, evidence))]
    agent = launch.answered.get("agentId")
    if agent and f"agent-{agent}" != log.agent:
        found.append(("the launch that its log names started another reviewer", True))
    if not launch.noted:
        found.append(("the session's log does not say that the launch of the reviewer succeeded", False))
    return found
