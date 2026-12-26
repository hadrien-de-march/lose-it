"""Worst verdict wins: join a session review with the server's, and keep what blocked (docs/session-review.md).

``worst`` joins several session runs of one head, ``merged`` adds the session's blocking findings to a server
reviewer's verdict, ``agreement`` compares the two, and ``block_records`` keeps a blocking verdict on main's
commit of the day, where neither deleting a comment nor opening another pull request removes it.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Mapping, TypedDict

from session_review_git import Change, Neutral, blob, neutral_repo
from session_review_records import (
    Api,
    Verdict,
    block_texts,
    carried_text,
    day_anchor,
    gh_api,
    line_hash,
    post_status,
    verdict_text,
)

SEVERE = ("HIGH", "DESIGN_CONFLICT")
BLOCKING = (*SEVERE, "MEDIUM")
#: Opens the description of a finding only the session's reviewer made.
SESSION_PREFIX = "Session review: "
#: The server reviewers, as the review script writes them in "Used reviewer" (its ``_KNOWN_REVIEWERS`` and the
#: fallback subscription). Any other name (a gate, a cost stop, an outage) graded nothing.
REVIEWERS = ("codex", "grok", "claude", "claude2", "claude3", "claude4", "claude-fallback", "claude-api")
#: The name of an accepted session review.
SESSION = "session"

Finding = Mapping[str, object]
Payload = Dict[str, object]


class RunState(TypedDict):
    """One session run that stood, as the check hands it to the later steps."""

    run_id: str
    tag: str
    session8: str
    harness8: str
    verdict: Payload


class Graded(TypedDict):
    """An earlier finding: ``resolved`` when every run that stood says so and cites a place, else ``unresolved``."""

    id: str
    severity: str
    file: str
    line: int
    text: str
    state: str
    citation: str


class State(TypedDict):
    """``state.json``: what the check found."""

    pr: int
    patch12: str
    decision: str
    undelivered: int
    sampled: bool
    runs: list[RunState]
    session: Payload | None
    #: The runs without a verdict record of their own whose findings this verdict takes over.
    carried: list[str]
    #: Each earlier finding a brief held, with its grade.
    earlier: list[Graded]
    #: A lent run takes a server reviewer's place here.
    lent: bool


def severity(finding: Finding) -> str:
    return str(finding.get("severity") or "").upper()


def all_findings(payload: Mapping[str, object]) -> list[Payload]:
    """Every finding of a verdict; one that is no object raises, so it is never dropped in silence."""
    found = payload.get("findings") or []
    if not isinstance(found, list) or not all(isinstance(item, dict) for item in found):
        raise ValueError("the findings of a verdict are not a list of objects")
    return found


def findings_of(payload: Mapping[str, object], severities: Sequence[str] = BLOCKING) -> list[Payload]:
    return [dict(item) for item in all_findings(payload) if severity(item) in severities]


def _key(finding: Finding) -> tuple[str, object, str]:
    return str(finding.get("file") or ""), finding.get("line"), severity(finding)


def _with_added(base: Mapping[str, object], added: Iterable[Finding]) -> Payload:
    findings = [*all_findings(base), *added]
    fails = base.get("verdict") == "FAIL" or any(severity(item) in BLOCKING for item in findings)
    return {**base, "verdict": "FAIL" if fails else "PASS", "findings": findings}


def worst(payloads: Sequence[Mapping[str, object]]) -> Payload:
    """One verdict for every session run of a head: all their blocking findings, on the worst run's verdict."""
    if not payloads:
        raise ValueError("worst() needs at least one session verdict")
    ranked = sorted(payloads, key=lambda item: (-len(findings_of(item, SEVERE)), -len(findings_of(item))))
    result = dict(ranked[0])
    for other in ranked[1:]:
        known = {_key(item) for item in all_findings(result)}
        result = _with_added(result, [item for item in findings_of(other) if _key(item) not in known])
    return _with_added(result, [])


def merged(server: Mapping[str, object], session: Mapping[str, object]) -> Payload:
    """The server's verdict with the blocking findings only the session made, each named as such."""
    known = {_key(item) for item in all_findings(server)}
    added = [{**item, "description": SESSION_PREFIX + str(item.get("description") or "")}
             for item in findings_of(session) if _key(item) not in known]
    return _with_added(server, added)


def agreement(server: Mapping[str, object], session: Mapping[str, object]) -> str:
    """``1`` the same severe files, ``miss`` a server HIGH the session has not, ``extra`` the reverse."""
    theirs = {str(item.get("file") or "") for item in findings_of(server, SEVERE)}
    ours = {str(item.get("file") or "") for item in findings_of(session, SEVERE)}
    if theirs - ours:
        return "miss"
    return "extra" if ours - theirs else "1"


def is_reviewer(name: str) -> bool:
    """Whether a used-reviewer name is a server reviewer that graded."""
    return name in REVIEWERS


def write_whole(path: Path, text: str) -> None:
    """The file whole or not at all: the review script may stop a step at any moment and reads what is there."""
    part = path.with_name(f"{path.name}.part")
    part.write_text(text, encoding="utf-8")
    part.replace(path)


def added_line_hashes(changes: Iterable[Change]) -> frozenset[str]:
    """``line_hash`` of every line a pull request adds."""
    found = set()
    for change in changes:
        in_hunk = False
        for line in change.diff.split("\n"):
            in_hunk = line.startswith("@@") or (in_hunk and not line.startswith("diff --git "))
            if in_hunk and line.startswith("+"):
                found.add(line_hash(change.path, line[1:]))
    return frozenset(found)


