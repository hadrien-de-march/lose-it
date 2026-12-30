"""Who pushed a head, for the record that a lent review needs (docs/session-review.md): ``session_review.py pushed``.

After a push, ``pr-push.sh`` gives git's own report. By hand the command proves the push from what is on this machine:
the session's own log, the record that every ``pr-push.sh`` leaves here, then the request that the session gave to the
push line. A push that none shows is recorded with a mark, and no review is lent on it. On the session's machine only.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path

from pr_push_identity import LINE_NAME, ran_at, signer
from pr_push_identity import PUSHED_FOR_ENV as PUSHED_FOR_ENV
from session_review_git import GitReadError, merge_base, neutral_repo, pinned_diff, run_git
from session_review_github import branch_heads
from session_review_records import (
    COMMITS_PER_PUSH_RECORD,
    NO_PATCH,
    Api,
    day_anchor,
    post_status,
    push_text,
    session8,
    short,
)
from session_review_submit import logs_root
from session_review_worktree import MAIN, SESSION_ENV, Here, Refused, remote_head

_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4,12}")
NEW = "[new branch]"
#: Main as the checkout last fetched it: a push of the branch brings the commits that are not on it.
MAIN_REF = f"refs/remotes/origin/{MAIN}"
#: A push of more commits names none below its head, and its session lends nothing for a while.
MAX_COMMITS = 120


@dataclass(frozen=True)
class Pushed:
    """One head of a branch; ``unseen`` when nothing on this machine shows its push."""

    branch: str
    sha: str
    unseen: bool = False


@dataclass(frozen=True)
class Content:
    """What a pushed head brings: its whole change and its commits below the head; ``partial`` when not all is known."""

    patch12: str = ""
    commits: tuple[str, ...] = field(default=())
    partial: bool = False


def content_of(root: Path, sha: str) -> Content:
    """Read from this checkout. Without it a session could push the first half of a change on another branch, or the
    whole of it under another commit message, and still pass for a stranger to it."""
    try:
        asked = ("rev-list", f"--max-count={MAX_COMMITS + 1}", sha, f"^{MAIN_REF}", "--")
        commits = run_git(root, asked).decode("ascii").split()
        if not commits:
            return Content(NO_PATCH)
        with neutral_repo(root) as repo:
            patch12 = short(pinned_diff(repo, merge_base(root, MAIN_REF, sha), sha).patch_id)
    except (GitReadError, OSError) as error:
        print(f"session-review: the commits of {sha[:12]} cannot be read, and its record says so: {error}",
              file=sys.stderr)
        return Content(partial=True)
    if len(commits) > MAX_COMMITS:
        return Content(patch12, partial=True)
    return Content(patch12, tuple(one for one in commits if one != sha))


def push_records(one: Pushed, session: str, content: Content) -> list[tuple[str, str]]:
    """The records of one head: more than one when its commits do not fit."""
    step = COMMITS_PER_PUSH_RECORD
    groups = [content.commits[at:at + step] for at in range(0, len(content.commits), step)] or [()]
    return [push_text(one.sha, one.branch, session, secrets.token_hex(4), one.unseen, content.patch12, group,
                      content.partial) for group in groups]


def pushing_sessions(env: Mapping[str, str], reported: bool) -> tuple[str, ...]:
    """The sessions a push belongs to: the one that runs it, and the one a queue says it pushes for. A queue started
    from inside a session gives two, and both are the change's own. Only a *reported* push, one that comes with git's
    own report, may name a queue's session: by hand a session speaks for itself. A program with a name of its own
    (``HSTACK_SESSION_ID``) is no session, also when one started it."""
    who = signer(env)
    mine, theirs = (who.claude_session if who else None) or "", env.get(PUSHED_FOR_ENV, "").strip()
    if theirs and not reported:
        raise Refused(f"${PUSHED_FOR_ENV} is for a queue that just pushed: by hand, the session that pushed runs this")
    for one in filter(None, (mine, theirs)):
        if not _SESSION_ID.fullmatch(one):
            raise Refused(f"{one!r} is not a session id: the push is not recorded")
    found = tuple(dict.fromkeys(one for one in (mine, theirs) if one))
    if not found:
        name = f"it was made by {who.name}" if who else f"neither ${SESSION_ENV} nor ${PUSHED_FOR_ENV} is set"
        raise Refused(f"no Claude session is named for this push ({name}): it is not recorded, so no review of it can "
                      "be lent")
    return found


def moved_heads(here: Here, porcelain: Path, before: Path) -> list[Pushed]:
    """The branches of this repository that a push proved to have moved, each with its new commit."""
    from pr_push_evidence import read_snapshot, remote_branch_sha, repo_identity, resolve_pushed_refs

    def read(url: str, branch: str) -> str | None:
        return remote_branch_sha(url, branch, repo_root=here.root)

    refs = resolve_pushed_refs(porcelain.read_text(encoding="utf-8"),
                               snapshot=read_snapshot(before.read_text(encoding="utf-8")), remote_reader=read)
    ours = repo_identity(f"https://github.com/{here.repo}")
    return [Pushed(ref.branch, ref.sha) for ref in refs if ref.repo == ours]


def _results_of(log: Path, word: str) -> Iterator[str]:
    """What each shell command of a session's log that holds *word* answered."""
    calls: set[str] = set()
    with log.open(encoding="utf-8", errors="replace") as rows:
        for row in rows:
            if word not in row and not calls:
                continue
            try:
                message = json.loads(row).get("message")
            except (ValueError, AttributeError):  # why: the last row may still be in writing
                continue
            blocks = message.get("content") if isinstance(message, Mapping) else None
            for block in blocks if isinstance(blocks, list) else ():
                if not isinstance(block, Mapping):
                    continue
                if block.get("type") == "tool_use" and word in str(block.get("input")):
                    calls.add(str(block.get("id")))
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                    calls.discard(str(block["tool_use_id"]))
                    said = block.get("content")
                    yield said if isinstance(said, str) else "\n".join(
                        str(part.get("text") or "") for part in said or () if isinstance(part, Mapping))


