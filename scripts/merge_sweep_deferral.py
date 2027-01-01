#!/usr/bin/env python3
"""The merge janitor's deferral steps: look up, re-stamp or file a MEDIUM-deferral tracker.

Split out of lose-it's ``merge_ready_sweep.py``. It only READS the
canonical dedup check (``check_deferral_duplicate.py``) and only WRITES through
the canonical re-stamper (``deferral_restamp.py``) or one ``gh issue create``
plus one cross-link comment, the artifacts the guarded merge gate validates.

THEME MODE (theme-medium-trackers PR 3). When the sweep checkout's ``.hstack.yaml`` sets
``review.medium_trackers.mode: theme``, a deferral is filed as a SECTION through
``codex_own_pr.deferral_theme_tracker``, which reads the PARENT's base config authoritatively (its exit 3,
``per_parent`` there, falls back to the per-parent tracker). The local read only decides whether to ask:
in ``per_parent`` mode nothing changes, and a per-parent tracker filed under a theme base is still read by
every reader (legacy shape), so the fallback is never a lost deferral.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import merge_janitor_decision as mjd
from _deferral_anchor import (
    REVIEW_BOT_LOGINS,
    Attempt,
    attempt_pool,
    canonical_medium_section,
    governing_section,
    medium_anchor,
    posted_at_or_after,
    resolve_carried_over_origin_job_id,
    verdict_source,
)
from _deferral_theme_map import read_policy
from _deferral_theme_sections import TEST_ONLY_HIGH_DUE, holds_test_only_high
from _own_pr_review_state_locate import latest_review_at_head, trusted_publications
from _own_pr_review_state_records import rereview_due, verdict_body_sha256
from merge_sweep_common import REPO_ROOT, Outcome, _gh, _last_nonempty_line, _run, pull_text, takes_another_round

#: The verdict line the review comment opens with.
_VERDICT_SHA_RE = re.compile(r"^\*\*SHA:\*\* `([0-9a-f]{40})`", re.MULTILINE)
#: A parent's deferral cross-link: its first line, and the head it names.
_CROSSLINK_RE = re.compile(r"MEDIUMs deferred to issue #\d+")
#: The Agent Review check names, automatic then manual: the two sets of ``guarded-gh-pr-merge.sh``.
_REVIEW_CHECK_NAMES = frozenset({"agent pr review", "agent-review", "agent review",
                                 "agent pr review / review", "agent pr review (manual)"})
_JOB_URL_RE = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/actions/runs/(\d+)/job/(\d+)")
_SOURCE_SHA_RE = re.compile(r"\*\*Source SHA:\*\* `([0-9a-f]{7,40})`")


#: How a verdict body is read before its deferral is looked up or filed.
Reading = Callable[[str], str]
GhCall = Callable[[list[str]], "subprocess.CompletedProcess[str]"]
#: ``(created_at, effective_at, body, author)`` of one comment or submitted review.
PublishedRow = tuple[str, str, str, str]
ReadRows = Callable[[int], list[PublishedRow]]


def reading_of(pr: int, review_state: str, gh: GhCall | None = None) -> Reading | None:
    """How the deferral of *pr* reads its verdict: ``None`` is as printed; a ``test_only_high_defer`` head reads its
    HIGHs in the MEDIUM section, by the base's ``review.test_only_high``. A failed base read raises."""
    if review_state != mjd.TEST_ONLY_HIGH_DEFER:
        return None
    from _own_pr_review_state_test_high_route import deferrable_reading

    argv = ["pr", "view", str(pr), "--json", "baseRefName,url"]
    return deferrable_reading(json.loads(_gh_text(argv, "base ref read", gh or _gh)))


def findings_section(body: str) -> str:
    """The MEDIUM section onward, MEDIUM *and* LOW (a LOW-only verdict also defers)."""
    out: list[str] = []
    keep = False
    for line in body.splitlines():
        if line.startswith("### MEDIUM"):
            keep = True
        elif line.startswith("Reviewer returned"):
            keep = False
        if keep:
            out.append(line)
    return "\n".join(out)


def latest_review_body(pr: int, sha: str, gh: GhCall) -> str:
    """The verdict the classifier routed at *sha*, comment or submitted review; ``""`` when there is none.

    Never simply the newest ``## Agent Review`` comment: that can be a clean re-review under which the findings still
    stand, or a comment the review bot did not write. A ``gh`` failure raises: an outage is not "no review".
    """
    published = _gh_text(["pr", "view", str(pr), "--json", "comments,reviews"], "review read", gh)
    return latest_review_at_head(trusted_publications(json.loads(published)), sha) or ""


