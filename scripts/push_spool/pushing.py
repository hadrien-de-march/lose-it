"""One request, from its worktree to origin and its pull request. Each step can only refuse, never guess:

1. the branch is not a protected one, and the worktree is on it at the submitted commit: a branch that moved since is
   REFUSED, naming both commits. Its origin is the configured repository, to fetch from and to push to: the pull request
   is looked up there, whatever the worktree's origin is;
2. the pull request: the one the request names must be OPEN on that branch; with none named, the branch's one open pull
   request, else a new one is opened after the push. One already merged at this very commit ends the request: nothing
   is pushed again. Every GitHub call is REST;
3. origin's branch holds the submitted commit already (nothing to push), or one that commit contains, or is as absent as
   it was at submit; anything else moved it, and the request is REFUSED, never pushed over. A new pull request's base
   must be there too, before the push;
4. the push is ``pr-push.sh origin <commit>:refs/heads/<branch>`` from the worktree: every guard runs, the commit is
   named so a later one cannot go in its place, and nothing is ever forced. For an open pull request it runs under
   ``pr-writer-lease.py run``. Exit 75 (no slot, no runner, a held lease) gives NO RESULT and is tried again;
5. it LANDED only when origin reads the commit on the branch; exit 0 alone is no proof. What the submitter must still
   read (:func:`remark`, a branch left without its upstream) is kept with the result;
6. only then the pull request's body is edited, or the pull request opened against the request's base.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final
from urllib.parse import quote

from . import approval, rate_limit
from .processes import NO_RESULT, Runner
from .store import REQUEUED, Request, write_json

LEASE_OWNER: Final = "push-spool"
#: ``HEAD`` is what git calls a worktree that is on no branch.
PROTECTED_BRANCHES: Final = frozenset({"main", "master", "HEAD"})
#: The line :func:`processes.run` writes into the push log before each push.
_PUSH_LINE: Final = re.compile(r"^\$ .*pr-push\.sh .*$", re.MULTILINE)
#: The ways git writes a repository of github.com; an https one may hold a login.
_GITHUB_URL: Final = re.compile(
    r"(?:https://(?:[^/@]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+/[^/]+?)(?:\.git)?/?",
    re.IGNORECASE)


@dataclass(frozen=True)
class Tools:
    """What a push needs besides its request. ``scripts`` is the service checkout's own folder: the push wrapper, the
    lease and the guards are the merged ones, whatever the pushed branch holds."""

    repo: str
    slug: str
    scripts: Path
    run: Runner
    clock: Callable[[], datetime]


@dataclass(frozen=True)
class Outcome:
    state: str
    reason: str = ""
    pr: int | None = None
    limit: rate_limit.Limit | None = None


class Refused(RuntimeError):
    """The author's to settle: nothing is tried again."""


class NoResult(RuntimeError):
    """No answer either way: tried again."""


class Limited(RuntimeError):
    """GitHub's rate limit alone stood in the way."""

    def __init__(self, reason: str, limit: rate_limit.Limit) -> None:
        super().__init__(reason)
        self.limit = limit


def git(run: Runner, worktree: Path, *args: str) -> str:
    """The answer of a local git command, else :class:`Refused`, or :class:`NoResult` when git did not answer."""
    done = run(["git", "-C", str(worktree), *args], worktree, None)
    if done.code != 0:
        what = f"`git {' '.join(args)}` in {worktree} exited {done.code}: {done.out.strip()[-300:]}"
        raise NoResult(what) if done.code == NO_RESULT else Refused(what)
    return done.out.strip()


def origin_head(run: Runner, worktree: Path, branch: str) -> str:
    """The commit origin's ``branch`` holds, empty when there is no such branch; no answer is :class:`NoResult`."""
    ref = f"refs/heads/{branch}"
    done = run(["git", "-C", str(worktree), "ls-remote", "origin", ref], worktree, None)
    if done.code != 0:
        raise NoResult(f"origin did not say what {branch} holds (exit {done.code}): {done.out.strip()[-300:]}")
    return next((line.split()[0] for line in done.out.splitlines() if line.split()[1:] == [ref]), "")


def refuse_protected(branch: str, base: str) -> None:
    protected = sorted(PROTECTED_BRANCHES | {base})
    if branch in protected:
        raise Refused(f"the spool never pushes to {branch} (never one of {protected}): submit a branch with a pull "
                      "request")