def _answers(session: str, word: str) -> Iterator[str]:
    """The same for every log of a session and its agents."""
    folder = logs_root()
    for log in (*folder.glob(f"*/{session}.jsonl"), *folder.glob(f"*/{session}/subagents/*.jsonl")):
        yield from _results_of(log, word)


def pushes_in_log(session: str, branch: str) -> set[str]:
    """The new commit, shortened as git prints it, of every push of *branch* that the logs of this session and its
    agents show; ``NEW`` for the push that made the branch, where git prints no commit. A request to the push line
    counts with its full commit: who reads this asks about a commit that GitHub had at the tip."""
    name, moved = re.escape(branch), r"(?:[0-9a-f]{7,40}\.{2,3}([0-9a-f]{7,40})|\[new branch\])"
    line = re.compile(rf"(?m){moved}\s+\S+ -> {name}(?=\s|$)|:refs/heads/{name}\t{moved}"
                      rf"|^push-spool: request \S+ \({name} at ([0-9a-f]{{40}}), base ")
    return {hit[1] or hit[2] or hit[3] or NEW for text in _answers(session, "push") for hit in line.finditer(text)}


def commits_in_log(session: str) -> set[str]:
    """Every commit, shortened as git prints it, that a ``git commit`` in these logs made: a session that wrote a
    change and let another one push it is no stranger to it."""
    made = re.compile(r"(?m)^\[[^\]\n]+ ([0-9a-f]{7,40})\] ")
    return {hit[1] for text in _answers(session, "commit") for hit in made.finditer(text)}


def own_records(repo_name: str, root: Path) -> list[dict[str, object]] | None:
    """This machine's own records of the pushes to the repository, whatever their age; None when it keeps none."""
    from pr_push_config import RECORD_FILE_NAME, configured_record_dir
    from pr_push_evidence import repo_identity
    from pr_push_store import read_entries

    folder = configured_record_dir(None, root)  # raises when the setting is there and unreadable
    if folder is None:
        return None
    entries, failure = read_entries(folder / RECORD_FILE_NAME)
    if failure:
        raise Refused(f"who pushed cannot be read here: {failure}")
    repo = repo_identity(f"https://github.com/{repo_name}")
    return [entry for entry in entries if entry["repo"] == repo]


def _entries(here: Here) -> list[dict[str, object]]:
    return own_records(here.repo, here.root) or []


def made_by_the_line(branch: str = "") -> list[dict[str, object]]:
    """The pushes that the push line made here (of *branch*, or all), each as a record of the session that asked for it.

    A request under a name that is no session id shows nothing. A project without the line has none.
    """
    if find_spec("push_spool_store") is None:
        return []
    import push_spool_store as line  # type: ignore[import-not-found]

    spool, made = line.Spool(line.spool_root()), []
    try:
        for path in sorted(spool.requests.glob(f"*-{line.branch_slug(branch)}-*.json" if branch else "*.json")):
            asked = line.read_request(path)
            done = line.read_result(spool, asked.id) if _SESSION_ID.fullmatch(asked.owner_session) else None
            if done is not None and done.state == "pushed" and done.head:
                made.append({"branch": asked.branch, "sha": done.head, "claude_session": asked.owner_session})
    except line.SpoolError as error:
        raise Refused(f"who asked the push line cannot be read here: {error}") from error
    return made


