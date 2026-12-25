#!/usr/bin/env python3
"""Keep ONE rolling issue that names every job red on ``main``, and close it when they are green again.

WHY (22 Dec 2026): the alert this replaces filed one issue per red run. One missing import (#7098) made each later merge
file the same line again, and none closed itself. The issue holds one section per red job, ended by a green.

Called by ``.github/workflows/main-red-issue.yml`` with ONE completed run:

* A run on ``main`` decides, for the jobs declared with its workflow. A red one gets a section naming, for each
  failure, the first run of ``main`` that shows it and the merges landed since the run before; a green one ends its
  section. A green run of a complete suite (no ``shards`` selection) ends every section of that kind: a renamed shard
  cannot stay red. A red of named files ends by file (``main_red_files.py``); a job judged no more, with a comment.
* A red run of a MERGED pull request's head is an early sign, for the test shards ``main`` itself runs rarely. A
  failure ``main`` already shows only refreshes the section's "still red" line; one ``main`` cleared in a commit the
  branch does not hold is old; anything else is new and named under that pull request.

A green ends a red only when its commit CONTAINS the red's commits (GitHub's compare), so a late green of an older
commit closes nothing. An unreadable run, job list, comparison or issue exits 2 and changes nothing. An
unreadable log of the run's own job exits 3 once the issue names that job red: a re-run then names its failures.

What notifies: opening the issue, a comment for a new failure or a cleared job, and a comment on the pull request that
is the only merge a new red can come from (operator decision 2026-11-03 on hstack#3856: "a red result is posted on the
merged PR"). Comments go out before the record is saved: a crash between the two repeats one, never loses it.

Usage: main_red_issue.py --repo OWNER/NAME --run-id ID --branch BRANCH --judged PREFIX=WORKFLOW [--judged ...]
       [--timezone ZONE] [--dry-run]
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_alert_labels  # noqa: E402
from main_red_evidence import DECISIVE, RED, TARGETED_MARK, UNREADABLE, Found, Job, Reader, Run, Span  # noqa: E402
from main_red_files import settle_named_files  # noqa: E402
from main_red_state import (  # noqa: E402
    KEPT_FAILURES,
    LABEL,
    TITLE,
    Cleared,
    Entry,
    Failure,
    Ledger,
    Texts,
    Where,
    digest_of,
    key_of,
    load,
)
from pytest_freshness_gh import GhRunner, WatchdogInputError, default_gh  # noqa: E402


def say(text: str) -> None:
    print(f"main-red-issue: {text}")


@dataclass
class Tick:
    """One completed run applied to the ledger: what is new, what cleared."""

    reader: Reader
    workflows: Mapping[str, str]
    branch: str
    ledger: Ledger
    news: dict[str, list[Failure]] = field(default_factory=dict)
    cleared: list[Cleared] = field(default_factory=list)
    retired: list[str] = field(default_factory=list)
    _runs: dict[str, list[Run]] = field(default_factory=dict)
    _jobs: dict[int, list[Job]] = field(default_factory=dict)
    _spans: dict[tuple[str, str], Span] = field(default_factory=dict)

    def jobs(self, run: Run) -> list[Job]:
        if run.run_id not in self._jobs:
            self._jobs[run.run_id] = self.reader.jobs(run.run_id)
        return self._jobs[run.run_id]

    def span(self, base: str, head: str) -> Span:
        if (base, head) not in self._spans:
            self._spans[base, head] = self.reader.span(base, head)
        return self._spans[base, head]

    def prefix(self, job: str) -> str:
        return next(prefix for prefix in self.workflows if job.startswith(prefix))

    def decided(self, job: str, at: Run) -> Iterator[tuple[Run, Job]]:
        """main's runs that judged ``job``, newest first, as far back as one listing page. A complete run of the same
        kind without it ends the walk (the shards were split anew), unless it is newer than ``at``, the run asked
        about. When it is green it counts as a green of the job: every test ran in it, under another name."""
        prefix = self.prefix(job)
        workflow = self.workflows[prefix]
        if workflow not in self._runs:
            self._runs[workflow] = self.reader.main_runs(workflow, self.branch)
        for run in self._runs[workflow]:
            kin = [seen for seen in self.jobs(run) if seen.name.startswith(prefix)]
            match = next((seen for seen in kin if seen.name == job), None)
            if match:
                yield run, match
            elif kin and TARGETED_MARK not in run.title and run.conclusion in DECISIVE:
                if run.conclusion == "success":
                    yield run, Job(0, job, "success", "")
                if run.order <= at.order:
                    return

    def settles(self, green: Run, sha: str, at: str) -> bool:
        """Whether a green run of ``green`` says the red of commit ``sha``, seen by a run of ``at``, is over."""
        status = self.span(sha, green.sha).status
        return status == "ahead" or (status == "identical" and green.at >= at)

    def where(self, run: Run, after: str) -> Where:
        return Where(run.sha, run.url, run.at, self.span(after, run.sha).prs if after else (), after)

    # A run on main -------------------------------------------------------------------------------------------------

    def on_main(self, run: Run) -> None:
        jobs = [job for job in self.jobs(run) if self.workflows[self.prefix(job.name)] == run.workflow]
        if not jobs:
            say(f"run {run.run_id} finished none of the jobs judged in {run.workflow}; nothing to decide")
        for job in jobs:
            if job.conclusion in RED:
                self.red_on_main(run, job, self.reader.failures(job))
            else:
                self.green_on_main(run, job.name)
        if run.conclusion == "success" and TARGETED_MARK not in run.title:
            proven = {self.prefix(job.name) for job in jobs}
            for name in [name for name in self.ledger.entries if self.prefix(name) in proven]:
                self.green_on_main(run, name)
        settle_named_files(self, run, jobs)

    def green_on_main(self, run: Run, job: str) -> None:
        entry = self.ledger.entries.get(job)
        if entry is None:
            return
        if not all(self.settles(run, sha, entry.newest.at) for sha in sorted(entry.shas)):
            say(f"{job}: run {run.run_id} is green on {run.sha[:9]}, which does not contain every red commit; kept")
            return
        done = Cleared(job, (*(failure.key for failure in entry.failures), *entry.counted), run.sha, run.url, run.at)
        del self.ledger.entries[job]
        self.ledger.remember(done)
        self.cleared.append(done)

    def red_on_main(self, run: Run, job: Job, found: Found) -> None:
        entry = self.ledger.entries.get(job.name)
        if entry is None:
            self.open_entry(run, job, found)
            return
        moved = self.span(entry.newest.sha, run.sha)
        if not moved.contains:
            self.older_red(entry, run, self.trace(run, job, found) or [])
            return
        entry.name_unread(found.texts, lambda sha: self.span(sha, run.sha).contains)
        here = Where(run.sha, run.url, run.at)
        counting = entry.more > 0
        if found.precise:
            self.drop_fixed(entry, run, found)
        if found.precise and counting:
            self.name_counted(entry, run, job, found)
        else:
            self.add(entry, found, self.where(run, entry.newest.sha))
        entry.newest = entry.still = here
        if entry.counted_at and self.span(entry.counted_at, run.sha).contains:
            entry.counted_at = ""  # this run's own commit, now the newest, holds it

    def name_counted(self, entry: Entry, run: Run, job: Job, found: Found) -> None:
        """Name the failures the section lacks, as far as they fit, each under the first run that shows it. One that was
        neither named nor counted is new: it is told, and takes a free place first. The others stay quiet, and so does
        every one while the section does not know all it counted."""
        named = {failure.key for failure in entry.failures}
        fresh = [text for text in found.texts if key_of(text) not in named]
        old = [text for text in fresh if not entry.complete or digest_of(key_of(text)) in entry.counted]
        new = [text for text in fresh if text not in old]
        room = entry.room
        traced = self.trace(run, job, replace(found, texts=(*new, *old[:max(0, room - len(new))])))
        if traced is None:
            return
        lost = not entry.complete and not all(self.span(sha, run.sha).contains for sha in sorted(entry.brought))
        entry.failures += traced[:room]
        placed = {digest_of(failure.key) for failure in traced[:room]}
        digests = [*entry.counted, *(digest_of(key_of(text)) for text in fresh)]
        entry.count((digest for digest in digests if digest not in placed), entry.more - len(placed) if lost else None)
        if new:
            self.news.setdefault(entry.job, []).extend(traced[:len(new)])

    def drop_fixed(self, entry: Entry, run: Run, found: Found) -> None:
        """Take out the failures this newer run of main no longer shows, and remember that they ended here. The ones
        only counted have no commit of their own: they go once the run holds the newest commit that showed
        the red and the latest that brought one of them."""
        keys = {key_of(text) for text in found.texts}
        gone = [failure for failure in entry.failures
                if failure.key not in keys and self.span(failure.first.sha, run.sha).contains]
        entry.failures = [failure for failure in entry.failures if failure not in gone]
        ended = [failure.key for failure in gone if failure.text != UNREADABLE]
        if entry.counted and all(self.span(sha, run.sha).contains for sha in sorted(entry.brought)):
            shown = {digest_of(key) for key in keys}
            over = [digest for digest in entry.counted if digest not in shown]
            entry.more -= len(over)
            entry.counted = tuple(digest for digest in entry.counted if digest in shown)
            ended += over
        if ended:
            self.ledger.remember(Cleared(entry.job, tuple(ended), run.sha, run.url, run.at, whole=False))

    def older_red(self, entry: Entry, run: Run, traced: Sequence[Failure]) -> None:
        """A run of an older commit than the newest red: a failure can be older than thought. It brings one the
        section lacks only while the newest red is a branch's: a newer run of main already said that one is gone."""
        first = {failure.key: failure.first for failure in traced}
        entry.failures = [replace(failure, first=first[failure.key]) if failure.key in first
                          and failure.text != UNREADABLE  # an unread line stands for its own run
                          and self.span(run.sha, failure.first.sha).status == "ahead" else failure
                          for failure in entry.failures]
        if entry.newest.prs:
            entry.name_unread([failure.text for failure in traced], lambda sha: self.span(sha, run.sha).contains)
            for failure in traced:
                self.add(entry, Found((failure.text,), precise=True), failure.first)

    def open_entry(self, run: Run, job: Job, found: Found) -> None:
        failures = self.trace(run, job, found)
        if failures is None:
            say(f"{job.name}: red in run {run.run_id}, and a green run on a later commit already ended it")
            return
        newest = Where(run.sha, run.url, run.at)
        entry = self.ledger.open(Entry(job.name, failures[:KEPT_FAILURES], newest, newest))
        entry.count(digest_of(failure.key) for failure in failures[KEPT_FAILURES:])
        self.news.setdefault(job.name, []).extend(failures)

    def trace(self, run: Run, job: Job, found: Found) -> list[Failure] | None:
        """Each failure of ``run`` with the first run of main that shows it; ``None`` when a green already ended it."""
        chain, after = [(run, job)], ""
        for other, seen in self.decided(job.name, run):
            if other.run_id == run.run_id:
                continue
            if seen.conclusion not in RED:
                if self.settles(other, run.sha, run.at):
                    return None
                if other.order < run.order:
                    after = other.sha
                    break
            elif other.order < run.order:
                chain.append((other, seen))
        first: dict[str, Where] = {}
        for shown_by, seen in reversed(chain):
            shown = found if shown_by is run else self.reader.failures(seen)
            missing = {key_of(text) for text in found.texts} - first.keys()
            if not missing:
                break
            if shown is found or shown.texts != (UNREADABLE,):
                hits = missing & {key_of(text) for text in shown.texts}
                first.update(dict.fromkeys(hits, self.where(shown_by, after)) if hits else {})
                after = shown_by.sha
        return [Failure(text, first[key_of(text)]) for text in found.texts]

    # A merged pull request's run ------------------------------------------------------------------------------------

    def on_pull_request(self, run: Run) -> None:
        red = [job for job in self.jobs(run) if job.conclusion in RED]
        merged = self.reader.merged_pr(run.sha) if red else None
        if merged is None:
            say(f"run {run.run_id}: no judged job is red, or {run.sha[:9]} is the head of no merged pull request")
            return
        place = Where(merged[1], run.url, run.at, (merged[0],))
        for job in red:
            newest = next(self.decided(job.name, run), None)
            if newest and newest[1].conclusion in RED and job.name not in self.ledger.entries:
                self.open_entry(*newest, self.reader.failures(newest[1]))
            if newest and self.span(place.sha, newest[0].sha).contains:
                say(f"{job.name}: main ran it at {newest[0].sha[:9]}, which holds #{merged[0]}; that run decides")
                continue
            self.from_pull_request(run, job.name, self.reader.failures(job), place)

    def from_pull_request(self, run: Run, job: str, found: Found, place: Where) -> None:
        entry = self.ledger.entries.get(job)
        known = self.known(run, job, found.precise)
        fresh = tuple(text for text in found.texts if known.isdisjoint((key_of(text), digest_of(key_of(text)))))
        if entry and found.texts == (UNREADABLE,):
            entry.unread_too(place)
        elif entry and entry.read_again(place.url, bool(fresh)):
            del self.ledger.entries[job]
            return
        if entry and (not fresh or found.texts == (UNREADABLE,)):
            entry.still = place
        elif fresh:
            if entry is None:
                entry = self.ledger.open(Entry(job, [], place, place))
            self.add(entry, replace(found, texts=fresh), place)
            entry.still = place

    def known(self, run: Run, job: str, precise: bool) -> set[str]:
        """The failures a merged branch's red does not bring: open ones, and those cleared by a commit it lacks; one
        only counted is its digest. A failure a tool named is the same red in any job; a fallback line only in its
        own."""
        keys = {key for entry in self.ledger.entries.values() if precise or entry.job == job
                for key in (*(failure.key for failure in entry.failures), *entry.counted)}
        for item in self.ledger.cleared:
            if (precise or item.job == job) and not self.span(item.sha, run.sha).contains:
                keys |= set(item.keys)
        return keys

    def add(self, entry: Entry, found: Found, place: Where) -> None:
        """Add and tell the failures the section does not hold. Past :data:`KEPT_FAILURES` they are only counted, and a
        section that no longer knows all it counted tells none; either way it keeps the commit that showed them."""
        known = {*(failure.key for failure in entry.failures), *entry.counted}
        fresh = [Failure(text, place) for text in found.texts
                 if known.isdisjoint((key_of(text), digest_of(key_of(text))))]
        if not fresh or (entry.failures and found.texts == (UNREADABLE,)):
            return
        room = entry.room if entry.complete else 0
        if len(fresh) > room and self.span(entry.counted_at or entry.newest.sha, place.sha).status == "ahead":
            entry.counted_at = place.sha
        if not entry.complete:
            return
        entry.failures += fresh[:room]
        entry.count((*entry.counted, *(digest_of(failure.key) for failure in fresh[room:])))
        self.news.setdefault(entry.job, []).extend(fresh)


