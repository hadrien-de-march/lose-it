#!/usr/bin/env python3
"""The ONE open tracker every consumer sync redirect files to, and the tool that moves old sections onto it.

Before this module, ``hstack-sync-review-feedback.py`` filed each release's redirected canonical
findings into a new issue titled "Canonical findings from the <V> consumer sync reviews"
(hstack#4841), so hstack gained one open issue per release (six were open on 2026-12-03). Now every
consumer sync appends its section to the single open issue titled :data:`TRACKER_TITLE`:

* The open tracker is found by listing OPEN issues through the REST issues endpoint (never the
  search API, whose index lags a fresh issue) and keeping the exact title; when none is open one is
  filed, and the creation race keeps the OLDEST (``settle_release_issue``, hstack#4974). A closed
  tracker is never reused: the next redirect files a fresh one.
* Filing is serialised on one host by a lock on (hstack repository, :data:`LOCK_KEY`) under the
  deferral claims root the theme trackers lock in. It is written here rather than imported from
  ``codex_own_pr.deferral_theme_tracker`` because a ci-only consumer ships this filer without the
  ``codex_own_pr`` package (``engine_groups.py``).
* A rerun posts nothing already on ANY tracker of the title, open or closed (closed ones are listed
  by :data:`TRACKER_LABEL`), so a section is never filed twice when the tracker closed meanwhile. An open
  tracker found by its title without that label gets it back before anything is posted, so that it is still
  listed once closed: listing every closed issue instead costs one request per 100 of them, at each read.

The section format is the one ``sync_review_feedback_release.section_comments`` writes: consumer gates
(``redirect_entry_ingest.issue_entry_blocks``) read its marker-led blocks unchanged.

CLI (the move of an existing section, e.g. off a retired per-release issue)::

    python3 sync_redirect_tracker.py --source-issue owner/repo#N --comment-id ID [--note TEXT ...] [--dry-run]

copies that issue comment VERBATIM onto the open tracker, followed by a footer naming its source and
one ``NOTE:`` line per ``--note``; a rerun posts nothing, and is refused when the copy it finds differs from the
one it would post. Its stdout is the resolution as one JSON document; everything else it says is on stderr.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import re
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sync_review_feedback_release import settle_release_issue, tracker_body  # noqa: E402

TRACKER_TITLE = "Canonical findings from consumer sync reviews"
TRACKER_LABEL = "canonical-sync-findings"
TRACKER_LABELS = ("bug", "canonical", "agent-review", "consumer-surfaced", TRACKER_LABEL)
LOCK_KEY = "canonical-sync-findings"
LOCK_ROOT = Path.home() / ".hstack" / "deferral-claims"
#: GitHub refuses a comment body longer than this many characters.
COMMENT_LIMIT = 65536
_SOURCE_ISSUE_RE = re.compile(r"^([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)#([1-9][0-9]*)$")


@dataclass(frozen=True)
class Gh:
    """The gh calls this module makes: JSON out, text out, and text out with a ``--body-file`` body."""

    json: Callable[[list[str]], object]
    text: Callable[[list[str]], str]
    with_body: Callable[[list[str], str], str]


@contextlib.contextmanager
def tracker_lock(repo: str, *, root: Path | None = None) -> Iterator[None]:
    """An exclusive local lock on (``repo``, :data:`LOCK_KEY`), released on exit even when the body raises."""
    folder = root or LOCK_ROOT
    folder.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{repo.lower()}|{LOCK_KEY}".encode()).hexdigest()[:24]
    with open(folder / f"sync-redirect-{digest}.lock", "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def issue_rows(gh: Gh, repo: str, query: str) -> list[dict[str, object]]:
    """The issues (pull requests dropped) of ``repos/<repo>/issues?<query>``, every page; an unreadable
    payload is refused naming the query, never read as "no issue", which would file a second tracker."""
    payload = gh.json(["api", "--paginate", "--slurp", f"repos/{repo}/issues?{query}&per_page=100"])
    where = f"gh api repos/{repo}/issues?{query}"
    if not isinstance(payload, list) or not all(isinstance(page, list) for page in payload):
        raise RuntimeError(f"{where} did not return pages of issue objects: observed {payload!r:.300}")
    rows: list[dict[str, object]] = []
    for position, item in enumerate(row for page in payload for row in page):
        if not isinstance(item, dict) or not isinstance(item.get("number"), int) or not isinstance(
            item.get("title"), str
        ):
            raise RuntimeError(f"{where}: record {position} is not an issue with a number and a title: "
                               f"{item!r:.200}; refusing to skip it, it may be the tracker")
        if "pull_request" not in item:
            rows.append(item)
    return rows


def has_tracker_label(row: dict[str, object]) -> bool:
    """Whether an issue of the REST listing carries :data:`TRACKER_LABEL`."""
    labels = row.get("labels")
    return isinstance(labels, list) and any(
        isinstance(label, dict) and label.get("name") == TRACKER_LABEL for label in labels
    )


def relabel_open_trackers(gh: Gh, repo: str) -> None:
    """Give each open tracker of the title :data:`TRACKER_LABEL` when it lost it: closed, it is listed by it alone."""
    for row in issue_rows(gh, repo, "state=open"):
        if row["title"] == TRACKER_TITLE and not has_tracker_label(row):
            ensure_label(gh, repo)
            gh.text(["issue", "edit", str(row["number"]), "--repo", repo, "--add-label", TRACKER_LABEL])
            print(f"Labelled {repo}#{row['number']} {TRACKER_LABEL} again", file=sys.stderr)


def tracker_numbers(gh: Gh, repo: str) -> tuple[list[int], list[int]]:
    """Every issue titled exactly :data:`TRACKER_TITLE`, as (OPEN, CLOSED) numbers, oldest first."""
    open_rows = issue_rows(gh, repo, "state=open")
    closed_rows = issue_rows(gh, repo, f"state=closed&labels={TRACKER_LABEL}")
    return (
        sorted(int(str(row["number"])) for row in open_rows if row["title"] == TRACKER_TITLE),
        sorted(int(str(row["number"])) for row in closed_rows if row["title"] == TRACKER_TITLE),
    )


def tracker_comments(gh: Gh, repo: str, number: int) -> list[tuple[str, str]]:
    """``(body, url)`` of every comment of hstack#``number``; a record without both strings is refused."""
    payload = gh.json(["issue", "view", str(number), "--repo", repo, "--json", "comments"])
    comments = payload.get("comments") if isinstance(payload, dict) else None
    if not isinstance(comments, list) or not all(
        isinstance(row, dict) and isinstance(row.get("body"), str) and isinstance(row.get("url"), str)
        for row in comments
    ):
        raise RuntimeError(
            f"gh issue view {number} --repo {repo} --json comments did not return comment objects with a "
            f"string body and url: observed {payload!r:.300}. Refusing to read an unreadable record as an "
            "absent comment, which would post the section a second time."
        )
    return [(str(row["body"]), str(row["url"])) for row in comments]


