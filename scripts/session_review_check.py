"""The review job reads the session reviews of a pull request's head, and says whether a server reviewer is needed.

Run by ``agent-review-session.sh check <home>`` from main's code. It reads the live pull request, main's rules and the
records, rebuilds the brief of every delivered run, applies the 19 checks of docs/session-review.md, and writes what
the review script reads: ``accept.json``, ``no-reuse``, ``earlier.txt`` and ``state.json`` (for the later steps).
Whatever it cannot prove leaves the pull request to the server reviewers, with the check's number in the job log.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import session_review_brief as briefs
import session_review_records as records
from session_review_answer import RESOLVED, SEVERE, UNRESOLVED, answered, as_verdict, grade_of, opinion_in, placed
from session_review_check_log import check_agent, check_model, check_untouched, log_refusal
from session_review_check_repo import AFTER_LOG, BEFORE_LOG, Job, Run, check_rules, check_start, repo_refusal
from session_review_check_tests import ROW, missing_tests
from session_review_doubt import (
    harness_text,
    history,
    is_sampled,
    note_texts,
    replacements,
    still_owed,
    undelivered,
    with_lines,
)
from session_review_extract import parse_final
from session_review_git import Neutral, PinnedDiff, blob, neutral_repo
from session_review_merge import (
    Graded,
    Payload,
    RunState,
    State,
    added_line_hashes,
    findings_of,
    worst,
    write_whole,
)
from session_review_proof import unproven
from session_review_scene import Scene, note, read_scene, say, write_record
from session_review_unposted import as_earlier, said

EARLIER_HEADER = "=== Earlier findings of a session review on this pull request: report each one that still holds ==="


def _line_counts(neutral: Neutral, diff: PinnedDiff) -> dict[str, int]:
    return {change.path: briefs.line_count(blob(neutral, diff.head, change.path) or b"") for change in diff.changes}


def read_run(scene: Scene, start: records.Start, tag: str, text: str) -> Run | None:
    """The delivered run with the brief the server builds for it, or None when its evidence is not JSON."""
    try:
        evidence = json.loads(text)
    except ValueError:
        return None
    if not isinstance(evidence, dict):
        return None
    earlier = scene.to_grade(start.lent)
    want = briefs.BriefInput(repo=scene.job.repo, run_id=start.run_id, base=scene.job.base, head=scene.job.head,
                             title=scene.title, body=scene.body, prompt_rules=scene.prompt_rules,
                             earlier=earlier, lent=start.lent)
    brief = briefs.write_up(scene.material, want)
    with neutral_repo(scene.source) as neutral:
        counts = _line_counts(neutral, brief.diff)
    added = added_line_hashes(brief.diff.changes)
    answer = placed(parse_final(str(evidence.get("final_text") or "")) or {}, counts)
    unshown = unproven(answer, earlier, brief.diff.changes, start.lent, scene.body)
    for name, why in unshown.items():
        say(f"run {start.run_id} calls the earlier finding {name} repaired without proof, so it stays open: {why}")
    held = scene.before(start.lent).held | frozenset(unshown)
    return Run(start.run_id, tag, evidence, brief, answer, counts, added, earlier, held, start.lent)


def refusal(job: Job, run: Run | None) -> tuple[int, str] | None:
    """The first of the 19 checks the run fails, as ``(number, reason)``, or None when it stands."""
    if run is None:
        return 13, "the evidence is not a JSON object"
    return repo_refusal(BEFORE_LOG, job, run) or log_refusal(run.evidence, run.brief) \
        or repo_refusal(AFTER_LOG, job, run)


@dataclass(frozen=True)
class Delivered:
    """The delivered runs of this head."""

    runs: list[Run]
    #: Whether they may decide by themselves: each refused one only met an edited title or text, or had no voice here.
    sound: bool
    #: What the refused runs found, by run: a finding never goes with its run.
    refused: dict[str, Payload]
    #: The same with the earlier findings a refused run called open: a lent review closes none of those beside it.
    disputed: list[Payload]
    #: Runs whose answer cannot be read, for which their session has no readable run of this head.
    unread: list[str]


def superseded(job: Job, run: Run, refused: tuple[int, str]) -> bool:
    """Whether a run was refused only because the title or the text of the pull request changed after it."""
    if refused[0] != 3 and refused != (1, "not the live body_sha256"):
        return False
    sound = repo_refusal(((2, check_rules), (4, check_start)), job, run) is None
    return sound and not any(look(run.evidence, run.brief) for look in (check_agent, check_model, check_untouched))


def _disputed(run: Run) -> Payload:
    """What a refused run found, with each earlier finding it graded and did not call repaired."""
    answer = opinion_in(str(run.evidence.get("final_text") or "")) or {}
    graded = {str(item.get("id")) for item in answered(answer, "earlier")}
    return as_verdict(answer, tuple(item for item in run.earlier if item.id in graded))


#: The checks that say whether a lent review counts here at all; the others look at its evidence.
NOT_TO_LEND = (14, 17, 20)


def harmless(job: Job, run: Run, refused: tuple[int, str]) -> bool:
    """Whether a refused run leaves the others as they are. One of a session that may not lend here and found nothing
    has no voice: else anybody could stop the owner's own review by lending one."""
    voiceless = run.lent and refused[0] in NOT_TO_LEND and not findings_of(_disputed(run))
    return voiceless or superseded(job, run, refused)