# The issue -----------------------------------------------------------------------------------------------------------


def _tell_pull_requests(repo: str, tick: Tick, texts: Texts, gh: GhRunner) -> None:
    """Comment on each pull request that is the one merge a new red can come from."""
    for number in sorted({failure.first.prs[0] for failures in tick.news.values() for failure in failures
                          if len(failure.first.prs) == 1}):
        own = {job: [failure for failure in failures if failure.first.prs == (number,)]
               for job, failures in tick.news.items()}
        body = texts.for_pr({job: failures for job, failures in own.items() if failures})
        gh(["pr", "comment", str(number), "--repo", repo, "--body", body])


def publish(repo: str, number: int | None, before: Ledger, tick: Tick, texts: Texts, gh: GhRunner) -> str:
    """Tell the pull requests, then open, update or close the one issue."""
    ledger = tick.ledger
    _tell_pull_requests(repo, tick, texts, gh)
    if number is None:
        if not ledger.entries:
            return "main has no red job; no issue"
        gh(ci_alert_labels.label_create_argv(LABEL, repo))
        gh(["issue", "create", "--repo", repo, "--label", LABEL, "--title", TITLE, "--body", texts.body(ledger)])
        return f"opened the rolling issue: {len(ledger.entries)} red job(s)"
    if tick.news or tick.cleared or tick.retired:
        said = texts.news(tick.news, tick.cleared, tick.retired)
        gh(["issue", "comment", str(number), "--repo", repo, "--body", said])
    if ledger != before:
        gh(["issue", "edit", str(number), "--repo", repo, "--body", texts.body(ledger)])
    if not ledger.entries:
        gh(["issue", "close", str(number), "--repo", repo, "--reason", "completed"])
        return f"#{number}: no judged job is red on main any more; closed"
    return (f"#{number}: {len(ledger.entries)} red job(s), {len(tick.news)} with a new failure, "
            f"{len(tick.cleared)} cleared, {len(tick.retired)} no longer judged")