def _verdict_head(pr: int, sha: str, reading: Reading | None, gh: GhCall) -> tuple[str, Outcome | None]:
    """The review body, if its verdict names THIS head. Else the refusal, before anything is filed."""
    printed = latest_review_body(pr, sha, gh)
    if not printed:
        return "", Outcome(pr, "skipped", f"no Agent Review verdict names the head {sha[:8]} yet")
    body = printed if reading is None else reading(printed)
    if reading is not None and printed and body == printed:
        return "", Outcome(pr, "skipped", f"the newest verdict on {sha[:8]} no longer defers as test-only")
    match = _VERDICT_SHA_RE.search(body)
    if match is None:
        return "", Outcome(pr, "skipped", "no parseable Agent Review verdict")
    if match.group(1) != sha:
        return "", Outcome(pr, "skipped", f"verdict names {match.group(1)[:8]}, head is {sha[:8]} — re-review pending")
    if verdict_body_sha256(printed) and rereview_due(printed, *pull_text(pr, gh), datetime.now(UTC)):
        return "", Outcome(pr, "skipped", "the PR text changed after the verdict — re-review pending")
    return body, None


def _fact_from_dedup(returncode: int, combined: str) -> mjd.DeferralFact:
    """Map the dedup check's answer to a fact; never act on it here."""
    cause = _last_nonempty_line(combined, max_len=600)
    if "RE-STAMP CANDIDATE" in combined:
        issue = re.search(r"#(\d+) \(", combined)
        if issue is None:
            return mjd.DeferralFact(mjd.DeferralStatus.UNREADABLE, detail=f"re-stamp candidate names no issue: {cause}")
        return mjd.DeferralFact(mjd.DeferralStatus.STALE, issue=int(issue.group(1)))
    if "DUPLICATE" in combined:
        issue = re.search(r"tracked by #(\d+)", combined)
        return mjd.DeferralFact(mjd.DeferralStatus.CURRENT, issue=int(issue.group(1)) if issue else None)
    if returncode == 2 and "CLAIMED" in combined:
        return mjd.DeferralFact(mjd.DeferralStatus.CLAIMED, detail=cause)
    if returncode != 0:
        detail = f"dedup check failed (exit={returncode}): {cause}"
        return mjd.DeferralFact(mjd.DeferralStatus.UNREADABLE, detail=detail)
    return mjd.DeferralFact(mjd.DeferralStatus.ABSENT)


def lookup_deferral(pr: int, sha: str, reading: Reading | None = None) -> mjd.DeferralFact:
    """Ask the canonical dedup check where this parent's deferral stands.

    RE-STAMP CANDIDATE -> STALE; DUPLICATE -> CURRENT (the artifacts exist, so
    the PR is merge-READY); CLAIMED -> CLAIMED; exit 0 -> ABSENT (this process
    now holds the dedup claim); any other failure -> UNREADABLE, never a benign
    stand-down. A cross-link older than the newest findings of this head -> STALE
    while its tracker takes a round, else SUPERSEDED.
    """
    dup = _run([sys.executable, "scripts/check_deferral_duplicate.py", "--pr", str(pr), "--head", sha,
                "--owner-pid", str(os.getpid())])
    fact = _fact_from_dedup(dup.returncode, dup.stdout + dup.stderr)
    if fact.status is not mjd.DeferralStatus.CURRENT:
        return fact
    try:
        refusal = anchor_refusal(pr, sha) if reading is None else anchor_refusal(pr, sha, reading)
        state = mjd.MEDIUM_ONLY_DEFER if reading is None else mjd.TEST_ONLY_HIGH_DEFER
        again = refusal is not None and fact.issue is not None and takes_another_round(pr, fact.issue, sha, state, _gh)
    except (RuntimeError, ValueError) as exc:
        return mjd.DeferralFact(mjd.DeferralStatus.UNREADABLE, detail=f"deferral anchor read failed: {exc}")
    if refusal is None:
        return fact
    status = mjd.DeferralStatus.STALE if again else mjd.DeferralStatus.SUPERSEDED
    return mjd.DeferralFact(status, issue=fact.issue, detail=refusal)