def _unread(scene: Scene, runs: list[Run], refused: Mapping[str, Payload]) -> list[str]:
    """The runs of this head, or of the same patch before, that hold an answer nobody can read."""
    of_run = {start.run_id: start.session8 for start in scene.job.records.starts}
    known = {run.run_id for run in runs} | set(refused)
    here = [start.run_id for start in scene.job.records.starts if start.head12 == scene.job.head[:12]
            and start.run_id not in known and records.evidence_tag(scene.api, scene.job.repo, start.run_id)]
    readable = {of_run[run_id] for run_id in known}
    return [run_id for run_id in (*here, *scene.before(True).unread_here) if of_run[run_id] not in readable]


def deliver(scene: Scene) -> Delivered:
    """Judge every delivered run of this head. A refused one is logged and recorded, and what it found is kept."""
    job, runs, sound, found_by, disputed = scene.job, [], True, {}, []
    for start in (item for item in job.records.starts if item.head12 == job.head[:12]):
        found = records.evidence_tag(scene.api, job.repo, start.run_id)
        if found is None:
            continue
        run = read_run(scene, start, *found)
        refused = refusal(job, run)
        if refused:
            verdict = said(run.evidence) if run else None
            sound = sound and run is not None and verdict is not None and harmless(job, run, refused)
            if run is not None and verdict is not None:
                found_by[start.run_id] = dict(verdict)
                disputed.append(_disputed(run))
            say(f"run {start.run_id} refused by check {refused[0]}: {refused[1]}")
            write_record(scene.api, job.repo, records.refused_text(start.run_id, *refused))
        elif run is not None:
            say(f"run {start.run_id} passes the 19 checks{' and is lent' if start.lent else ''}")
            runs.append(run)
    return Delivered(runs, sound, found_by, disputed, _unread(scene, runs, found_by))


def stands(got: Delivered, lent: list[Run]) -> bool:
    """Whether the runs that passed may decide. A refused run beside them needs a lent one that replaces the server, and
    then an answer that nobody can read needs a second review by its own session."""
    if not got.runs or not (got.sound or lent):
        return False
    if lent and got.unread:
        say(f"no answer can be read in run {', '.join(got.unread)}: its session has to review this head again")
        return False
    return True


def _run_state(run: Run) -> RunState:
    return {"run_id": run.run_id, "tag": run.tag, "session8": run.session8, "harness8": harness_text(run)[:8],
            "verdict": as_verdict(run.answer, run.earlier, run.held)}


def graded_earlier(runs: list[Run]) -> list[Graded]:
    """Each earlier finding a brief held, for the graders of the review script: ``resolved`` when every one of these
    runs that had to grade it says so with a citation, and something changed since."""
    found: dict[str, tuple[briefs.Earlier, list[tuple[str, str]]]] = {}
    for run in runs:
        for item in run.earlier:
            state, cited = grade_of(run.answer, item)
            found.setdefault(item.id, (item, []))[1].append((UNRESOLVED if item.id in run.held else state, cited))
    return [{"id": item.id, "severity": item.severity, "file": item.path, "line": item.line, "text": item.text,
             "state": RESOLVED if all(state == RESOLVED for state, _cited in grades) else UNRESOLVED,
             "citation": grades[0][1]} for item, grades in found.values()]


def loose_findings(got: Delivered, stand: bool) -> list[briefs.Earlier]:
    """What the runs of this head found that is in no session verdict, for the server's reviewer to grade."""
    beside = {} if stand else {**got.refused, **{run.run_id: as_verdict(run.answer, ()) for run in got.runs}}
    return [item for run_id, verdict in beside.items() for item in as_earlier(run_id, verdict)]


def write_answer(home: Path, scene: Scene, state: State, loose: list[briefs.Earlier]) -> None:
    """The files the review script reads. ``accept.json`` comes last and whole: a step stopped early accepts nothing."""
    job = scene.job
    verdict = state["session"]
    posted = {item.run_id for item in job.records.verdicts}
    if verdict and job.settings.mode != "shadow":
        if findings_of(verdict) and not all(item["run_id"] in posted for item in state["runs"]):
            (home / "no-reuse").write_text("", encoding="utf-8")
    by_session = any(item.by == "session" and item.pr == job.pr for item in job.records.blocks)
    if to_grade := [*(scene.found_before(True) if by_session else scene.before(True).findings), *loose]:
        lines = [f"- [{item.severity}] {item.path}:{item.line} {item.text}" for item in to_grade]
        write_whole(home / "earlier.txt", "\n".join([EARLIER_HEADER, *lines]) + "\n")
    write_whole(home / "state.json", json.dumps(state))
    if verdict and state["decision"] == "accept":
        write_whole(home / "accept.json", json.dumps(verdict))