def follow(reader: Reader, run_id: int, workflows: Mapping[str, str], branch: str, texts: Texts, *,
           dry_run: bool) -> str:
    repo, gh, run = reader.repo, reader.gh, reader.run(run_id)
    if run.branch != branch and run.conclusion not in RED:
        return f"run {run_id} is not on {branch} and concluded {run.conclusion or 'nothing'!r}; nothing to do"
    rolling = load(repo, gh)
    tick = Tick(reader, workflows, branch, deepcopy(rolling.ledger))
    tick.retired = tick.ledger.retire(tuple(workflows))
    if run.branch == branch:
        tick.on_main(run)
    else:
        tick.on_pull_request(run)
    if dry_run:
        print(texts.body(tick.ledger))
        return f"dry run: {len(tick.news)} job(s) with a new failure, {len(tick.cleared)} cleared"
    return publish(repo, rolling.number, rolling.ledger, tick, texts, gh)


def main(argv: Sequence[str] | None = None, gh: GhRunner = default_gh) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--run-id", required=True, type=int, help="the completed run to read")
    parser.add_argument("--branch", required=True, help="the default branch (a run's own payload does not name it)")
    parser.add_argument("--judged", required=True, action="append", type=Reader.parse_judged, metavar="PREFIX=WORKFLOW",
                        help="jobs whose red says main is red, and the workflow file that runs them on main")
    parser.add_argument("--timezone", default="UTC", help="the zone the texts print times in")
    parser.add_argument("--dry-run", action="store_true", help="print the issue's body; write nothing")
    args = parser.parse_args(argv)
    try:
        workflows = dict(args.judged)
        reader = Reader(args.repo, gh, tuple(workflows))
        say(follow(reader, args.run_id, workflows, args.branch, Texts(args.timezone), dry_run=args.dry_run))
        if blind := reader.blind(args.run_id):
            print(f"main-red-issue: run {args.run_id}: the log of {blind} could not be read, so its failures are not "
                  "named; run this again to name them", file=sys.stderr)
            return 3
    except WatchdogInputError as exc:
        print(f"main-red-issue: unreadable evidence, nothing decided: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
