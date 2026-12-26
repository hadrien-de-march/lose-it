"""What earlier session reviews of a branch found and no verdict shows yet (docs/session-review.md).

A review of a commit that was replaced before the review job ran on it leaves its findings in its evidence tag only.
They belong to the change, not to that commit: the brief of the next review holds them, on both sides, and one that is
not graded resolved still blocks. Python 3.8 and the standard library only: the session's machine and the review job
both load this file.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import quote

from session_review_answer import BLOCKING, as_verdict, final_text_of, opinion_in
from session_review_brief import Earlier, sha256_text
from session_review_records import Api, ApiError, Records, Start, branch8, line_hash, read_evidence


@dataclass(frozen=True)
class Unposted:
    """The earlier reviews of a change that no verdict took in."""

    findings: tuple[Earlier, ...] = ()
    #: The findings about this very patch: a new commit without a change repairs nothing, so no grade closes them.
    held: frozenset[str] = frozenset()
    #: The reviews that were read, and those whose answer nobody can read.
    runs: tuple[str, ...] = ()
    unread: tuple[str, ...] = ()
    #: Those of *unread* that read this very patch: nothing of theirs can be graded.
    unread_here: tuple[str, ...] = ()
    #: The commit each finding was made on, by the finding's id.
    heads: Mapping[str, str] = field(default_factory=dict)


def said(evidence: object) -> Mapping[str, object] | None:
    """The verdict in a review's evidence, whatever else is wrong with it; None when it holds no readable answer."""
    answer = opinion_in(str(evidence.get("final_text") or "")) if isinstance(evidence, Mapping) else None
    return None if answer is None else as_verdict(answer, ())


def as_json(text: str) -> object:
    """The JSON of an evidence tag; None when it is none."""
    try:
        return json.loads(text)
    except ValueError:  # why: a tag that holds no JSON is a review nobody can read, and is counted as one
        return None


def as_earlier(run_id: str, verdict: Mapping[str, object], judged_text: str = "") -> tuple[Earlier, ...]:
    """The blocking findings of one review, each on one line and named after its review."""
    found: list[Earlier] = []
    items = verdict.get("findings")
    for item in items if isinstance(items, list) else []:
        if item["severity"] in BLOCKING:
            path, line, text = str(item["file"] or ""), int(item["line"] or 0), " ".join(item["description"].split())
            name = sha256_text(f"{run_id}\n{item['severity']}\n{path}\n{line}\n{len(found)}\n{text}")[:8]
            found.append(Earlier(name, item["severity"], path, line, text, judged_text))
    return tuple(found)


def _last_words(run_id: str, text: str) -> Earlier:
    """An answer nobody can read, as a HIGH that the next reviewer grades by its end."""
    end = " ".join(final_text_of(text).split())[-300:]
    said = f"Review {run_id} of an earlier commit has no answer that can be read. It ends: {end}"
    return Earlier(sha256_text(f"{run_id}\n{said}")[:8], "HIGH", "", 0, said)


def _open(known: Records, head: str, patch12: str, branch: str, commits: Collection[str]) -> list[Start]:
    closed = {item.run_id for item in known.verdicts} | set(known.carried)
    return [start for start in known.starts if start.run_id not in closed and start.head12 != head[:12] and (
        start.patch12 == patch12 or start.branch8 == branch8(branch) or start.head12 in commits)]


def unposted(api: Api, repo: str, known: Records, head: str, patch_id: str, branch: str,
             lent: Collection[str] | None = None) -> Unposted:
    """The reviews of other commits of this branch, or of the same patch, whose findings no verdict shows.

    *lent*, for a review by another session, holds the change's commits (12 characters each), wherever they were
    reviewed. Such a review also grades an earlier answer nobody can read, by its last words.
    """
    findings: list[Earlier] = []
    heads: dict[str, str] = {}
    held, runs, unread, here = set(), [], [], []
    for start in _open(known, head, patch_id[:12], branch, lent or ()):
        text = read_evidence(api, repo, start.run_id)
        if text is None:  # never delivered, or given up: counted by the checker
            continue
        evidence, same = as_json(text), start.patch12 == patch_id[:12]
        verdict = said(evidence)
        if verdict is None or not isinstance(evidence, Mapping):
            unread.append(start.run_id)
            here += [start.run_id] if same else []
            findings += [_last_words(start.run_id, text)] if lent is not None and not same else []
            continue
        mine = as_earlier(start.run_id, verdict, str(evidence.get("body_sha256") or ""))
        heads.update({item.id: str(evidence.get("head")) for item in mine})
        findings += mine
        runs += [start.run_id] if mine else []
        held |= {item.id for item in mine} if same else set()
    return Unposted(tuple(findings), frozenset(held), tuple(runs), tuple(unread), tuple(here), heads)


def _flagged_line(api: Api, repo: str, head: str, item: Earlier) -> str:
    """The text a finding named, read from GitHub at the commit it was made on; "" when it cannot be read."""
    try:
        found = api("GET", f"repos/{repo}/contents/{quote(item.path)}?ref={head}", None)
    except ApiError as error:
        if error.status != 404:
            raise
        return ""
    if not isinstance(found, Mapping):
        return ""
    lines = base64.b64decode(str(found.get("content") or "")).decode("utf-8", "replace").split("\n")
    return lines[item.line - 1].strip() if 0 < item.line <= len(lines) else ""


def unchanged(api: Api, repo: str, before: Unposted, resolved: Collection[str], added: Collection[str]) -> int:
    """How many earlier MEDIUM findings are called repaired although the change still adds the line they named.

    A line nobody can read counts as unchanged. A severe finding needs no look: a server reviewer confirms each one.
    """
    count = 0
    for item in before.findings:
        if item.severity == "MEDIUM" and item.id in resolved and item.id not in before.held:
            text = _flagged_line(api, repo, before.heads[item.id], item) if item.path else ""
            count += not text or line_hash(item.path, text) in added
    return count


def same_patch_problem(before: Unposted) -> str:
    """Why no review of this commit may start: an earlier one read exactly this patch and found something."""
    named = [f"{item.path}:{item.line}" for item in before.findings if item.id in before.held]
    if not named:
        return ""
    return (f"review {', '.join(before.runs)} read exactly this patch and found {len(named)} thing(s) to repair "
            f"({', '.join(named[:3])}): commit the repair and prepare again. If they are wrong, say why on the "
            "pull request: a founder decides")


def round_notice(earlier: Sequence[Earlier], lent: bool = False) -> str:
    """What the session has to know before a review of a repaired change; empty when nothing is open."""
    severe = [item for item in earlier if item.severity != "MEDIUM"]
    lines = [f"Earlier reviews of this change left {len(earlier)} finding(s); this review grades each one."]
    if severe and not lent:
        lines.append(f"{len(severe)} of them are HIGH or a design conflict. If this review calls them repaired, "
                     "another session has to confirm a HIGH by lending its review; a founder decides a design "
                     "conflict.")
    return "\n".join(lines) + "\n\n" if earlier else ""
