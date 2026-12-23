"""The GitHub reads of the ``fleet_claude_gate`` rows (programme claude-review-budget-2026-12, row 8; hstack#6573).

Three things about one repository, each read apart so a row can grade its rotation apart from its readiness:

* its ``.hstack.yaml``: the pin, ``sync_exclude`` and ``review.claude_grants.ledger_repo`` (a consumer's is ONE
  contents read, the same cached read the ``consumers`` section makes; the board's own is its checkout's file);
* its rotation: the repository variable ``AGENT_REVIEW_REVIEWERS`` when set, else the ``AGENT_REVIEW_REVIEWERS``
  line of the policy file its review job stages from its default branch (``.github/`` first, then ``scripts/``,
  the lookup order of the review workflow);
* its adoption evidence: the commit status ``claude-review-gate-adoption`` on its default-branch head, and the git
  blob of the review script that head executes (``.github/agent-review.sh``, else ``scripts/agent-review.sh``).

Any failed read raises (the row is UNKNOWN); only an explicit 404 of an optional object (no variable, no policy file
in one directory, no review script in one directory) is an answer. REST only.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from check_platform import consumer_census as census
from check_platform.consumers import contents_answer, parse_pin
from check_platform.context import TTL_LIVE_SECONDS, Context, GhRunner
from check_platform.owner_reader import owner_json
from check_platform.rows import GitHubNotFound, MeasureError

ADOPTION_CONTEXT = "claude-review-gate-adoption"
ROTATION_VARIABLE = "AGENT_REVIEW_REVIEWERS"
#: Where a review job stages its review script and policy from, in the review workflow's lookup order.
REVIEW_DIRS = (".github", "scripts")
REVIEW_SCRIPT = "agent-review.sh"
#: Commits before the head read for a status while the head's own check still runs (:func:`adoption`).
LOOKBACK = 10
POLICY_FILE = "agent-review-policy.sh"
_POLICY_LINE = re.compile(r'^AGENT_REVIEW_REVIEWERS="([^"]*)"', re.MULTILINE)
_STATUS_JQ = (f'{{sha: .sha, statuses: [.statuses[] | select(.context == "{ADOPTION_CONTEXT}") '
              '| {state: .state, description: .description}]}')


@dataclass(frozen=True)
class RepoConfig:
    """What the readiness of one repository needs from its ``.hstack.yaml``."""

    pin: tuple[int, ...] | None
    sync_exclude: tuple[str, ...]
    #: ``review.claude_grants.ledger_repo``; ``""`` when absent (the repository is its own ledger).
    ledger_repo: str


@dataclass(frozen=True)
class Rotation:
    names: tuple[str, ...]
    source: str


@dataclass(frozen=True)
class Adoption:
    """The default-branch head, the review script it executes and its blob, and the adoption status on it."""

    head: str
    script: str
    blob: str
    #: ``{"state", "description"}`` of the newest ``claude-review-gate-adoption`` status; ``None``: none set.
    status: Mapping[str, str] | None
    #: The commit that status is on: the head, or an earlier one; ``""`` when there is none.
    status_at: str = ""
    #: What else was looked at when there is none, for the message.
    looked: str = ""


def grants_block(text: str, where: str) -> Mapping[str, object]:
    """``review.claude_grants`` of a ``.hstack.yaml`` text; ``{}`` when absent."""
    import yaml

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise MeasureError(f"read {where}", f"not readable YAML ({type(exc).__name__})") from None
    review = doc.get("review") if isinstance(doc, dict) else None
    block = review.get("claude_grants") if isinstance(review, dict) else None
    return block if isinstance(block, dict) else {}


def _sync_exclude(text: str, where: str) -> tuple[str, ...]:
    """The top-level ``sync_exclude`` of a ``.hstack.yaml`` from the parsed document (block or flow style alike)."""
    import yaml

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise MeasureError(f"read {where}", f"not readable YAML ({type(exc).__name__})") from None
    if not isinstance(doc, dict) or "sync_exclude" not in doc:
        return ()
    entries = doc["sync_exclude"]
    if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
        raise MeasureError(f"read {where}", f"expected sync_exclude to be a list of strings, got {entries!r}")
    return tuple(entries)


def parse_config(text: str, where: str, *, pinned: bool) -> RepoConfig:
    ledger = grants_block(text, where).get("ledger_repo", "")
    if not isinstance(ledger, str):
        raise MeasureError(f"read {where}", f"review.claude_grants.ledger_repo is {ledger!r}, not owner/name")
    pin = parse_pin(text, where) if pinned else None
    return RepoConfig(pin, _sync_exclude(text, where), ledger)


def _decoded(answer: object, what: str) -> str:
    if not isinstance(answer, dict) or answer.get("encoding") != "base64" or not isinstance(answer.get("content"), str):
        raise MeasureError(what, f"expected base64 content, got {answer!r}")
    return base64.b64decode(answer["content"]).decode("utf-8", "replace")


def consumer_config(ctx: Context, repo: str) -> RepoConfig:
    what = f"gh api repos/{repo}/contents/.hstack.yaml"
    return parse_config(_decoded(contents_answer(ctx, repo), what), f"{repo}:.hstack.yaml", pinned=True)


def own_config(repo_root: Path) -> RepoConfig:
    path = repo_root / census.HSTACK_YAML
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc
    return parse_config(text, str(path), pinned=False)


def rotation_names(text: str) -> tuple[str, ...]:
    return tuple(name for name in re.split(r"[\s,]+", text) if name)


def _variable(ctx: Context, repo: str, runner: GhRunner | None) -> str | None:
    """The repository variable's value; ``None`` only for an explicit 404 (the variable is not set)."""
    path = f"repos/{repo}/actions/variables/{ROTATION_VARIABLE}"
    try:
        # An object, never a bare string: `gh --jq` prints a string result raw, which is not JSON.
        answer = owner_json(ctx, path, jq="{value: .value}", ttl=TTL_LIVE_SECONDS, runner=runner)
    except GitHubNotFound:
        return None
    value = answer.get("value") if isinstance(answer, dict) else None
    if not isinstance(value, str):
        raise MeasureError(f"gh api {path}", f"expected a value, got {answer!r}")
    return value


