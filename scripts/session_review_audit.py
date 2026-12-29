#!/usr/bin/env python3
"""Compare every session review with the harness's own log on this machine, and record what was found.

    python3 scripts/session_review_audit.py run [--dry-run]     one pass: judge, record, delete old evidence, tell
                                                                the room (docs/session-review.md, "The room")
    python3 scripts/session_review_audit.py install [--check | --replace]
                                                                write and load the launchd job, one pass in 15 minutes

Run it from the long-lived checkout, never from a session's worktree: a session must not choose the code that judges it.
While ``review.session.mode`` is off on the default branch a pass reads that and nothing else. docs/session-review.md
lists the results and what they cost. One machine runs this job. An accepted review whose session never ran here has no
second source on this machine, so it is recorded as missing, whoever called it clean.

Exit codes: 0 done or off; 1 the pass, a run or a room post failed (named on stderr); 75 another pass is still running.
"""

from __future__ import annotations

import argparse
import fcntl
import functools
import plistlib
import shutil
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = next((folder for folder in HERE.parents if (folder / ".git").exists()), HERE.parent)
sys.path.insert(0, str(HERE))

import launchd_backstop  # noqa: E402
import launchd_jobs  # noqa: E402
import session_review_alarm as alarm  # noqa: E402
import session_review_audit_state as states  # noqa: E402
import session_review_late_pass as second_look  # noqa: E402
from session_review_audit_clock import CLOCK_SECONDS, check_budget_and_clock, with_clock  # noqa: E402
from session_review_audit_judge import Case, Judgement, judge_delivered  # noqa: E402
from session_review_audit_logs import Here, LogUnreadable, ReviewerLog, look, reviewers  # noqa: E402
from session_review_audit_pass import INTERVAL_SECONDS, JOB, Pass, read_known, say  # noqa: E402
from session_review_audit_state import RunState  # noqa: E402
from session_review_audit_undelivered import judge_undelivered  # noqa: E402
from session_review_audit_versions import Versions, live_tags, main_text  # noqa: E402
from session_review_policy import load_settings  # noqa: E402
from session_review_records import (  # noqa: E402
    PREFIX,
    Api,
    ApiError,
    Audit,
    Start,
    audit_text,
    evidence_tag,
    gh_api,
    post_status,
)
from session_review_standing import CLEAN, DAY, MISSING, TAMPERED, results  # noqa: E402
from session_review_worktree import repo_name  # noqa: E402

DONE, FAILED, BUSY = 0, 1, 75
WEEK = 7 * DAY
#: UNVALIDATED: judgements. Passes must agree so that one bad read of a busy disk accuses nobody.
PASSES = {CLEAN: 1, TAMPERED: 2, MISSING: 4}
UNSENT_PASSES = 8  # a found HIGH never sent: two hours of this machine being awake, on top of the day
#: Two looks nearer to each other than this are one: a pass started by hand right after another agrees with nothing.
APART_SECONDS = INTERVAL_SECONDS / 2
#: A log that is gone may come back, so a missing run is compared again, but not in every pass.
AGAIN_SECONDS = 6 * 3600.0


def _foreign(one: Pass, start: Start, kept: RunState) -> bool:
    """Whether a ``clean`` on record is not this job's: only this job has read the logs."""
    recorded = Counter(item.result for item in one.known.audits if item.run_id == start.run_id)
    return recorded[CLEAN] > kept.wrote.count(CLEAN)


def _called_clean(one: Pass, start: Start) -> bool:
    last = results(one.known.audits).get(start.run_id)
    return last is not None and last.result == CLEAN


def _first_seen(one: Pass, start: Start) -> RunState:
    """A run without a state. The audits from before this state began were this job's, as far as it can know; GitHub's
    clock may be a little ahead."""
    until = one.state.began + CLOCK_SECONDS
    earlier = [item.result for item in one.known.audits if item.run_id == start.run_id and item.at <= until]
    posted = TAMPERED if TAMPERED in earlier else earlier[-1] if earlier else ""
    return RunState(wrote=earlier, posted=posted)


def _cleared(one: Pass, start: Start, kept: RunState, here: Here) -> bool:
    """This job judged the run clean and deleted its tag. After a lost state only a log that is still here says so."""
    return CLEAN in kept.wrote and (kept.tag_deleted or (one.now - start.at > DAY and bool(here.logs)))


def judge(one: Pass, start: Start, kept: RunState, here: Here, versions: Versions) -> Judgement:
    """The run as it stands now."""
    known, run_id = one.known, start.run_id
    instead = tuple(item for item in known.verdicts if item.run_id != run_id and item.patch12 == start.patch12
                    and item.session8 == start.session8)
    tag_id, tag = (evidence_tag(one.api, one.repo, run_id) if run_id in one.tags else None) or ("", None)
    case = Case(start, here, tag, one.now, tuple(item for item in known.verdicts if item.run_id == run_id),
                next((item for item in known.ends if item.run_id == run_id), None),
                any(item.run_id == run_id for item in known.refusals), _cleared(one, start, kept, here),
                instead, tag_id)
    return judge_undelivered(case) if tag is None else judge_delivered(case, versions.rebuild)