def check_worktree(request: Request, run: Runner) -> None:
    worktree = Path(request.worktree)
    if not worktree.is_dir():
        raise Refused(f"the worktree {worktree} no longer exists, so {request.expected_head} cannot be pushed from it")
    branch = git(run, worktree, "rev-parse", "--abbrev-ref", "HEAD")
    head = git(run, worktree, "rev-parse", "HEAD")
    if (branch, head) != (request.branch, request.expected_head):
        raise Refused(f"the branch moved since the submission: {request.branch} was submitted at "
                      f"{request.expected_head}, and {worktree} is on {branch} at {head}; submit the new commit")


def check_repository(run: Runner, worktree: Path, repo: str) -> None:
    """Refuse unless origin is ``repo`` alone, both to fetch from and to push to (git's own aliases applied)."""
    for way, flags in (("fetches from", ()), ("pushes to", ("--push",))):
        urls = git(run, worktree, "remote", "get-url", *flags, "--all", "origin").splitlines()
        named = [found[1].lower() if (found := _GITHUB_URL.fullmatch(url.strip())) else "" for url in urls]
        if named != [repo.lower()]:
            shown = ", ".join(re.sub(r"//[^/@]*@", "//", url) for url in urls) or "nothing"  # never a login
            raise Refused(f"origin of {worktree} {way} {shown}, not github.com/{repo} alone, the repository this spool "
                          "pushes to and opens pull requests in; nothing was pushed")


def _gh(tools: Tools, worktree: Path, *args: str) -> object:
    """A REST answer. A failed or unreadable one is no result, a rate limit is named as such: never a refusal."""
    done = tools.run(["gh", "api", *args], worktree, None)
    if done.code != 0:
        reason = f"`gh api {' '.join(args[:3])}` exited {done.code}: {done.out.strip()[-300:]}"
        limit = rate_limit.named(done.out, tools.clock())
        raise NoResult(reason) if limit is None else Limited(reason, limit)
    try:
        return json.loads(done.out)
    except ValueError as exc:
        raise NoResult(f"`gh api {' '.join(args[:3])}` gave no JSON: {exc}") from exc


@dataclass(frozen=True)
class Pull:
    number: int
    state: str  # open, closed or merged
    branch: str
    own: bool  # its branch is in this repository, not in a fork
    commit: str


def _pull(pull: object, repo: str) -> Pull:
    row = pull if isinstance(pull, dict) else {}
    head, number = row.get("head"), row.get("number")
    if not isinstance(head, dict) or not isinstance(number, int):
        raise NoResult(f"GitHub gave no pull request but {str(pull)[:200]}")
    source = head.get("repo")  # null once the fork is deleted
    own = isinstance(source, dict) and str(source.get("full_name", "")).lower() == repo.lower()
    state = "merged" if row.get("merged_at") else str(row.get("state"))
    return Pull(number, state, str(head.get("ref")), own, str(head.get("sha")))


def _merged_already(request: Request, pull: Pull) -> bool:
    """A try whose result was lost (a worker killed, a full disk) had pushed the commit, and it was merged since."""
    return (pull.state, pull.branch, pull.own, pull.commit) == ("merged", request.branch, True, request.expected_head)


def resolve_pr(request: Request, tools: Tools) -> Pull | None:
    """The pull request this commit belongs to, open or merged at it already; None when one is to be opened."""
    worktree, repo = Path(request.worktree), tools.repo
    if request.pr is not None:
        named = _pull(_gh(tools, worktree, f"repos/{repo}/pulls/{request.pr}"), repo)
        is_open = (named.state, named.branch, named.own) == ("open", request.branch, True)
        if not is_open and not _merged_already(request, named):
            fork = "" if named.own else " of another repository"
            raise Refused(f"PR #{named.number} is {named.state} on {named.branch}{fork}, not open on {request.branch}")
        return named
    query = f"repos/{repo}/pulls?state=all&per_page=100&head={repo.split('/')[0]}:{quote(request.branch, safe='')}"
    listed = _gh(tools, worktree, query)
    if not isinstance(listed, list):
        raise NoResult(f"GitHub gave no list of the pull requests of {request.branch}: {str(listed)[:200]}")
    pulls = sorted((_pull(pull, repo) for pull in listed), key=lambda pull: pull.number)
    found = [pull for pull in pulls if (pull.state, pull.branch, pull.own) == ("open", request.branch, True)]
    if len(found) > 1:
        raise Refused(f"{request.branch} has several open pull requests ({', '.join(f'#{one.number}' for one in found)}"
                      "): name the one to push with --pr")
    found = found or [pull for pull in pulls if _merged_already(request, pull)]
    if not found and not (request.title and request.body_file):
        raise Refused(f"{request.branch} has no open pull request, and the request carries no title and body for one")
    return found[0] if found else None