def every_tracker_comment(gh: Gh, repo: str) -> list[tuple[int, str, str]]:
    """``(tracker, body, url)`` of every comment on every tracker of the title, open or closed."""
    open_numbers, closed_numbers = tracker_numbers(gh, repo)
    return [
        (number, body, url)
        for number in [*open_numbers, *closed_numbers]
        for body, url in tracker_comments(gh, repo, number)
    ]


def ensure_label(gh: Gh, repo: str) -> None:
    """Provision :data:`TRACKER_LABEL`; only "already exists" is tolerated."""
    try:
        gh.text(["label", "create", TRACKER_LABEL, "--repo", repo, "--color", "C5DEF5",
                 "--description", "The open tracker of canonical findings redirected by consumer sync reviews"])
    except RuntimeError as exc:
        if "already exists" not in str(exc).lower():
            raise


def create_tracker(gh: Gh, repo: str) -> tuple[int, str]:
    """File a fresh tracker, labelled, and return its number and URL."""
    ensure_label(gh, repo)
    labels = [arg for label in TRACKER_LABELS for arg in ("--label", label)]
    url = gh.with_body(["issue", "create", "--repo", repo, "--title", TRACKER_TITLE, *labels], tracker_body())
    match = re.search(r"/issues/(\d+)\s*$", url.strip())
    if match is None:
        raise RuntimeError(f"gh issue create in {repo} printed no issue URL: {url!r:.200}")
    return int(match.group(1)), url.strip()


def settle_tracker(gh: Gh, repo: str) -> tuple[int, str]:
    """The open tracker: the oldest open one of the title, else a fresh one; a creation race keeps the oldest."""

    def find() -> tuple[int, str] | None:
        open_numbers, _closed = tracker_numbers(gh, repo)
        return (open_numbers[0], f"https://github.com/{repo}/issues/{open_numbers[0]}") if open_numbers else None

    return settle_release_issue(
        TRACKER_TITLE,
        find=find,
        create=lambda: create_tracker(gh, repo),
        close=lambda number, note: gh.text(
            ["issue", "close", str(number), "--repo", repo, "--reason", "not planned", "--comment", note]
        ),
    )