def _key(one: Pass, start: Start) -> str:
    """What a judgement rests on: evidence made again, another verdict or an end that came later is judged again."""
    verdicts = sorted({f"{item.high}/{item.medium}" for item in one.known.verdicts if item.run_id == start.run_id})
    ended = any(item.run_id == start.run_id for item in one.known.ends)
    return f"{one.tags.get(start.run_id, '-')} {','.join(verdicts) or '-'} {int(ended)}"


def _needed(one: Pass, start: Start, found: Judgement) -> int:
    told = {item.run_id for item in one.known.ends} | {item.run_id for item in one.known.verdicts} | set(one.tags)
    unsent = start.run_id not in told and (found.held or found.result == TAMPERED)
    return UNSENT_PASSES if unsent else PASSES.get(found.result, 1)


def _clean(kept: RunState) -> bool:
    """Recorded clean, and nothing seen since says otherwise: a doubt waits for the passes that confirm it."""
    return kept.posted == kept.result == CLEAN


def _settled(one: Pass, start: Start, kept: RunState) -> bool:
    """A tampered run stays so, a clean one until its evidence, verdict or end changes. A missing log may come back, so
    it is compared again now and then, but not once this job deleted the evidence for its age: nothing is left to
    compare. Neither is a review of another machine that decided nothing."""
    if kept.posted == TAMPERED:
        return True
    same = kept.key == _key(one, start)
    if _clean(kept):
        return same
    aged = kept.posted == MISSING and kept.tag_deleted and start.run_id not in one.tags
    waits = same and kept.posted == kept.result and (kept.result == MISSING or not kept.seen)
    return (aged or (waits and one.now - kept.looked < AGAIN_SECONDS)) and not _called_clean(one, start)


def record(one: Pass, run_id: str, kept: RunState, why: str) -> None:
    """Write the result on GitHub. The state goes first: a pass stopped in between must not accuse itself later."""
    say(f"run {run_id}: {kept.result} ({why}){', not recorded: dry run' if one.dry else ''}")
    if one.dry:
        return
    kept.wrote.append(kept.result)  # also for a post repeated because its answer was lost: it may be on record
    one.save()
    post_status(one.api, one.repo, one.anchor, audit_text(run_id, kept.result))
    kept.posted = kept.result
    one.known = replace(one.known, audits=(*one.known.audits, Audit(run_id, kept.result, one.now)))
    one.save()


def _all_read(one: Pass, start: Start) -> None:
    """Refuse a ``clean`` while a reviewer's log that may be of this run cannot be read: what it says is not known."""
    unread = [name for name, changed in one.unread.items() if changed >= start.at - INTERVAL_SECONDS]
    if unread:
        raise LogUnreadable(f"not clean while {len(unread)} reviewer's log(s) of this machine cannot be read")


def _judged(one: Pass, start: Start, kept: RunState, here: Here, versions: Versions) -> tuple[Judgement, int]:
    """The judgement, and how many passes must agree on it. A ``clean`` that someone else wrote is judged like any
    other; it accuses only where the log here holds a finding that nobody got."""
    foreign, accepted = _foreign(one, start, kept), any(item.run_id == start.run_id for item in one.known.verdicts)
    if not kept.seen:
        if foreign:
            return Judgement(MISSING, "someone else recorded it as clean, and its session never ran here"), 1
        if not accepted:
            return Judgement("", "its session never ran here, and it decided nothing"), 1
    found = judge(one, start, kept, here, versions)
    if not kept.seen and found.result == MISSING:
        found = replace(found, why="its session never ran on the machine of the audit, so no log can confirm it")
    if foreign and found.held:
        return Judgement(TAMPERED, f"someone else recorded this review as clean, and {found.why}"), PASSES[TAMPERED]
    if foreign and found.result in ("", MISSING):
        return Judgement(MISSING, f"someone else recorded it as clean, and it is not: {found.why}"), 1
    return found, _needed(one, start, found)


def _count(one: Pass, kept: RunState, found: Judgement, key: str) -> None:
    """Remember the judgement, and how many passes in a row agreed on it."""
    if (found.result, key) != (kept.result, kept.key):
        kept.result, kept.key, kept.passes, kept.looked = found.result, key, 1, one.now
    elif one.now - kept.looked >= APART_SECONDS:
        kept.passes, kept.looked = kept.passes + 1, one.now


