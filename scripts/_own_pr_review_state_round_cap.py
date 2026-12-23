"""The review round cap: past ``review.round_cap`` rounds a PR escalates instead of looping.

DECIDED (operator, 2026-11-29 ~22:20 Paris, hstack#4783 comment 7262759578),
part (c): "after 5 review rounds, a PR escalates (a USER DECISION REQUIRED with
the cycle table) instead of looping". Part (a), the fix-added cap on the
reviewer side, is #5451. This is the COUNT backstop beside CLAUDE.md
"Step-Back Discipline", whose SHAPE signals still escalate at any round.

A verdict the route sends to another fix round, ``high_findings`` (a HIGH, or
an UNRESOLVED tracker original) or ``medium_only_fix_in_parent`` (MEDIUMs
fixed in the parent), becomes ``escalate_round_cap`` once its review round
(``_own_pr_review_state_bound.review_round``) is past the cap. Every other
state is left alone: a PASS merges at any round, a ``medium_only_defer``
merges, and a ``design_conflict`` keeps its own escalation.

The cap is ``review.round_cap`` (default :data:`DEFAULT_ROUND_CAP`), read from
the BASE ``.hstack.yaml`` like every other ``review.*`` knob here, so a PR
cannot raise its own cap. A top-level ``DECIDED:`` comment after the latest
round cap escalation re-enables the normal route: the cap then counts only the
heads reviewed after that decision. An unprovable round (``None``) is never
capped: the route already names it, and guessing a round would escalate on
nothing.

Only the OPERATOR clears the hold (SVM#178, TVM#355): the clearing comment's
author must be the repository owner (from the PR ``url``) or a login listed in
the base ``review.round_cap_operator_logins``, and never a bot (a ``[bot]``
login or ``type: Bot``) nor a trusted Agent Review account. The general
``DECIDED:`` sentinel stays authorship-free (hstack#943): agents post it to
record a relayed answer. This hold exists to force the operator in, so it
alone is gated on the author.
"""

from __future__ import annotations

import re
import subprocess
import urllib.parse
from collections.abc import Callable
from typing import NamedTuple

from _own_pr_review_state_bound import review_round
from _own_pr_review_state_cycle_table import (
    ESCALATION_PREFIX,
    ROUND_CAP_MARKER,
    escalation_rows,
    recorded_rounds,
    render_escalation,
)
from _own_pr_review_state_locate import _publication_created_at, latest_review_at_head
from _own_pr_review_state_parse import _TRUSTED_AGENT_REVIEW_LOGINS, JsonObject
from _own_pr_review_state_policy import ReviewKnobError, _fix_policy_review_mapping, git_cwd

DEFAULT_ROUND_CAP = 5
ROUND_CAP_STATE = "escalate_round_cap"
#: The states that would take one more fix round on the PR.
CAPPED_STATES: frozenset[str] = frozenset({"high_findings", "medium_only_fix_in_parent"})
_DECIDED_PREFIX = "DECIDED:"
OPERATOR_LOGINS_KNOB = "round_cap_operator_logins"
_PR_URL_OWNER = re.compile(r"^https://[^/]+/([^/]+)/[^/]+/pull/\d+")
#: ``(host, owner/name)`` of a PR ``url``: the repository whose base owns its operator list.
_PR_URL_PARTS = re.compile(r"^https://([^/]+)/([^/]+/[^/]+)/pull/\d+")
_PROBE_TIMEOUT_SECONDS = 30
#: The status line ``gh api --include`` prints first, e.g. ``HTTP/2.0 404 Not Found``.
_HTTP_STATUS_LINE = re.compile(r"^HTTP/\S+ (\d{3})\b")
#: Runs an argv to completion; a ``str`` names why it could not run at all (:func:`run_command`).
Runner = Callable[[list[str]], "subprocess.CompletedProcess[str] | str"]


class Unreadable(NamedTuple):
    """Why a base ``.hstack.yaml`` could not be read: a missing ref, a missing file or a tool failure (hstack#5482)."""

    cause: str