def contains(run: Runner, worktree: Path, held: str, head: str) -> bool:
    """Whether ``head`` contains ``held``; a commit this clone has never seen is not contained."""
    done = run(["git", "-C", str(worktree), "merge-base", "--is-ancestor", held, head], worktree, None)
    if done.code == NO_RESULT:
        raise NoResult(f"git did not say whether {head} contains {held}: {done.out.strip()[-300:]}")
    return done.code == 0


def check_origin(request: Request, held: str, run: Runner) -> None:
    """Refuse when origin's branch moved to a commit the submitted one does not contain, or was deleted."""
    if held == request.origin_head:
        return
    before = request.origin_head or "nothing"
    if not held:
        raise Refused(f"origin's {request.branch} was deleted since the submission (it held {before}): "
                      f"{request.expected_head} was not pushed; submit again if the branch must exist")
    if not contains(run, Path(request.worktree), held, request.expected_head):
        raise Refused(f"origin's {request.branch} moved since the submission: it held {before} and now holds {held}, "
                      f"which the submitted {request.expected_head} does not contain; take it in, then submit again")


def _base_in_environment(request: Request) -> list[str]:
    """The request's base as this command's own git setting: ``pr-push.sh`` judges a branch without a pull request
    against it, whatever the worktree declares by then. No git config file is written."""
    from pr_push_base_ref import DECLARED_BASE_KEY  # scripts/, on the path of a real push only

    count = int(os.environ.get("GIT_CONFIG_COUNT") or "0")
    key = f"branch.{request.branch}.{DECLARED_BASE_KEY}"
    return ["env", f"GIT_CONFIG_COUNT={count + 1}", f"GIT_CONFIG_KEY_{count}={key}",
            f"GIT_CONFIG_VALUE_{count}={request.base}"]


#: Where ``main_put_back.py`` finds the text that the push brings: GitHub gets it only after the push landed.
BODY_FILE_ENV: Final = "PR_PUSH_BODY_FILE"


def push_command(request: Request, pr: int | None, scripts: Path) -> list[str]:
    push = ["bash", str(scripts / "pr-push.sh"), "origin", f"{request.expected_head}:refs/heads/{request.branch}"]
    brought = [f"{BODY_FILE_ENV}={request.body_file}"] if request.body_file else []
    if pr is None:
        return [*_base_in_environment(request), *brought, *push]
    return ["python3", str(scripts / "pr-writer-lease.py"), "run", "--owner", LEASE_OWNER, str(pr), "--",
            *(["env", *brought] if brought else []), *push]


#: What a line that explains a refusal holds; the last three such lines are the reason a person reads. ``pr-push.sh``
#: ends on a line that says "named above": the last three texts are what it points to (a check that did not answer, a
#: base nobody could read, the open session review with its two ways out).
_REASONS: Final = (*rate_limit.FAILURE_MARKERS, "hstack/pr-writer-lease:", "NO-ANSWER ", "NOT JUDGED",
                   " has no result on GitHub yet")
#: What ``pr-push.sh`` ends with when the push landed but is not recorded (``pr_push.record_failure: fail``), and how
#: the line that says why begins. Both are the push recorder's (``pr_push_cli.py``); a test holds them equal.
LANDED_UNRECORDED: Final = 6
_UNRECORDED: Final = "pr-push-record: FAILED"
#: How the pre-push hook allows a push for one purpose only. An agent that pushes reads it; here its session is told.
_ONE_PURPOSE: Final = ("push ONLY", "EXCEPTION SANCTIONED")


def reason_in(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("$ ")]
    marked = [line for line in lines if any(mark in line for mark in _REASONS)]
    return " | ".join((marked or lines)[-3:])[:600] or "it printed nothing"


def remark(request: Request, printed: str, run: Runner) -> str:
    """What the submitter must read although the push landed, empty when there is nothing."""
    limits = [line.strip() for line in printed.splitlines()
              if line.startswith("hstack/pre-push:") and any(mark in line for mark in _ONE_PURPOSE)]
    said = [f"it landed, but the pre-push hook allowed it for one purpose only: {limits[0][:400]}"] if limits else []
    said += [line.strip()[:600] for line in printed.splitlines() if line.startswith(_UNRECORDED)][:1]
    try:
        check_worktree(request, run)
    except (Refused, NoResult) as exc:
        said.append("the worktree was not seen on the commit after the push, so a check that reads the worktree may "
                    f"have judged another one ({exc})")
    return "; ".join(said)


def _said_earlier(request: Request, log: Path, run: Runner) -> str:
    """:func:`_said` of a push that landed in an earlier try, whose result was lost: what it printed is in the log."""
    text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
    _, *pushes = _PUSH_LINE.split(text)
    return _said(request, pushes[-1], run) if pushes else ""