def _is_mine(entry: Mapping[str, object], session: str) -> bool:
    """Whether *session*, the one that runs this, made the push. Its id settles it; an older record has only the number
    of a process, and the system uses a number again."""
    if entry.get("claude_session"):
        return entry["claude_session"] == session
    me, name = signer(), str(entry["session_id"])
    return me is not None and name == me.identity and ran_at(name, float(str(entry["recorded_at"])))


def recorded_here(here: Here, commits: Collection[str]) -> bool:
    """Whether this machine's own records say that this session pushed one of the *commits* (their first 12
    characters), as a head or below one that is still in this repository."""
    mine = {str(entry["sha"]) for entry in (*_entries(here), *made_by_the_line()) if _is_mine(entry, here.session_id)}
    below = run_git(here.root, ("rev-list", "--ignore-missing", "--stdin", f"^{here.main_sha}"),
                    "".join(f"{sha}\n" for sha in sorted(mine)).encode()).decode("ascii").split() if mine else []
    return any(short(sha) in commits for sha in (*mine, *below))


def _shown(here: Here, sha: str, heads: Sequence[str]) -> bool:
    """Whether this machine shows that this session pushed *sha*; raises when it shows another one's push.

    The log comes first: after a restart the same session has another name in the older records. A record under the
    push queue's own name says nothing of who asked for the push; the queue's request does.
    """
    log = pushes_in_log(here.session_id, here.branch)
    if any(sha.startswith(one) for one in log) or (NEW in log and heads[:1] == [sha]):
        return True
    found = [entry for entry in (*_entries(here), *made_by_the_line(here.branch))
             if (entry["branch"], entry["sha"]) == (here.branch, sha)]
    if any(_is_mine(entry, here.session_id) for entry in found):
        return True
    names = {str(entry.get("claude_session") or entry["session_id"]) for entry in found} - {f"env:{LINE_NAME}"}
    if names:
        raise Refused(f"another session pushed {sha[:12]}, so that one records it: {', '.join(sorted(names))}")
    return False


def pushed_before(here: Here, api: Api, wanted: str = "") -> list[Pushed]:
    """The head that is on GitHub, or an earlier one of the branch that starts with *wanted*."""
    heads = [sha for sha, _at in branch_heads(api, here.repo, here.branch)]
    if wanted:
        sha = next((one for one in heads if len(wanted) >= 12 and one.startswith(wanted)), "")
        if not sha:
            raise Refused(f"GitHub never had {wanted!r} at the tip of {here.branch} (give 12 characters or more)")
    else:
        sha = remote_head(here.root, here.branch)
        if sha != here.head:
            raise Refused(f"GitHub has {sha[:12] or 'nothing'} on {here.branch} and this checkout {here.head[:12]}: "
                          "only the head that is there is recorded")
    return [Pushed(here.branch, sha, unseen=not _shown(here, sha, heads))]


def record_push(here: Here, api: Api, heads: Sequence[Pushed], reported: bool,
                env: Mapping[str, str] = os.environ) -> str:
    """Write one record for each head and each of its sessions; the text to print."""
    heads = [one for one in heads if one.branch != MAIN]
    if not heads:
        return ""
    sessions = pushing_sessions(env, reported)
    today = datetime.fromtimestamp(time.time(), timezone.utc).date()  # noqa: UP017 -- Python 3.9 and later
    anchor = day_anchor(api, here.repo, today)
    for one in heads:
        content = content_of(here.root, one.sha)
        for text in (text for session in sessions for text in push_records(one, session, content)):
            post_status(api, here.repo, anchor, text)
    names = ", ".join(f"{one.branch} at {one.sha[:12]}" for one in heads)
    said = f"Recorded that session {' and '.join(map(session8, sessions))} pushed {names}."
    if any(one.unseen for one in heads):
        return (f"{said} Neither this session's log nor this machine shows that push, so the record says so and no "
                "review is lent on it: the session that pushed has to run this, or the server reviews.")
    return f"{said} Another session can lend its review: python3 scripts/session_review.py prepare --lent PR"