class BaseConfigSource(NamedTuple):
    """*where* (``{ref}`` = the base ref) names it; *read* returns the text or :class:`Unreadable` (one request)."""

    where: str
    read: Callable[[str], str | Unreadable]


class _HttpAnswer(NamedTuple):
    """One ``gh api --include`` answer: the HTTP status from its status line (``None`` with no line), body, failure."""

    status: int | None
    body: str
    failure: str


def read_review_round_cap(base_ref: str = "main", *, show_base: Callable[[str], str | None] | None = None) -> int:
    """``review.round_cap`` of the BASE config: a positive integer, else :class:`ReviewKnobError`."""
    source = _injected_source(show_base) if show_base is not None else checkout_config_source(run_command)
    config_text = _read_base_config(base_ref, "round_cap", source)
    value = _fix_policy_review_mapping(base_ref, config_text, "round_cap").get("round_cap", DEFAULT_ROUND_CAP)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ReviewKnobError(
            f"review.round_cap in origin/{base_ref}:.hstack.yaml must be a positive YAML integer; "
            f"got {type(value).__name__} {value!r}. Omit it to keep the default ({DEFAULT_ROUND_CAP})."
        )
    return value


def read_round_cap_operator_logins(
    base_ref: str = "main", pr_url: str | None = None, *,
    show_base: Callable[[str], str | None] | None = None, run: Runner | None = None,
) -> frozenset[str]:
    """``review.round_cap_operator_logins`` of the BASE config: extra logins that may clear a round cap hold.

    OPERATOR RULING 2026-11-30, option A (DECIDED on hstack#5515, comment
    7285719957): the list is ALWAYS read from the base branch of the PR's own
    repository through the GitHub API, on the host the PR ``url`` names
    (:func:`pr_config_source`); there is no checkout path, so neither a
    ``--repo`` aimed elsewhere nor a same-named repository on another host
    lends its operators. *run* replaces :func:`run_command` (a test seam).
    Absent means none: the repository owner alone clears it. Any shape but a
    list of non-empty strings, an unusable ``url`` or an unreadable base raises
    :class:`ReviewKnobError`.
    """
    source = _injected_source(show_base) if show_base is not None else pr_config_source(pr_url, run or run_command)
    config_text = _read_base_config(base_ref, OPERATOR_LOGINS_KNOB, source)
    value = _fix_policy_review_mapping(base_ref, config_text, OPERATOR_LOGINS_KNOB).get(OPERATOR_LOGINS_KNOB, [])
    if not isinstance(value, list) or not all(isinstance(login, str) and login.strip() for login in value):
        raise ReviewKnobError(
            f"review.{OPERATOR_LOGINS_KNOB} in {source.where.format(ref=base_ref)}:.hstack.yaml must be a YAML "
            f"list of GitHub logins; got {type(value).__name__} {value!r}. "
            "Omit it to let only the repository owner clear."
        )
    return frozenset(login.strip() for login in value)


def round_cap_operators(pr_data: JsonObject, extra_logins: frozenset[str] = frozenset()) -> frozenset[str]:
    """The logins whose ``DECIDED:`` clears a round cap hold: the owner named by the PR ``url``, plus *extra_logins*.

    The owner comes from the payload ``gh pr view`` already returned, so no
    API call is added. A payload without a readable ``url`` names no owner:
    then only *extra_logins* clear, which fails closed.
    """
    match = _PR_URL_OWNER.match(str(pr_data.get("url") or ""))
    return extra_logins | ({match.group(1)} if match else frozenset())