def block_records(payload: Mapping[str, object], pr: int, patch12: str, by_session: bool,
                  line_of: Callable[[str, int], str]) -> list[tuple[str, str]]:
    """The block records of a verdict, by severity and author; empty when nothing blocks.

    ``line_of(path, number)`` is the text at the head, or "" when there is no such line.
    """
    groups: dict[tuple[str, str], list[str]] = {}
    for item in findings_of(payload):
        mine = by_session or str(item.get("description") or "").startswith(SESSION_PREFIX)
        hashes = groups.setdefault(("H" if severity(item) in SEVERE else "M", "session" if mine else "server"), [])
        path, line = item.get("file"), item.get("line")
        text = line_of(str(path), line).strip() if path and isinstance(line, int) else ""
        # A finding on no readable line still blocks: its hash has no path, so it stands for no added line.
        hashes.append(line_hash(str(path), text) if text else line_hash("", ""))
    return [text for (level, author), hashes in sorted(groups.items())
            for text in block_texts(pr, patch12, level, author, hashes)]


def verdict_records(state: State, agree: str, now: float) -> list[tuple[str, str]]:
    """One ``session-review/verdict`` record for each run that stood."""
    out = []
    for run in state["runs"]:
        own = run["verdict"]
        out.append(verdict_text(Verdict(
            run_id=run["run_id"], pr=state["pr"], session8=run["session8"], patch12=state["patch12"],
            verdict=str(own["verdict"]), high=len(findings_of(own, SEVERE)), medium=len(findings_of(own, ("MEDIUM",))),
            sampled=state["sampled"], agree=agree, harness8=run["harness8"], evidence=run["tag"], at=now)))
    return out


def notes(state: State, agree: str) -> list[str]:
    """The lines the verdict comment carries about the session review."""
    said = {"1": "agreed", "miss": "not agreed (it missed a HIGH)", "extra": "not agreed (it found one more HIGH)"}
    lines = [f"Session review: also run, {said[agree]}"] if agree in said else []
    if state.get("lent"):
        lines.append("Session review: lent by a session that did not write the change")
    count = state["undelivered"]
    if count:
        lines.append(f"{count} review run{'s' if count > 1 else ''} left no answer that can be read")
    if state["carried"]:
        lines.append("Session reviews of this change that no verdict showed, taken into account here: "
                     f"{', '.join(state['carried'])}")
    return lines


def merge_step(home: Path, state: State, verdict: Payload, used: str) -> None:
    """Compare with the server's verdict, and add the session's findings to it where the session counts."""
    session = state["session"]
    if session is None or not is_reviewer(used):
        return
    write_whole(home / "agree", agreement(verdict, session))
    if state["decision"] != "ladder":  # also an accepted review whose answer the script never got
        write_whole(home / "merged.json", json.dumps(merged(verdict, session)))


def finish_records(state: State, verdict: Payload, used: str, agree: str,
                   line_of: Callable[[str, int], str], now: float) -> list[tuple[str, str]]:
    """What is recorded about the verdict being posted: nothing when no reviewer graded."""
    if used != SESSION and not is_reviewer(used):
        return []
    blocks = block_records(verdict, state["pr"], state["patch12"], used == SESSION, line_of)
    carried = [carried_text(run_id, state["pr"]) for run_id in state["carried"]]
    return [*blocks, *verdict_records(state, agree, now), *carried]


def _head_lines(neutral: Neutral, head: str) -> Callable[[str, int], str]:
    def line_of(path: str, number: int) -> str:
        lines = (blob(neutral, head, path) or b"").decode("utf-8", "replace").split("\n")
        return lines[number - 1] if 0 < number <= len(lines) else ""
    return line_of


def finish_step(home: Path, state: State, verdict: Payload, used: str, api: Api) -> None:
    """Record the blocks and the session verdicts, then hand the comment's notes to the renderer."""
    agree = (home / "agree").read_text(encoding="utf-8") if (home / "agree").exists() else "-"
    now = datetime.now(timezone.utc)  # noqa: UP017 - the review job may run an older Python
    notes_file = os.environ.get("AGENT_REVIEW_RUNNER_NOTES_FILE", "")
    if notes_file and (used == SESSION or is_reviewer(used)):
        with open(notes_file, "a", encoding="utf-8") as out:
            out.writelines(f"{line}\n" for line in notes(state, agree))
    with neutral_repo(home / "main.git") as neutral:
        texts = finish_records(state, verdict, used, agree, _head_lines(neutral, os.environ["REVIEW_SHA"]),
                               now.timestamp())
    if texts:
        repo = os.environ["GITHUB_REPOSITORY"]
        anchor = day_anchor(api, repo, now.date())
        for text in texts:
            post_status(api, repo, anchor, text)


def main(argv: Sequence[str]) -> int:
    step, home, verdict_path, used = argv[0], Path(argv[1]), Path(argv[2]), argv[3]
    state = json.loads((home / "state.json").read_text(encoding="utf-8"))
    verdict = json.loads(verdict_path.read_text(encoding="utf-8"))
    if step == "merge":
        merge_step(home, state, verdict, used)
    else:
        finish_step(home, state, verdict, used, gh_api())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
