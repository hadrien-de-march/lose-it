"""What the review job reads once about a pull request with session reviews (docs/session-review.md).

``session_review_check.py`` judges the reviews on it. Python 3.8 and the standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path

import session_review_brief as briefs
import session_review_records as records
from session_review_check_repo import Job
from session_review_check_tests import tests_wait
from session_review_comments import statuses_of
from session_review_git import PinnedDiff, neutral_repo, pinned_diff
from session_review_github import read_once
from session_review_lent import Subject, read_change
from session_review_policy import Settings, load_settings, with_rendered
from session_review_unposted import Unposted, unposted


def say(text: str) -> None:
    print(f"[agent-review] session review: {text}", flush=True)


def note(text: str) -> None:
    """Say it, and add it to the comment this job posts."""
    say(text)
    with open(os.environ.get("AGENT_REVIEW_RUNNER_NOTES_FILE") or os.devnull, "a", encoding="utf-8") as out:
        out.write(f"Session review: {text}\n")


def write_record(api: records.Api, repo: str, text: tuple[str, str]) -> None:
    today = datetime.now(timezone.utc).date()  # noqa: UP017 - the review job may run an older Python
    anchor = records.day_anchor(api, repo, today)
    records.post_status(api, repo, anchor, text)


@dataclass(frozen=True)
class Scene:
    """The job's facts, the texts of main the checks use, and the repository that holds the commits."""

    job: Job
    diff: PinnedDiff
    title: str
    body: str
    prompt_rules: str
    source: Path
    api: records.Api
    unposted: Unposted = Unposted()
    #: The same for a lent review, which also counts the change's commits on other branches; None without one.
    for_lender: Unposted | None = None
    #: The findings of the trackers the pull request says it repairs.
    tracked: tuple[briefs.Earlier, ...] = ()
    #: Whether the tests come before the merge, by main's setting and what the change touches.
    tests_first: bool = True

    @cached_property
    def material(self) -> briefs.Material:
        """What a brief takes from git, read once and only when a run was delivered."""
        settings = self.job.settings
        return briefs.read_material(self.source, self.job.base, self.job.head, settings.named_tests,
                                    settings.always_tests)

    def before(self, lent: bool) -> Unposted:
        """The reviews of other commits that a lent or an owner's review answers for."""
        return self.for_lender if lent and self.for_lender is not None else self.unposted

    def found_before(self, lent: bool) -> tuple[briefs.Earlier, ...]:
        """What earlier reviews of this pull request found, as a lent or an owner's run has to know it."""
        return (*briefs.earlier_findings(self.job.comments, self.job.head, lent), *self.before(lent).findings)

    def to_grade(self, lent: bool) -> tuple[briefs.Earlier, ...]:
        """The earlier findings that the brief of a lent or of an owner's run holds."""
        return (*self.found_before(lent), *self.tracked)


def tracker_findings(home: Path) -> tuple[briefs.Earlier, ...]:
    """What ``session_review_originals.py`` wrote: the findings of the trackers the pull request says it repairs."""
    written = home / "originals.json"
    return tuple(briefs.Earlier(*row) for row in json.loads(written.read_text(encoding="utf-8"))) \
        if written.is_file() else ()


def _main_settings(home: Path) -> tuple[str, Settings]:
    """The text of main's ``.hstack.yaml``, and what it says of session reviews."""
    config = (home / "main" / "hstack.yaml").read_text(encoding="utf-8")
    settings, rendered = load_settings(config, "main's .hstack.yaml"), home / "main" / "rendered.json"
    if rendered.exists():
        settings = with_rendered(settings, rendered.read_text(encoding="utf-8"))
    return config, settings


def read_scene(home: Path, api: records.Api, environ: Mapping[str, str], now: float) -> Scene:
    """Read everything once, the records from GitHub alone. Raises when the head moved or a source is unreadable."""
    repo, pr, head = environ["GITHUB_REPOSITORY"], int(environ["PR_NUMBER"]), environ["REVIEW_SHA"]
    pull = api("GET", f"repos/{repo}/pulls/{pr}", None)
    if not isinstance(pull, Mapping) or pull["head"]["sha"] != head:
        raise ValueError(f"pull request #{pr} is no longer at {head}")
    source, base, read = home / "main.git", (home / "base").read_text(encoding="utf-8").strip(), read_once()
    body, branch = str(pull.get("body") or ""), str(pull["head"]["ref"])
    comments = tuple(records.pages(api, f"repos/{repo}/issues/{pr}/comments"))
    with neutral_repo(source) as neutral:
        diff = pinned_diff(neutral, base, head)
    config, settings = _main_settings(home)
    known = records.read_records(api, repo, now, read=read)
    whole, change = known, Subject(pr, head[:12], diff.patch_id[:12], records.branch8(branch))
    lent = settings.lent and any(start.lent and start.head12 == head[:12] for start in known.starts)
    if lent:
        change, whole = read_change(api, repo, pr, pull, diff.patch_id, now, read)
    job = Job(
        repo=repo, pr=pr, head=head, branch=branch, base=base, body_sha256=briefs.body_sha256(body),
        agent_file_sha256=hashlib.sha256((home / "main" / "agent.md").read_bytes()).hexdigest(),
        settings=settings, records=known, comments=comments,
        head_statuses=tuple(records.pages(api, f"repos/{repo}/commits/{head}/statuses")), now=now, whole=whole,
        change=change, all_statuses=statuses_of(api, repo, change.heads))
    rules = (home / "main" / "prompt.md").read_text(encoding="utf-8")
    what = (api, repo, known, head, diff.patch_id, branch)
    return Scene(job, diff, str(pull.get("title") or ""), body, rules, source, api, unposted(*what),
                 unposted(*what, change.commits) if lent else None, tracker_findings(home),
                 tests_wait([one.path for one in diff.changes], config, settings))