def audit_run(one: Pass, start: Start, versions: Versions, others: Callable[[], tuple[ReviewerLog, ...]]) -> None:
    """Judge one run, and record the result once enough passes agree on it."""
    kept = one.state.runs.get(start.run_id) or _first_seen(one, start)
    if _settled(one, start, kept):
        return
    here = look(start.run_id, start.session8, others())
    kept.seen = kept.seen or here.present or bool(here.logs)
    one.state.runs[start.run_id] = kept
    found, needed = _judged(one, start, kept, here, versions)
    if found.result == CLEAN:
        _all_read(one, start)
    _count(one, kept, found, _key(one, start))
    hidden = found.result != CLEAN and _called_clean(one, start)  # someone called it clean after us
    if found.result and kept.passes >= needed and (hidden or kept.posted != found.result):
        record(one, start.run_id, kept, found.why)
    elif found.result != kept.posted:
        say(f"run {start.run_id}: {found.result or 'not judged yet'} ({found.why}), seen {kept.passes} time(s)")


def _forget_old(one: Pass) -> None:
    """Drop the runs older than every start that was read. A start that is only absent from this reading keeps its
    state: without it, this job's own records would look like someone else's later."""
    begun = [int(start.run_id) for start in one.known.starts]
    one.state.runs = {run: kept for run, kept in one.state.runs.items() if begun and int(run) >= min(begun)}


def audit_all(one: Pass) -> None:
    """Every run of the window. What fails for one run is named, and the others are still judged."""
    versions = one.versions(one.api, one.repo)
    open_runs = [start.at for start in one.known.starts
                 if not (kept := one.state.runs.get(start.run_id)) or not _settled(one, start, kept)]
    since = min(open_runs, default=one.now) - INTERVAL_SECONDS
    others = functools.cache(lambda: reviewers(since, one.unread))  # read once a pass, and only when a run needs it
    try:
        for start in one.known.starts:
            try:
                audit_run(one, start, versions, others)
            except Exception as error:  # noqa: BLE001 -- evidence made to break the audit must not stop it
                one.trouble.append(f"run {start.run_id}: {type(error).__name__}: {error}")
                one.failed.add(start.run_id)
    finally:
        versions.close()
    one.trouble += sorted(one.unread)
    _forget_old(one)


def _compared(one: Pass, start: Start, kept: RunState) -> bool:
    """Whether the evidence, as it is now, has its result: nothing waits for another pass, and this one did not fail."""
    if kept.posted == TAMPERED:
        return True
    return start.run_id not in one.failed and kept.key == _key(one, start) and kept.result in ("", kept.posted)


def _spent(one: Pass, run_id: str, start: Start | None, kept: RunState) -> bool:
    """Whether nothing needs this evidence any more: its start is older than all that GitHub itself still lists, or its
    comparison ended, and it is 8 days old, or a day when it is clean and the review job has read it."""
    if start is None:
        oldest = min(int(item.run_id) for item in one.known.starts)
        return one.state.read_whole == one.now and int(run_id) < oldest
    age, read = one.now - start.at, any(item.run_id == run_id for item in one.known.verdicts)
    return _compared(one, start, kept) and (age > WEEK + DAY or (age > DAY and read and _clean(kept)))


def delete_old_evidence(one: Pass) -> None:
    """Delete every tag that is spent."""
    starts = {start.run_id: start for start in one.known.starts}
    for run_id in one.tags if starts and not one.dry else ():
        kept = one.state.runs.get(run_id) or RunState()
        if _spent(one, run_id, starts.get(run_id), kept):
            try:
                one.api("DELETE", f"repos/{one.repo}/git/refs/tags/{PREFIX}/{run_id}", None)
                kept.tag_deleted = True
                kept.key = f"- {kept.key.partition(' ')[2]}"  # the same judgement, without the tag
            except ApiError as error:
                one.trouble.append(f"the evidence of run {run_id} was not deleted: {error}")


def one_pass(one: Pass) -> None:
    """One whole pass; nothing but the setting is read while session reviews are off."""
    check_budget_and_clock(one.api)
    if load_settings(main_text(one.api, one.repo, ".hstack.yaml"), "main's .hstack.yaml").mode == "off":
        say("review.session.mode is off: nothing to compare")
        return
    first = one.state.read_whole == 0.0
    one.known = read_known(one)
    one.read = True
    if first and any(item.at <= one.state.began for item in one.known.audits):
        say("the state of the earlier passes is gone: every review is judged again from its log")
    one.tags = live_tags(one.api, one.repo)
    audit_all(one)
    delete_old_evidence(one)
    second_look.step(one)
    if not one.trouble:
        counted = Counter(kept.result or "not judged yet" for kept in one.state.runs.values())
        results_now = ", ".join(f"{counted[name]} {name}" for name in sorted(counted))
        say(f"OK: {len(one.known.starts)} start(s): {results_now or 'nothing to judge'}")