def file_sections(gh: Gh, repo: str, comments: Sequence[str], *, lock_root: Path | None = None) -> list[int]:
    """Post each of ``comments`` not already on a tracker of the title (open or closed) to the open tracker.

    Returns every tracker that now holds one of them, once each, in order: the audit comment cites them all, and a
    section already on a CLOSED tracker is cited there. No tracker is filed when nothing is left to post.
    """
    with tracker_lock(repo, root=lock_root):
        relabel_open_trackers(gh, repo)
        holders: dict[str, list[int]] = {}
        for number, body, _url in every_tracker_comment(gh, repo):
            holders.setdefault(body.rstrip("\r\n"), []).append(number)
        cited: list[int] = []
        for comment in comments:
            numbers = holders.setdefault(comment.rstrip("\r\n"), [])
            title = comment.split("\n", 1)[0]
            if numbers:
                print(f"Section already on {', '.join(f'{repo}#{number}' for number in numbers)}: {title}")
            else:
                numbers.append(settle_tracker(gh, repo)[0])
                gh.with_body(["issue", "comment", str(numbers[0]), "--repo", repo], comment)
                print(f"Appended {title} to {repo}#{numbers[0]}")
            cited += numbers
        return list(dict.fromkeys(cited))


def moved_marker(source_repo: str, issue: int, comment_id: int) -> str:
    """The footer line by which a rerun of the move recognises the copy it already posted."""
    return f"<!-- hstack:sync-redirect-moved from={source_repo}#{issue} comment={comment_id} -->"


def moved_body(body: str, *, source_repo: str, issue: int, comment_id: int, url: str, notes: Sequence[str]) -> str:
    """``body`` byte for byte, then the footer: the source marker, the source link and one NOTE line per note."""
    for note in notes:
        if not note.strip() or "\n" in note or "\r" in note:
            raise RuntimeError(f"a note must be one non-empty line: {note!r}")
    footer = (
        f"\n{moved_marker(source_repo, issue, comment_id)}\n"
        f"Moved verbatim from {url} ({source_repo}#{issue}): the text above is that comment, unchanged.\n"
        + "".join(f"NOTE: {note}\n" for note in notes)
    )
    moved = body + ("" if body.endswith("\n") else "\n") + footer
    if len(moved) > COMMENT_LIMIT:
        raise RuntimeError(f"{source_repo}#{issue} comment {comment_id} with its footer is {len(moved)} characters, "
                           f"over the {COMMENT_LIMIT}-character comment limit; shorten the notes")
    return moved


def source_comment(gh: Gh, source_repo: str, issue: int, comment_id: int) -> tuple[str, str]:
    """``(body, html_url)`` of comment ``comment_id``, refused unless it is a comment of ``source_repo#issue``."""
    row = gh.json(["api", f"repos/{source_repo}/issues/comments/{comment_id}"])
    if not isinstance(row, dict) or not isinstance(row.get("body"), str) or not isinstance(row.get("html_url"), str):
        raise RuntimeError(f"comment {comment_id} of {source_repo} is unreadable: observed {row!r:.300}")
    issue_url = str(row.get("issue_url") or "")
    if not issue_url.lower().endswith(f"/repos/{source_repo}/issues/{issue}".lower()):
        raise RuntimeError(f"comment {comment_id} belongs to {issue_url or 'no issue'}, not {source_repo}#{issue}")
    return str(row["body"]), str(row["html_url"])


def posted_copy(
    comments: Sequence[tuple[int, str, str]], moved_as: Callable[[str], str], source_repo: str, marker: str, repo: str
) -> tuple[int, str] | None:
    """``(tracker, url)`` of the comment that IS this move. GitHub ignores the case of owner/repo, so a comment is
    compared with ``moved_as(<the source repository as its own marker spells it>)``, byte for byte. The marker alone
    proves nothing: a comment that carries it with any other text (it quotes the marker, or it is an edited copy) is
    refused, naming it."""
    at = marker.index(source_repo)
    for number, body, url in comments:
        spelled = {line[at:at + len(source_repo)] for line in body.splitlines() if line.lower() == marker.lower()}
        if any(body.rstrip("\r\n") == moved_as(spelling).rstrip("\r\n") for spelling in spelled):
            return number, url
    for number, body, url in comments:
        if marker.lower() in body.lower().splitlines():
            raise RuntimeError(f"{url} on {repo}#{number} carries the marker of this move, {marker}, but is not the "
                               "copy this run would post (other text, an edited source or other notes); nothing is "
                               "posted: compare the two, then remove that marker line or keep that copy")
    return None