def _api_rows(pr: int, what: str, path: str, jq: str) -> list[list[str]]:
    """The rows *jq* prints for one paginated list of the PR; a null field reads as ``""``. A ``gh`` failure raises."""
    proc = _gh(["api", "--paginate", f"repos/{{owner}}/{{repo}}/{path}", "--jq", f"{jq} | @json"])
    if proc.returncode != 0:
        raise RuntimeError(f"gh api {what} failed for PR #{pr} (exit {proc.returncode}): {proc.stderr.strip()[:200]}")
    return [[field or "" for field in json.loads(line)] for line in proc.stdout.splitlines() if line.strip()]


def _issue_comments(pr: int) -> list[PublishedRow]:
    """Every PR comment, oldest first."""
    rows = _api_rows(pr, "comments", f"issues/{pr}/comments", ".[] | [.created_at, .updated_at, .body, .user.login]")
    return [(created, max(created, updated), body, login) for created, updated, body, login in rows]


def _submitted_reviews(pr: int) -> list[PublishedRow]:
    """Every submitted review of the PR, oldest first."""
    rows = _api_rows(pr, "reviews", f"pulls/{pr}/reviews",
                     ".[] | select(.submitted_at) | [.submitted_at, .body, .user.login]")
    return [(posted, posted, body, login) for posted, body, login in rows]


def _names_head(body: str, sha: str) -> bool:
    match = _SOURCE_SHA_RE.search(body)
    return match is not None and sha.startswith(match.group(1))


def _review_rows(pr: int) -> list[dict[str, object]]:
    """The PR head's Agent Review check rows but the SKIPPED ones. A ``gh`` failure or an odd answer raises."""
    proc = _gh(["pr", "view", str(pr), "--json", "statusCheckRollup"])
    if proc.returncode != 0:
        raise RuntimeError(f"gh pr view --json statusCheckRollup failed for PR #{pr} (exit {proc.returncode}): "
                           f"{proc.stderr.strip()[:200]}")
    rows = json.loads(proc.stdout).get("statusCheckRollup")
    if not isinstance(rows, list):
        raise ValueError(f"PR #{pr}: statusCheckRollup is {type(rows).__name__}, not a list")
    return [row for row in rows if str(row.get("name") or row.get("context") or "").strip().lower()
            in _REVIEW_CHECK_NAMES and row.get("conclusion") != "SKIPPED"]


def _needs_binding(sources: list[str]) -> bool:
    """Whether verdicts with findings may come from several attempts: more than one, unless all name one same job.
    A shared run id proves nothing: a re-run keeps it."""
    return len(sources) > 1 and (len(set(sources)) > 1 or not sources[0] or sources[0].startswith("run:"))


def authoritative_attempt(pr: int, sources: set[str]) -> Attempt | None:
    """The attempt whose verdicts the guard binds: the newest-started Agent Review check and, when the verdicts in
    ``sources`` name jobs but not its own, the job that executed it. ``None`` when the rows do not single one out (a
    row without a start time or a job, two started together): the guard then judges alone. A failed read raises."""
    rows = _review_rows(pr)
    newest = max((str(row.get("startedAt") or "") for row in rows), default="")
    found = [_JOB_URL_RE.search(str(row.get("detailsUrl") or "")) for row in rows if row.get("startedAt") == newest]
    match = found[0] if len(found) == 1 else None
    if match is None or not all(row.get("startedAt") for row in rows):
        return None
    repo, run_id, job = match.groups()
    # A StatusContext has no completedAt: its startedAt is when it was published, the time the guard compares.
    ends = [str(row.get("completedAt") or (row["startedAt"] if row.get("__typename") == "StatusContext" else ""))
            for row in rows if row["startedAt"] != newest]
    window_proven = all(end and end < newest for end in ends)
    if job in sources or not any(source and not source.startswith("run:") for source in sources):
        return Attempt(frozenset({job}), run_id, newest, window_proven)
    origin, diagnostic = resolve_carried_over_origin_job_id(repo, job)
    if diagnostic:
        raise RuntimeError(f"PR #{pr}: the job that executed review job {job} is unknown: {diagnostic}")
    return Attempt(frozenset({job, origin}), run_id, newest, window_proven)