def run(one: Pass, connect: Callable[[], Api] | None = None,
        room: Callable[[], alarm.Room | None] = alarm.no_room) -> int:
    """One pass and its state, and what the room is told of it; the exit code. A pass that cannot keep its state records
    nothing: a later one would take this one's records for someone else's."""
    worked = False
    try:
        one.save()
        one.api = connect() if connect else one.api
        one_pass(one)
        one.save()
        worked = True
    except Exception as error:  # noqa: BLE001 -- named below, and the next pass tries again
        one.trouble.append(f"the pass stopped: {type(error).__name__}: {error}")
    try:
        one.trouble += alarm.after_pass(one, worked, room)
    except Exception as error:  # noqa: BLE001 -- named below; what was not told is told by the next pass
        one.trouble.append(f"the room was not told: {type(error).__name__}: {error}")
    for line in one.trouble:
        print(f"session-review-audit FAILED: {line}", file=sys.stderr, flush=True)
    return FAILED if one.trouble else DONE


def _program() -> Path:
    return ROOT / "scripts" / Path(__file__).name


def _refuse_another(label: str) -> None:
    """Refuse to take the place of a job that another checkout installed: a session's own clone would then supply the
    code that judges the sessions. A program that is gone holds no place."""
    try:
        plist = plistlib.loads(Path.home().joinpath("Library", "LaunchAgents", f"{label}.plist").read_bytes())
        program = Path(plist["ProgramArguments"][1])
    except FileNotFoundError:
        return
    except (plistlib.InvalidFileException, KeyError, IndexError, TypeError) as error:
        say(f"the installed job {label} cannot be read ({type(error).__name__}) and is written anew")
        return
    if program != _program() and program.exists():
        raise launchd_backstop.BackstopError(f"the job {label} runs {program}, and this checkout would make it run "
                                             f"{_program()}: nothing was changed. If that is meant, add --replace")


def install(repo: str, runner: launchd_backstop.Runner, *, check: bool, replace_other: bool = False) -> int:
    """Write and load the launchd job; its PATH starts with ``.safety-hooks/gh-only``, so each GitHub call is recorded,
    and holds the ``hstack`` that posts to the room. A linked worktree is refused: it is deleted, and it belongs to a
    session."""
    if not (ROOT / ".git").is_dir():
        raise launchd_backstop.BackstopError(f"{ROOT} is not a main checkout: install from the long-lived one")
    name = repo.replace("/", ".")
    label = launchd_jobs.label(launchd_jobs.find(JOB), owner_and_repo=name)
    if not check and not replace_other:
        _refuse_another(label)
    plist = launchd_backstop.plist_bytes(JOB, str(_program()), Path.home(), sys.executable, shutil.which("gh"),
                                         shutil.which("hstack"), owner_and_repo=name)
    return launchd_backstop.install(label, plist, Path.home(), runner, check=check)


def _connect(repo: str) -> Api:
    launchd_backstop.pin_account(repo, "", "audit the session reviews", launchd_backstop.run_gh)
    return with_clock(gh_api())


def _room() -> alarm.Room | None:
    """The room of this checkout's board, whose package is in ``scripts`` and not beside this file's own modules."""
    sys.path.append(str(ROOT / "scripts"))
    return alarm.room()


def _locked_run(repo: str, dry: bool) -> int:
    path, now = states.path_of(repo), time.time()
    if dry:
        return run(Pass(gh_api(), repo, now, states.load(path, now, dry), dry), lambda: _connect(repo), _room)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say("another pass is still running")
            return BUSY
        return run(Pass(gh_api(), repo, now, states.load(path, now), dry), lambda: _connect(repo), _room)


def main(argv: list[str] | None = None, runner: launchd_backstop.Runner = launchd_backstop.run_gh) -> int:
    """The command line."""
    parser = argparse.ArgumentParser(description="Compare every session review with the harness's own log")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="one pass").add_argument("--dry-run", action="store_true",
                                                             help="read and print; write and post nothing")
    job = commands.add_parser("install", help="write and load the launchd job").add_mutually_exclusive_group()
    job.add_argument("--check", action="store_true", help="exit 1 unless the installed job is current")
    job.add_argument("--replace", action="store_true", help="take the place of another checkout's job")
    args = parser.parse_args(argv)
    try:
        repo = repo_name(ROOT)
        if args.command == "install":
            return install(repo, runner, check=args.check, replace_other=args.replace)
        return _locked_run(repo, args.dry_run)
    except (launchd_backstop.BackstopError, launchd_jobs.JobError, ValueError, RuntimeError) as error:
        print(f"session-review-audit FAILED: {error}", file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