def operator_logins_matter(result: JsonObject, pr_data: JsonObject) -> bool:
    """Whether ``review.round_cap_operator_logins`` can change *result*, the classification read without them.

    Only a fix-round state (or its cap) with a ``DECIDED:`` after the LATEST round cap escalation is decided by who
    wrote it. A bot's or a reviewer's clears under no list, and one after the owner's own changes nothing (the FIRST
    clearing reply counts): neither causes the API read, nor a refusal when it fails (hstack#5515 round 2).
    """
    if result.get("state") not in CAPPED_STATES | {ROUND_CAP_STATE}:
        return False
    raw = pr_data.get("comments")
    comments = [c for c in raw if isinstance(c, dict)] if isinstance(raw, list) else []
    escalations = [_publication_created_at(c) for c in comments if _is_escalation(c)]
    if not escalations:
        return False
    owner_at = clearing_decision_at(comments, round_cap_operators(pr_data))
    return any(
        _body(c).lstrip().startswith(_DECIDED_PREFIX) and _publication_created_at(c) > max(escalations)
        and (owner_at is None or _publication_created_at(c) < owner_at)
        and _operator_authored(c, frozenset({_login(c)}))
        for c in comments
    )


def run_command(argv: list[str]) -> subprocess.CompletedProcess[str] | str:
    """*argv* run to completion in this checkout (hstack#5809), or why it could not run at all (the :data:`Runner`)."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=_PROBE_TIMEOUT_SECONDS,
                              cwd=git_cwd())
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return f"{argv[0]} could not run: {exc}"


def pr_config_source(pr_url: str | None, run: Runner = run_command) -> BaseConfigSource:
    """The base ``.hstack.yaml`` of the repository *pr_url* belongs to, through ``gh api --hostname <its host>``.

    A url that names no host and repository raises :class:`ReviewKnobError`:
    no other repository may stand in for it.
    """
    match = _PR_URL_PARTS.match(str(pr_url or ""))
    if match is None:
        raise ReviewKnobError(
            f"cannot resolve review.{OPERATOR_LOGINS_KNOB}: the PR url {pr_url!r} names no host and repository "
            "(expected https://<host>/<owner>/<name>/pull/<n>); refusing to read another repository's operators"
        )
    host, repository = match.group(1), match.group(2)
    return BaseConfigSource(f"{host}/{repository}@{{ref}}", lambda ref: _gh_read_base(host, repository, ref, run))


def checkout_config_source(run: Runner = run_command) -> BaseConfigSource:
    """``origin/<base>:.hstack.yaml`` of the checkout (``review.round_cap``, like every other base knob here)."""
    def read(ref: str) -> str | Unreadable:
        show = run(["git", "show", f"origin/{ref}:.hstack.yaml"])
        if not isinstance(show, str) and show.returncode == 0:
            return show.stdout
        return Unreadable(_git_base_failure(ref, run, show))

    return BaseConfigSource("origin/{ref}", read)


def _injected_source(show_base: Callable[[str], str | None]) -> BaseConfigSource:
    def read(ref: str) -> str | Unreadable:
        text = show_base(ref)
        return text if text is not None else Unreadable("the supplied reader returned None")

    return BaseConfigSource("origin/{ref}", read)


def _read_base_config(base_ref: str, knob: str, source: BaseConfigSource) -> str:
    """The base ``.hstack.yaml`` text for ``review.<knob>``; :class:`ReviewKnobError` naming why it is unreadable."""
    answer = source.read(base_ref)
    if isinstance(answer, Unreadable):
        raise ReviewKnobError(
            f"cannot read {source.where.format(ref=base_ref)}:.hstack.yaml to resolve review.{knob}: "
            f"{answer.cause}; refusing to guess the base-owned policy"
        )
    return answer


def _stderr(done: subprocess.CompletedProcess[str]) -> str:
    return (done.stderr or "").strip() or "no stderr"


def _git_base_failure(base_ref: str, run: Runner, show: subprocess.CompletedProcess[str] | str) -> str:
    """Why ``origin/<base>:.hstack.yaml`` is unreadable: a missing ref, a missing file, or *show*'s own failure."""
    ref = run(["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{base_ref}^{{commit}}"])
    if isinstance(ref, str):
        return ref
    if ref.returncode == 1:
        return f"the base ref origin/{base_ref} is missing from this checkout (fetch origin first)"
    if ref.returncode != 0:
        return f"git rev-parse failed (exit {ref.returncode}): {_stderr(ref)}"
    tree = run(["git", "ls-tree", "--name-only", f"origin/{base_ref}", "--", ".hstack.yaml"])
    if isinstance(tree, str):
        return tree
    if tree.returncode != 0:
        return f"git ls-tree failed (exit {tree.returncode}): {_stderr(tree)}"
    if not tree.stdout.strip():
        return f"origin/{base_ref} has no .hstack.yaml (the base-owned config is missing)"
    return show if isinstance(show, str) else f"git show failed (exit {show.returncode}): {_stderr(show)}"