def _said(request: Request, printed: str, run: Runner) -> str:
    """The :func:`remark` of a push that landed, and why its branch has no upstream. A retry sets the upstream again."""
    return "; ".join(one for one in (remark(request, printed, run), _set_upstream(request, run)) if one)


def _set_upstream(request: Request, run: Runner) -> str:
    """Set what ``git push -u`` cannot for a commit named by its id; why it failed, for the next push by hand."""
    worktree, upstream = Path(request.worktree), f"origin/{request.branch}"
    done = run(["git", "-C", str(worktree), "branch", f"--set-upstream-to={upstream}", request.branch], worktree, None)
    if done.code == 0:
        return ""
    return (f"the branch did not get its upstream {upstream} (`git branch` in {worktree} exited {done.code}): "
            f"{done.out.strip()[-300:]}")


def _judge_failure(code: int, text: str, now: datetime) -> None:
    """Raise what a push that did not exit 0 means."""
    reason = f"the push {'gave no result' if code == NO_RESULT else 'was refused'} (exit {code}): {reason_in(text)}"
    limit = rate_limit.named(text, now) if code == NO_RESULT else rate_limit.only(text, now)
    if limit is not None:
        raise Limited(reason, limit)
    raise NoResult(reason) if code == NO_RESULT else Refused(reason)


def push(request: Request, pr: int | None, tools: Tools, log: Path) -> str:
    """Push the commit unless origin holds it already; what the submitter must still read of the push that landed."""
    worktree = Path(request.worktree)
    held = origin_head(tools.run, worktree, request.branch)
    if held == request.expected_head:
        return _said_earlier(request, log, tools.run)
    check_origin(request, held, tools.run)
    before = log.stat().st_size if log.exists() else 0
    done = tools.run(push_command(request, pr, tools.scripts), worktree, log)
    printed = log.read_bytes()[before:].decode("utf-8", errors="replace") if log.exists() else ""
    if done.code not in (0, LANDED_UNRECORDED):
        _judge_failure(done.code, f"{printed}\n{done.out}", tools.clock())
    landed = origin_head(tools.run, worktree, request.branch)
    if landed != request.expected_head:
        raise Refused(f"the push exited {done.code} but origin's {request.branch} holds {landed or 'nothing'}, not "
                      f"{request.expected_head}")
    return _said(request, printed, tools.run)


def publish(request: Request, pr: int | None, tools: Tools) -> int:
    """After the push landed: edit the open pull request's body, or open the pull request; its number."""
    worktree, pulls = Path(request.worktree), f"repos/{tools.repo}/pulls"
    if pr is not None:
        if request.body_file:
            _gh(tools, worktree, f"{pulls}/{pr}", "-X", "PATCH", "-F", f"body=@{request.body_file}")
        return pr
    opened = _gh(tools, worktree, pulls, "-X", "POST", "-f", f"title={request.title}", "-f", f"head={request.branch}",
                 "-f", f"base={request.base}", "-F", f"body=@{request.body_file}")
    return _pull(opened, tools.repo).number


def refuse_text(title: str | None, body: Path | None) -> None:
    """Refuse a title or a body that an agent may not post itself."""
    if why := approval.refusal(title, body):
        raise Refused(why)


def _land(request: Request, tools: Tools, log: Path) -> Outcome:
    """Every step in order; the first that cannot go on raises."""
    refuse_protected(request.branch, request.base)
    refuse_text(request.title, Path(request.body_file) if request.body_file else None)
    check_worktree(request, tools.run)
    check_repository(tools.run, Path(request.worktree), tools.repo)
    pull = resolve_pr(request, tools)
    if pull is not None and pull.state == "merged":
        said, number = _said_earlier(request, log, tools.run), pull.number
    else:
        pr = None if pull is None else pull.number
        if pr is None and not origin_head(tools.run, Path(request.worktree), request.base):
            raise Refused(f"origin has no branch {request.base}, the base of the new pull request: nothing was pushed; "
                          "submit again with --base")
        said = push(request, pr, tools, log)
        number = publish(request, pr, tools)
    if request.review_json:
        write_json(Path(request.review_json), {"repo": tools.slug, "pr": number, "head": request.expected_head})
    return Outcome("pushed", said, number)


def process(request: Request, tools: Tools, log: Path) -> Outcome:
    try:
        return _land(request, tools, log)
    except Refused as exc:
        return Outcome("refused", str(exc))
    except Limited as exc:
        return Outcome(REQUEUED, str(exc), limit=exc.limit)
    except (NoResult, OSError) as exc:
        return Outcome("retry", str(exc))