def rotation(ctx: Context, repo: str, runner: GhRunner | None) -> Rotation:
    """The rotation the repository's next review runs; a failed read raises, never reads as "no Claude"."""
    value = _variable(ctx, repo, runner)
    if value is not None:
        return Rotation(rotation_names(value), f"repository variable {ROTATION_VARIABLE}")
    for directory in REVIEW_DIRS:
        path = f"{directory}/{POLICY_FILE}"
        try:
            answer = owner_json(ctx, f"repos/{repo}/contents/{path}", jq="{content: .content, encoding: .encoding}",
                                ttl=TTL_LIVE_SECONDS, runner=runner)
        except GitHubNotFound:
            continue
        match = _POLICY_LINE.search(_decoded(answer, f"gh api repos/{repo}/contents/{path}"))
        if match is None:
            raise MeasureError(f"read {repo}:{path}", f"no {ROTATION_VARIABLE}=\"...\" line in its policy file")
        return Rotation(rotation_names(match.group(1)), f"{path} on its default branch (no repository variable)")
    raise MeasureError(f"read the rotation of {repo}", f"no {ROTATION_VARIABLE} variable and no {POLICY_FILE} in "
                       f"{' or '.join(REVIEW_DIRS)} on its default branch")


def _script_blob(ctx: Context, repo: str, head: str, runner: GhRunner | None) -> tuple[str, str]:
    for directory in REVIEW_DIRS:
        try:
            blobs = owner_json(ctx, f"repos/{repo}/contents/{directory}?ref={head}",
                               jq=f'[.[] | select(.name == "{REVIEW_SCRIPT}") | .sha]', ttl=TTL_LIVE_SECONDS,
                               runner=runner)
        except GitHubNotFound:
            continue
        if isinstance(blobs, list) and blobs and isinstance(blobs[0], str):
            return f"{directory}/{REVIEW_SCRIPT}", blobs[0]
    return "", ""


def _status_on(ctx: Context, repo: str, ref: str, runner: GhRunner | None) -> tuple[str, Mapping[str, str] | None]:
    """The sha ``ref`` names and the newest adoption status on it."""
    path = f"repos/{repo}/commits/{ref}/status"
    combined = owner_json(ctx, path, jq=_STATUS_JQ, ttl=TTL_LIVE_SECONDS, runner=runner)
    if not isinstance(combined, dict) or not isinstance(combined.get("sha"), str):
        raise MeasureError(f"gh api {path}", f"expected a head sha, got {combined!r}")
    statuses = combined.get("statuses")
    if not isinstance(statuses, list):
        raise MeasureError(f"gh api {path}", f"expected statuses, got {statuses!r}")
    newest = statuses[0] if statuses and isinstance(statuses[0], dict) else None
    return combined["sha"], {key: str(newest.get(key) or "") for key in ("state", "description")} if newest else None


def _earlier_status(ctx: Context, repo: str, head: str, runner: GhRunner | None, lookback: int) -> tuple[
        str, Mapping[str, str] | None]:
    """The newest status, pass or fail, on the ``lookback`` commits before ``head``, and its commit."""
    path = f"repos/{repo}/commits?sha={head}&per_page={lookback + 1}"
    shas = owner_json(ctx, path, jq="[.[].sha]", ttl=TTL_LIVE_SECONDS, runner=runner)
    if not isinstance(shas, list) or not all(isinstance(sha, str) for sha in shas):
        raise MeasureError(f"gh api {path}", f"expected a list of shas, got {shas!r}")
    for sha in shas[1:]:
        _, status = _status_on(ctx, repo, sha, runner)
        if status is not None:
            return sha, status
    return "", None


def adoption(ctx: Context, repo: str, runner: GhRunner | None, lookback: int = 0) -> Adoption:
    """The adoption evidence on the default-branch head; ``script`` is ``""`` when no review script is there.

    With ``lookback``, a head that carries no status YET is judged on the newest one within that many commits before
    it: the check needs a minute or two after every push, and a status binds the BYTES of the script it checked, so it
    proves the head exactly while the head's script is the same blob (the caller compares them)."""
    answer = owner_json(ctx, f"repos/{repo}", jq="{default_branch: .default_branch}", ttl=TTL_LIVE_SECONDS,
                        runner=runner)
    branch = answer.get("default_branch") if isinstance(answer, dict) else None
    if not isinstance(branch, str) or not branch:
        raise MeasureError(f"gh api repos/{repo}", f"expected its default branch, got {answer!r}")
    head, status = _status_on(ctx, repo, branch, runner)
    script, blob = _script_blob(ctx, repo, head, runner)
    at = head if status is not None else ""
    if status is None and script and lookback:
        at, status = _earlier_status(ctx, repo, head, runner, lookback)
    return Adoption(head, script, blob, status, at, f" nor on the {lookback} commits before it" if lookback else "")
