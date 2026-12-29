"""Whether a server reviewer repeats a session review, and when a lent one takes its place (docs/session-review.md).

Used by ``session_review_check.py``. Python 3.8 and the standard library only.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace

import session_review_records as records
from session_review_answer import RESOLVED, SEVERE, answered
from session_review_check_log import rows
from session_review_check_repo import WEEK, Run
from session_review_draw import History, decide, forced_reasons, known_texts
from session_review_policy import server_only
from session_review_scene import Scene, note, say, write_record
from session_review_standing import CLEAN, results
from session_review_unposted import unchanged


def undelivered(scene: Scene, runs: list[Run]) -> list[records.Start]:
    """Starts of this patch, or of the sessions of these runs and this branch, whose result never came. Beside a lent
    run, every lent start of the branch counts: a small change does not bury what an earlier lender left unsaid.

    An abandon because the agent type was not loaded costs nothing: no reviewer ran. An audit excuses a start only when
    it found nothing hidden: ``missing`` is also what a finding that was held back is recorded as.
    """
    sessions = {run.session8 for run in (runs if scene.job.settings.lent else runs[:1])}
    beside_lent = any(run.lent for run in runs)
    known, patch = scene.job.records, scene.diff.patch_id[:12]
    branch = records.branch8(scene.job.branch)
    excused = {item.run_id for item in known.ends if item.reason}
    excused |= {item.run_id for item in known.verdicts}
    excused |= {run_id for run_id, audit in results(known.audits).items() if audit.result == CLEAN}
    mine = [start for start in known.starts if start.run_id not in excused and (
        start.patch12 == patch or (start.branch8 == branch and (
            start.session8 in sessions or (beside_lent and start.lent))))]
    return [start for start in mine if records.read_evidence(scene.api, scene.job.repo, start.run_id) is None]


def still_owed(lost: list[records.Start], runs: list[Run]) -> list[records.Start]:
    """The starts without an answer that no review here makes good. A lent one asks for two reviews that stand, by two
    sessions: else a lender could keep what its reviewer found to itself, until another one says PASS."""
    lenders = {start.session8 for start in lost if start.lent}
    if not lenders or len({run.session8 for run in runs}) > 1:
        return [start for start in lost if not start.lent]
    if runs:
        say(f"session {', '.join(sorted(lenders))} prepared a lent review and sent no answer: until one is there, a "
            "review by one more session has to stand beside this one")
    return lost


def harness_text(run: Run) -> str:
    return str(run.evidence.get("system_prompt_rest_sha256"))


def resolved_by(runs: Iterable[Run]) -> set[str]:
    """The ids of the earlier findings that one of these runs calls repaired."""
    return {str(item.get("id")) for run in runs for item in answered(run.answer, "earlier")
            if str(item.get("state")).strip().lower() == RESOLVED}


@dataclass(frozen=True)
class Texts:
    """The harness texts that count, as 8 hex. An owner's review is judged as it was before reviews were lent: by the
    texts of the verdicts, those of a lent run only when a server reviewer compared it."""

    own: frozenset[str]
    lent: frozenset[str] = frozenset()

    def know(self, run: Run) -> bool:
        return harness_text(run)[:8] in (self.lent if run.lent else self.own)


def reviews_of(verdicts: Iterable[records.Verdict], session8: str) -> int:
    """How many reviews of a session decided. By run: the comparison after a merge is a second record of one review."""
    return len({item.run_id for item in verdicts if item.session8 == session8})


def history(scene: Scene, runs: list[Run], lost: int, texts: Texts) -> History:
    """What the records say about the sessions of these runs; a text that ``known_harness_texts`` names counts too."""
    job, ids, read = scene.job, {run.run_id for run in runs}, scene.job.settings.known_harness_texts
    sessions = {run.session8 for run in runs}
    past = [item for item in job.records.verdicts if item.run_id not in ids]
    of_session = [item for item in past if item.session8 in sessions]
    kinds = {str(kind) for run in runs for kind in rows(run.evidence, "unknown_types")}
    severe = {item.id for run in runs for item in run.earlier if item.severity in SEVERE}
    return History(
        session_reviews=min(reviews_of(of_session, session) for session in sessions),
        recent_miss=any(item.agree == "miss" and item.at > job.now - WEEK for item in of_session),
        known_harness_text=all(harness_text(run) in read or texts.know(run) for run in runs),
        unknown_attachment_kinds=tuple(sorted(kinds)), undelivered=lost,
        resolved_high=bool(severe & resolved_by(runs)))


def with_lines(scene: Scene, runs: list[Run], facts: History) -> History:
    """The same facts, with the earlier MEDIUM findings called repaired whose line the change still adds."""
    added = {line for run in runs for line in run.added_lines}
    before = scene.before(any(run.lent for run in runs))
    return replace(facts, same_line=unchanged(scene.api, scene.job.repo, before, resolved_by(runs), added))


def note_texts(scene: Scene, runs: list[Run]) -> Texts:
    """The harness texts that count now. A lent run whose text does not count by the records alone puts it on record: a
    run of another session, on any pull request, can then confirm it."""
    known, ours = scene.job.records, {run.run_id for run in runs}
    lent = {start.run_id for start in known.starts if start.lent}
    own = frozenset(item.harness8 for item in known.verdicts if item.run_id not in ours and (
        item.agree != "-" or item.run_id not in lent))
    lent_runs = [run for run in runs if run.lent]
    if not lent_runs:
        return Texts(own)
    before, noted = known_texts(known), {item.run_id for item in known.texts}
    for run in lent_runs:
        text = harness_text(run)
        if text not in scene.job.settings.known_harness_texts and text[:8] not in before and run.run_id not in noted:
            write_record(scene.api, scene.job.repo, records.text_text(run.run_id, run.session8, text[:8]))
    return Texts(own, known_texts(known, [(run.session8, harness_text(run)[:8]) for run in runs]))


def replacements(scene: Scene, runs: list[Run], lost: list[records.Start], texts: Texts) -> list[Run]:
    """The lent runs that take a server reviewer's place: those with no reason of their own to be repeated.

    Another session's miss, lost run or resolved HIGH is what a lent run is there to answer for. Its own is not.
    """
    found = []
    for run in (item for item in runs if item.lent):
        own = history(scene, [run], sum(start.session8 == run.session8 for start in lost), texts)
        doubts = forced_reasons(replace(own, resolved_high=False), scene.job.settings.new_session_samples)
        if doubts:
            note(f"lent run {run.run_id} replaces no server reviewer, another session has to lend: {'; '.join(doubts)}")
        else:
            found.append(run)
    return found


def is_sampled(scene: Scene, facts: History, lent: bool) -> tuple[bool, bool]:
    """Whether a server reviewer repeats this review, and whether the verdict waits for that.

    The draw is stored either way, before any reviewer starts. A review that only the draw picked does not wait: its
    record says ``sampled=1 agree=-`` until the later comparison. A lent run that replaces the server never waits, and
    is repeated later wherever a rule had asked for the server.
    """
    job, patch12 = scene.job, scene.diff.patch_id[:12]

    def store(sampled: bool) -> None:
        write_record(scene.api, job.repo, records.draw_text(job.pr, patch12, sampled))

    drawn = decide(job.records.draws, job.pr, patch12, job.settings.sample_percent, store)
    reasons = forced_reasons(facts, job.settings.new_session_samples)
    if any(server_only(change.path, job.settings) for change in scene.diff.changes):
        reasons.append("it covers a server-only path")
    waits = not lent and (bool(reasons) or (drawn and job.settings.sample_waits))
    if drawn or reasons:
        said = "; ".join([*(["drawn"] if drawn else []), *reasons])
        say(f"sampled: {said}{'' if waits else '; a comparison is owed, the verdict does not wait'}")
    return drawn or bool(reasons), waits