def anchor_refusal(pr: int, sha: str, reading: Reading | None = None, *, read_comments: ReadRows | None = None,
                   read_reviews: ReadRows | None = None) -> str | None:
    """Why the guarded merge would refuse this head's cross-link (hstack#6591); ``None`` when one clears it.

    The anchor is ``_deferral_anchor.medium_anchor`` over the review bot's same-head verdicts carrying the latest
    MEDIUM section with findings (``governing_section``), the rule the guard applies: a re-review that changed the
    findings after the cross-link moves the anchor past it, and the janitor then reports the PR stuck instead of
    retrying the merge. When verdicts with findings do not all name one CI job, only the authoritative attempt's
    count, as in the guard (``attempt_pool``); GitHub is asked which one it is only then.
    """
    comments = (read_comments or _issue_comments)(pr)
    published = comments if reading is None else comments + (read_reviews or _submitted_reviews)(pr)
    reviews = [(created, effective, canonical_medium_section((reading or str)(body)), verdict_source(body))
               for created, effective, body, login in published
               if login in REVIEW_BOT_LOGINS and body.startswith("## Agent Review") and _verdict_names(body, sha)]
    sources = [source for _c, _e, section, source in reviews if governing_section([section])]
    if _needs_binding(sources) and (attempt := authoritative_attempt(pr, {row[3] for row in reviews})) is not None:
        reviews = attempt_pool(reviews, attempt)
    governing = governing_section([section for _c, _e, section, _s in reviews])
    if governing is None:
        return None
    anchor, strict = medium_anchor([(c, e) for c, e, section, _s in reviews if section == governing])
    links = [created for created, _e, body, _login in comments
             if _CROSSLINK_RE.match(body.strip()) and _names_head(body, sha)]
    if any(posted_at_or_after(created, anchor, strict) for created in links):
        return None
    return f"no MEDIUM cross-link for {sha[:8]} at or after its newest findings ({anchor})"


def _verdict_names(body: str, sha: str) -> bool:
    match = _VERDICT_SHA_RE.search(body)
    return match is not None and match.group(1) == sha


def restamp(pr: int, sha: str, issue: int) -> Outcome:
    """Move tracker ``issue`` to this head through the canonical re-stamper."""
    stamp = _run([sys.executable, "scripts/deferral_restamp.py", "--pr", str(pr), "--head", sha, "--issue", str(issue)])
    if stamp.returncode != 0:
        cause = _last_nonempty_line(stamp.stdout + stamp.stderr, max_len=600)
        return Outcome(pr, "PARTIAL", f"re-stamp of tracker #{issue} FAILED: {cause}")
    return Outcome(pr, "re-stamped", f"tracker #{issue} at {sha[:8]}")


def _tracker_body(pr: int, sha: str, owner: str, findings: str) -> str:
    """The ``owner:`` first line and the bold-backtick ``**Source SHA:**`` are load-bearing."""
    return f"owner: {owner}\n\n**Source SHA:** `{sha}`\n\n## Deferred findings from #{pr}\n\n{findings}\n"


def _crosslink_body(sha: str, issue: str, findings: str = "") -> str:
    """The parent comment: its FIRST line and Source SHA are what the merge gate reads."""
    why = "HIGH=0 and DESIGN_CONFLICT=0 on this head"
    if holds_test_only_high(findings.splitlines()):
        why = ("DESIGN_CONFLICT=0 on this head and every HIGH lies only in files review.test_only_high declares as "
               f"tests ({TEST_ONLY_HIGH_DUE})")
    return (
        f"MEDIUMs deferred to issue #{issue}\n\n**Source SHA:** `{sha}`\n\n"
        f"{why}, so the findings go to a follow-up "
        f"rather than cycling in the parent. Tracker #{issue} carries them verbatim.\n"
    )


def _write(directory: str, name: str, text: str) -> str:
    path = Path(directory) / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def _tracker_not_filed(pr: int, cause: str) -> Outcome:
    """A deferral the table asked for could not be filed: a counted failure, named on stderr.

    Never a ``skipped``: the PR still needs its tracker, and a quiet skip let a
    tick exit 0 over a failed request (a 403, a rate limit) with no diagnostic.
    """
    detail = f"deferral tracker NOT filed for PR #{pr}: {cause}"
    print(f"merge-ready sweep: {detail}", file=sys.stderr, flush=True)
    return Outcome(pr, "tool_error", detail)


def _file_tracker_and_crosslink(pr: int, sha: str, owner: str, findings: str, gh: GhCall) -> Outcome:
    """Create the tracker, then post the cross-link that points at it."""
    with tempfile.TemporaryDirectory() as td:
        tracker = _write(td, "tracker.md", _tracker_body(pr, sha, owner, findings))
        created = gh(["issue", "create", "--title", f"Deferred MEDIUM findings from #{pr}",
                      "--label", "deferred-medium", "--body-file", tracker])
        if created.returncode != 0:
            cause = f"gh issue create failed (exit {created.returncode}): {created.stderr.strip()[:120]}"
            return _tracker_not_filed(pr, cause)
        number = re.search(r"(\d+)\s*$", created.stdout.strip())
        if number is None:
            return _tracker_not_filed(pr, f"gh issue create printed no issue number: {created.stdout.strip()[:120]!r}")
        issue = number.group(1)
        xlink = _write(td, "xlink.md", _crosslink_body(sha, issue, findings))
        posted = gh(["pr", "comment", str(pr), "--body-file", xlink])
        if posted.returncode != 0:
            cause = posted.stderr.strip()[:100]
            return Outcome(pr, "PARTIAL", f"tracker #{issue} filed but cross-link FAILED — {cause}")
    return Outcome(pr, "deferred", f"tracker #{issue} at {sha[:8]}")