def without_tests(scene: Scene, runs: list[Run]) -> bool:
    """Whether the needed tests are not proven green on this commit; said, and recorded where it decides.
    Tests that come after the merge are not asked about."""
    if not scene.tests_first:
        say("its tests run after the merge")
        return False
    reason = missing_tests(scene.material.tests.files, scene.job.repo, scene.job.head)
    if reason is None:
        return False
    (say if scene.job.settings.mode == "shadow" else note)(f"waiting for tests. {reason}")
    for run in runs if scene.job.settings.mode != "shadow" else []:
        write_record(scene.api, scene.job.repo, records.refused_text(run.run_id, ROW, reason))
    return True


def decide_reviewer(scene: Scene, runs: list[Run], verdict: Payload, waits: bool) -> str:
    """``accept``, ``sample`` or ``ladder`` for a review that stands. One that does not wait needs the tests
    where they come before the merge, unless it found a HIGH: a MEDIUM can be postponed, and then the change merges."""
    if scene.job.settings.mode == "shadow":
        without_tests(scene, runs)
        return "ladder"
    if waits:
        return "sample"
    return "ladder" if not findings_of(verdict, SEVERE) and without_tests(scene, runs) else "accept"


def carried(scene: Scene, runs: list[Run]) -> list[str]:
    """The runs whose findings the coming verdict takes over; *runs* are those that stand."""
    before = scene.before(not runs or any(run.lent for run in runs))
    here = [] if runs else [start.run_id for start in scene.job.records.starts
                            if start.head12 == scene.job.head[:12]]
    return [*before.runs, *before.unread, *here]


def name_unrun(verdict: Payload, unrun: Sequence[str]) -> Payload:
    """The verdict with one LOW for the changed tests that no server run covers: a PASS never hides them."""
    if not unrun:
        return verdict
    said = f"No server run covers {len(unrun)} changed test file(s); their owner runs them: {', '.join(unrun[:10])}"
    say(said)
    found = verdict["findings"]
    more = {"severity": "LOW", "file": unrun[0], "line": None, "description": said, "fix_proposal": None}
    return {**verdict, "findings": [*(found if isinstance(found, list) else []), more]}


def check(home: Path, scene: Scene) -> State:
    """Decide who reviews this head, and write it down."""
    job, got = scene.job, deliver(scene)
    lost, texts = undelivered(scene, got.runs), note_texts(scene, got.runs)
    owed = still_owed(lost, got.runs)
    lent = [] if any(start.lent for start in owed) else replacements(scene, got.runs, lost, texts)
    stand = stands(got, lent)
    runs, unread = got.runs if stand else [], len(scene.unposted.unread)
    sampled, waits = is_sampled(scene, with_lines(scene, runs, history(scene, runs, len(owed) + unread, texts)),
                                bool(lent)) if stand else (False, False)
    states = [_run_state(run) for run in runs]
    beside = got.disputed if lent else list(got.refused.values())
    verdict = name_unrun(worst([*(item["verdict"] for item in states), *beside]),
                         scene.material.tests.not_run) if states else None
    decision = decide_reviewer(scene, runs, verdict, waits) if verdict else "ladder"
    state: State = {"pr": job.pr, "patch12": scene.diff.patch_id[:12], "decision": decision,
                    "undelivered": len(lost) + unread,
                    "sampled": bool(verdict) and (sampled or decision != "accept"), "runs": states, "session": verdict,
                    "earlier": graded_earlier(runs), "carried": carried(scene, runs), "lent": bool(lent)}
    write_answer(home, scene, state, loose_findings(got, stand))
    who = {"accept": "the session review decides", "sample": "a server reviewer reviews too"}
    say(f"mode {job.settings.mode}: {who.get(decision, 'no session review decides')}")
    return state


def forget(home: Path, names: Iterable[str] = ("accept.json", "no-reuse", "earlier.txt", "state.json")) -> None:
    """A checker that stopped half-way leaves no answer behind."""
    for name in names:
        if (home / name).exists():
            (home / name).unlink()


def main(argv: list[str]) -> int:
    home, api = Path(argv[0]), records.gh_api()
    try:
        check(home, read_scene(home, api, os.environ, time.time()))
    except Exception as error:  # any failure leaves the review to the server, and is said
        forget(home)
        why = f"no brief for #{os.environ['PR_NUMBER']}" if isinstance(error, briefs.BriefError) \
            else f"checker crashed: {type(error).__name__}"
        reason = f"{why}: {error}"
        say(f"{reason}; the server reviews as without it")
        write_record(api, os.environ["GITHUB_REPOSITORY"],
                     records.refused_text(os.environ.get("GITHUB_RUN_ID") or os.environ["PR_NUMBER"], 0, reason))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