def move_comment(
    gh: Gh, repo: str, *, source: str, comment_id: int, notes: Sequence[str], dry_run: bool,
    lock_root: Path | None = None,
) -> dict[str, object]:
    """Copy comment ``comment_id`` of ``source`` (``owner/repo#N``) onto the open tracker of ``repo``, once."""
    source_repo, issue = parse_source_issue(source)
    body, url = source_comment(gh, source_repo, issue, comment_id)

    def moved_as(spelling: str) -> str:
        return moved_body(body, source_repo=spelling, issue=issue, comment_id=comment_id, url=url, notes=notes)

    moved = moved_as(source_repo)
    marker = moved_marker(source_repo, issue, comment_id)
    resolution: dict[str, object] = {"source": source, "comment_id": comment_id, "characters": len(moved)}
    with tracker_lock(repo, root=lock_root):
        if not dry_run:
            relabel_open_trackers(gh, repo)
        copy = posted_copy(every_tracker_comment(gh, repo), moved_as, source_repo, marker, repo)
        if copy is not None:
            return {**resolution, "tracker": copy[0], "posted": False, "url": copy[1]}
        if dry_run:
            return {**resolution, "tracker": None, "posted": False, "url": None}
        number, _tracker_url = settle_tracker(gh, repo)
        posted = gh.with_body(["issue", "comment", str(number), "--repo", repo], moved).strip()
        return {**resolution, "tracker": number, "posted": True, "url": posted}


def parse_source_issue(source: str) -> tuple[str, int]:
    """``owner/repo#N`` as (``owner/repo``, N); anything else is refused naming the expected shape."""
    match = _SOURCE_ISSUE_RE.match(source)
    if match is None:
        raise RuntimeError(f"--source-issue {source!r} is not owner/repo#N")
    return match.group(1), int(match.group(2))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Move one issue comment verbatim onto the open tracker.")
    parser.add_argument("--source-issue", required=True, help="owner/repo#N holding the comment")
    parser.add_argument("--comment-id", required=True, type=int, help="the comment's numeric id")
    parser.add_argument("--note", action="append", default=[], help="one NOTE line for the footer (repeatable)")
    parser.add_argument("--hstack-repo", default=None, help="the tracker's repository (default: hstack)")
    parser.add_argument("--dry-run", action="store_true", help="read only: say whether the copy exists")
    return parser


def pinned_gh(source_repo: str, hstack_repo: str) -> Gh:
    """The real gh calls, run as the account each of the two repositories needs (hstack#1977)."""
    from sync_review_feedback_gh import _run_gh_text, pin_repo_identities

    pin_repo_identities(source_repo, hstack_repo)
    return Gh(json=lambda a: json.loads(_run_gh_text(a) or "null"), text=lambda a: _run_gh_text(a).strip(),
              with_body=lambda a, body: run_with_body_file(a, body, _run_gh_text))


def main(argv: Sequence[str] | None = None, *, make_gh: Callable[[str, str], Gh] = pinned_gh) -> int:
    """CLI: move one comment; exit 0 with the resolution JSON, 1 on any refusal (named on stderr)."""
    from sync_review_feedback_gh import DEFAULT_HSTACK_REPO

    args = _parser().parse_args(argv)
    hstack_repo = args.hstack_repo or DEFAULT_HSTACK_REPO
    try:
        source_repo, _issue = parse_source_issue(args.source_issue)
        with contextlib.redirect_stdout(sys.stderr):  # the settle lines; stdout is the JSON alone
            resolution = move_comment(make_gh(source_repo, hstack_repo), hstack_repo, source=args.source_issue,
                                      comment_id=args.comment_id, notes=args.note, dry_run=args.dry_run)
    except (RuntimeError, OSError, json.JSONDecodeError) as exc:
        print(f"sync_redirect_tracker: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(resolution))
    return 0


def run_with_body_file(args: list[str], body: str, run: Callable[[list[str]], str]) -> str:
    """``run(args + --body-file <file holding body>)``; the file is removed whatever happens."""
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
        handle.write(body)
        path = Path(handle.name)
    try:
        return run([*args, "--body-file", str(path)]).strip()
    finally:
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