def _gh_get(run: Runner, host: str, endpoint: str, *, raw: bool = False) -> _HttpAnswer:
    """``gh api --include`` on *endpoint*: the status is read from the HTTP status line, never from stderr text."""
    accept = ["-H", "Accept: application/vnd.github.raw"] if raw else []
    done = run(["gh", "api", "--hostname", host, "--include", *accept, endpoint])
    if isinstance(done, str):
        return _HttpAnswer(None, "", done)
    head, blank, body = done.stdout.replace("\r\n", "\n").partition("\n\n")
    status = _HTTP_STATUS_LINE.match(head)
    code = int(status.group(1)) if status else None
    failure = f"gh api {endpoint} answered HTTP {code}" if code else f"gh api {endpoint} exited {done.returncode}"
    if code == 200 and (done.returncode != 0 or not blank):  # the body may be cut short: never read it as an answer
        return _HttpAnswer(None, "", f"{failure} but was cut short (exit {done.returncode}): {_stderr(done)}")
    return _HttpAnswer(code, body, f"{failure}: {_stderr(done)}")


def _gh_read_base(host: str, repository: str, base_ref: str, run: Runner) -> str | Unreadable:
    """The ``.hstack.yaml`` of *repository* at *base_ref*, or why not, from ONE contents request (hstack#5515).

    A 404 is told apart by one branch probe (missing branch, or no file on an
    existing branch); every cause keeps the contents request's own failure.
    """
    quoted = urllib.parse.quote(base_ref, safe="")
    contents = _gh_get(run, host, f"repos/{repository}/contents/.hstack.yaml?ref={quoted}", raw=True)
    if contents.status == 200:
        return contents.body
    if contents.status != 404:
        return Unreadable(contents.failure)
    branch = _gh_get(run, host, f"repos/{repository}/branches/{urllib.parse.quote(base_ref, safe='/')}")
    if branch.status == 404:
        return Unreadable(f"the base branch {base_ref} is missing from {host}/{repository} ({contents.failure})")
    if branch.status == 200:
        return Unreadable(f"{host}/{repository}@{base_ref} has no .hstack.yaml ({contents.failure})")
    return Unreadable(f"{contents.failure}; the branch probe could not tell why: {branch.failure}")


def apply_round_cap(
    result: JsonObject, *, round_no: int | None, publications: list[JsonObject], comments: list[JsonObject],
    head_sha: str, cap: int, operators: frozenset[str] = frozenset(),
) -> JsonObject:
    """*result*, or ``escalate_round_cap`` when it is one more fix round past the cap.

    *operators* (:func:`round_cap_operators`) are the logins whose ``DECIDED:`` clears the hold.
    """
    if result.get("state") not in CAPPED_STATES or round_no is None:
        return result
    counted = rounds_counted(round_no, publications, comments, head_sha=head_sha, operators=operators)
    if counted <= cap:
        return result
    rows = escalation_rows(publications, head_sha, round_no)
    routed = str(result["state"])
    return {
        **result,
        "state": "escalate_round_cap",
        "routed_state": routed,
        "rationale": (
            f"review round {round_no} on HEAD {head_sha[:12]} is past review.round_cap={cap} "
            f"({counted} rounds counted) and the verdict routes to {routed}: post the USER DECISION REQUIRED "
            "comment (escalation_body) once for this head and STOP pushing until a DECIDED: comment from the "
            "operator account (the repository owner or a review.round_cap_operator_logins login) answers it"
        ),
        "review_round": round_no,
        "round_cap": cap,
        "rounds_counted": counted,
        "deferral_route": False,
        "escalation_posted": escalation_posted(comments, head_sha),
        "escalation_body": render_escalation(rows, head_sha=head_sha, round_no=round_no, cap=cap, routed_state=routed),
    }