def local_tracker_mode(repo_root: Path = REPO_ROOT) -> str:
    """``review.medium_trackers.mode`` of ``repo_root``'s ``.hstack.yaml`` (no file: ``per_parent``).

    ``repo_root`` is the checkout the sweep files from (``REPO_ROOT``), never the caller's working directory.
    """
    path = repo_root / ".hstack.yaml"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    return read_policy("the sweep checkout", show_base=lambda _ref: text).mode


def _gh_text(args: list[str], what: str, gh: GhCall) -> str:
    done = gh(args)
    if done.returncode != 0 or not done.stdout.strip():
        raise RuntimeError(f"{what} failed (exit {done.returncode}): {done.stderr.strip()[:120]}")
    return done.stdout.strip()


def _theme_file(
    pr: int, sha: str, owner: str, verdict: str, *, gh: GhCall | None = None, run: GhCall | None = None
) -> Outcome | None:
    """File the parent's SECTION on its theme tracker and cross-link it; ``None`` when the base is per_parent."""
    gh, run = gh or _gh, run or _run
    try:
        base = _gh_text(["pr", "view", str(pr), "--json", "baseRefName", "--jq", ".baseRefName"], "base ref read", gh)
        repo = _gh_text(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], "repo read", gh)
    except RuntimeError as exc:
        return _tracker_not_filed(pr, str(exc))
    with tempfile.TemporaryDirectory() as td:
        verdict_file = _write(td, "verdict.md", verdict)
        done = run(["env", "PYTHONPATH=scripts", sys.executable, "-m", "codex_own_pr.deferral_theme_tracker",
                     "--repo", repo, "--parent", str(pr), "--base-ref", base, "--owner", owner,
                     "--source-sha", sha, "--verdict-file", verdict_file])
        if done.returncode == 3:
            return None
        found = re.search(r'"number": (\d+)', done.stdout)
        if done.returncode != 0 or found is None:
            cause = _last_nonempty_line(done.stdout + done.stderr, max_len=600)
            return _tracker_not_filed(pr, f"theme section not filed: {cause}")
        issue = found.group(1)
        posted = gh(["pr", "comment", str(pr), "--body-file",
                     _write(td, "xlink.md", _crosslink_body(sha, issue, verdict))])
    if posted.returncode != 0:
        detail = (f"section on theme tracker #{issue} filed but the cross-link on PR #{pr} FAILED (exit "
                  f"{posted.returncode}): {posted.stderr.strip()[:160]}")
        print(f"merge-ready sweep: {detail}", file=sys.stderr, flush=True)
        return Outcome(pr, "PARTIAL", detail)
    return Outcome(pr, "deferred", f"section on theme tracker #{issue} at {sha[:8]}")


def file_deferral(pr: int, sha: str, owner: str, reading: Reading | None = None, gh: GhCall | None = None) -> Outcome:
    """File the tracker and post the cross-link, or say why not.

    Runs only after :func:`lookup_deferral` answered ABSENT, so this process holds the dedup claim. Refuses rather
    than guesses: a half-built or mis-stamped artifact blocks the parent it was meant to unblock.
    """
    body, refusal = _verdict_head(pr, sha, reading, gh or _gh)
    if refusal is not None:
        return refusal
    findings = findings_section(body)
    if not re.search(r"^- \[", findings, re.MULTILINE):
        return Outcome(pr, "skipped", "no MEDIUM/LOW findings parsed from the verdict")
    # A theme tracker batches MEDIUMs: a LOW-only deferral keeps its per-parent tracker.
    if re.search(r"^### MEDIUM \(([1-9]\d*)\)", body, re.MULTILINE) and local_tracker_mode() == "theme":
        themed = _theme_file(pr, sha, owner, body, gh=gh)
        if themed is not None:
            return themed
    return _file_tracker_and_crosslink(pr, sha, owner, findings, gh or _gh)