def rounds_counted(
    round_no: int, publications: list[JsonObject], comments: list[JsonObject], *, head_sha: str,
    operators: frozenset[str] = frozenset(),
) -> int:
    """*round_no*, or after a clearing ``DECIDED:`` only the heads reviewed after it.

    After a decision the rounds are counted by the runner rule too
    (``review_round`` on the publications after it), so a current head whose
    verdict is an automated submitted review counts as a round, while an
    automated review on an EARLIER head still never does. With no verdict on
    the current head since the decision, the canonical heads since it count:
    0 right after the clearance.
    """
    cleared_at = clearing_decision_at(comments, operators)
    if cleared_at is None:
        return round_no
    recent = [p for p in publications if _publication_created_at(p) > cleared_at]
    if latest_review_at_head(recent, head_sha) is not None:
        return review_round(recent, head_sha)
    return len(recorded_rounds(recent))


def clearing_decision_at(comments: list[JsonObject], operators: frozenset[str] = frozenset()) -> str | None:
    """When the first operator ``DECIDED:`` after the LATEST round cap escalation was posted; ``None`` if unanswered.

    A ``DECIDED:`` whose author is not one of *operators*, or is a bot or a
    trusted Agent Review account, is ignored (:func:`_operator_authored`).
    """
    escalations = [_publication_created_at(c) for c in comments if _is_escalation(c)]
    if not escalations:
        return None
    latest = max(escalations)
    decided = [
        _publication_created_at(c) for c in comments
        if _body(c).lstrip().startswith(_DECIDED_PREFIX) and _publication_created_at(c) > latest
        and _operator_authored(c, operators)
    ]
    return min(decided) if decided else None


def escalation_posted(comments: list[JsonObject], head_sha: str) -> bool:
    """Whether a round cap escalation naming *head_sha* is already on the PR (de-duplication by head)."""
    needle = f"**head:** `{head_sha.lower()}`"
    return any(_is_escalation(c) and needle in _body(c).lower() for c in comments)


def _operator_authored(comment: JsonObject, operators: frozenset[str]) -> bool:
    """Whether *comment* was written by a human operator account: one of *operators*, never a bot or a reviewer."""
    actor, login = comment.get("author") or comment.get("user"), _login(comment).casefold()
    if not isinstance(actor, dict) or not login:
        return False
    if login.endswith("[bot]") or str(actor.get("type") or "") == "Bot" or actor.get("is_bot") is True:
        return False
    # GitHub logins are case-insensitive: both sides are compared casefolded (hstack#5482).
    reviewers = {reviewer.casefold() for reviewer in _TRUSTED_AGENT_REVIEW_LOGINS}
    return login in {operator.casefold() for operator in operators} and login not in reviewers


def _login(comment: JsonObject) -> str:
    actor = comment.get("author") or comment.get("user")
    return str(actor.get("login") or "") if isinstance(actor, dict) else ""


def _is_escalation(comment: JsonObject) -> bool:
    body = _body(comment)
    return body.lstrip().startswith(ESCALATION_PREFIX) and ROUND_CAP_MARKER in body


def _body(comment: JsonObject) -> str:
    return str(comment.get("body") or "")


def post_escalation(pr: int, repo: str | None, classification: JsonObject) -> str:
    """Post the escalation of *classification* once; ``posted``, ``already-posted`` or ``not-capped``.

    A failed ``gh pr comment`` raises ``subprocess.CalledProcessError``: the
    caller reports it and exits non-zero, never a silent skip.
    """
    if classification.get("state") != ROUND_CAP_STATE:
        return "not-capped"
    if classification.get("escalation_posted"):
        return "already-posted"
    cmd = ["gh", "pr", "comment", str(pr), "--body-file", "-"]
    if repo:
        cmd.extend(["--repo", repo])
    subprocess.run(cmd, input=str(classification["escalation_body"]), text=True, check=True, capture_output=True)
    return "posted"
