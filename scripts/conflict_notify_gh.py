"""The GitHub half of the conflict notifier: the open PRs with their mergeability, and the notice comment.

Ported from a consumer's reference implementation (programme loseit-reference-2026-12, row b4a). Every call goes through
one ``gh`` binary (the merge janitor passes its quota-ledger wrapper) and a failed call raises :class:`GhError` with
its argv and output. An UNKNOWN mergeability (GitHub still computing) is re-read once after a short wait; still
UNKNOWN, or its head moved meanwhile, it stays UNKNOWN: never called conflicting.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

import conflict_notice as cn
from gh_backoff import AMBIGUOUS_MARKERS, PRIMARY_MARKERS, SECONDARY_MARKERS

#: ``(argv after the gh binary, stdin)`` -> stdout; raises :class:`GhError` on a non-zero exit.
GhCall = Callable[[Sequence[str], "str | None"], str]
LISTING: Final = ("query($owner:String!,$name:String!,$after:String){viewer{login} repository(owner:$owner,name:$name)"
                  "{pullRequests(states:OPEN,first:100,after:$after){pageInfo{hasNextPage endCursor} "
                  "nodes{number url headRefOid baseRefName mergeable}}}}")
#: One bounded wait before the single re-read of an UNKNOWN mergeability.
REREAD_WAIT_SECONDS: Final = 5.0
#: Every comment opening with a notice marker, hstack's or a consumer's legacy one (``conflict_notice.MARKER_OPENING``).
NOTICE_JQ: Final = f'.[] | select(.body | test("^{cn.MARKER_OPENING}")) | {{id, login: .user.login, body}} | @json'
GH_TIMEOUT_SECONDS: Final = 120
#: How the gh wrapper's quota floor words a refusal (exit 75), also when a helper quotes it in its own failure.
REFUSED: Final = re.compile(r"hstack/gh: QUOTA (FLOOR|UNKNOWN) - ")
RESET_IN: Final = re.compile(r"\(in (\d+) s\)")
#: ``gh_quota_deferral.GITHUB_SPENT``, which ships only with the merge janitor; a test holds the two equal.
GITHUB_SPENT: Final = (*SECONDARY_MARKERS, *AMBIGUOUS_MARKERS, *PRIMARY_MARKERS, "rate_limited")


class GhError(RuntimeError):
    """A GitHub call failed; its argv and output are in the message."""


class GhRefused(RuntimeError):
    """The gh quota floor or GitHub's rate limit refused a call: every other call of this run would be refused too.

    ``reset`` is None when the refusal names none; ``spent`` is False when the wrapper could not read the quota.
    """

    def __init__(self, message: str, reset: datetime | None, *, spent: bool) -> None:
        super().__init__(message)
        self.reset = reset
        self.spent = spent


def refusal(what: str, output: str) -> GhRefused | None:
    """The refusal quoted in a failed command's ``output``, in the wrapper's own words (the calls left, the floor, the
    reset, or why the quota was unread) or in GitHub's; None when the command failed for another reason."""
    quoted = REFUSED.search(output)
    if quoted is None:
        if not any(marker in output.lower() for marker in GITHUB_SPENT):
            return None
        return GhRefused(f"{what} was refused by GitHub's rate limit: {output.strip()[-400:]}", None, spent=True)
    wait = RESET_IN.search(output)
    reset = datetime.now(UTC) + timedelta(seconds=int(wait[1])) if wait else None
    return GhRefused(f"{what} was refused by the gh quota floor: {output[quoted.start():].strip()}", reset,
                     spent=quoted[1] == "FLOOR")


@dataclass
class PR:
    number: int
    url: str
    head: str
    base: str
    mergeable: str

    @classmethod
    def of(cls, node: object) -> PR:
        if not isinstance(node, dict):
            raise GhError(f"the open-PR listing holds a non-object node: {node!r}")
        return cls(int(node["number"]), str(node["url"]), str(node["headRefOid"]), str(node["baseRefName"]),
                   str(node["mergeable"]))


def gh_caller(gh_bin: str) -> GhCall:
    """The real ``gh``: bounded, its failure a :class:`GhError` naming the call and its output."""
    def call(args: Sequence[str], stdin: str | None) -> str:
        proc = subprocess.run([gh_bin, *args], input=stdin, capture_output=True, text=True,
                              timeout=GH_TIMEOUT_SECONDS, check=False)
        if proc.returncode != 0:
            refused = refusal(f"gh {' '.join(args[:4])}", proc.stderr)
            if refused is not None:
                raise refused
            raise GhError(f"gh {' '.join(args[:4])} exited {proc.returncode}: "
                          f"{(proc.stderr or proc.stdout).strip()[-400:]}")
        return proc.stdout
    return call


def graphql(gh: GhCall, query: str, **variables: str) -> dict[str, object]:
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        args += ["-f", f"{key}={value}"]
    data = json.loads(gh(args, None)).get("data")
    if not isinstance(data, dict):
        raise GhError(f"gh api graphql returned no data: {query[:80]}")
    return data


def _listing(gh: GhCall, repo: str) -> tuple[str, list[PR]]:
    owner, name = repo.split("/", 1)
    prs: list[PR] = []
    after: dict[str, str] = {}
    while True:
        data = graphql(gh, LISTING, owner=owner, name=name, **after)
        repository, viewer = data.get("repository"), data.get("viewer")
        if not isinstance(repository, dict) or not isinstance(viewer, dict):
            raise GhError(f"the open-PR listing of {repo} returned no repository or viewer")
        page = repository["pullRequests"]
        prs += [PR.of(node) for node in page["nodes"]]
        if not page["pageInfo"]["hasNextPage"]:
            return str(viewer["login"]), prs
        after = {"after": str(page["pageInfo"]["endCursor"])}


def open_prs(gh: GhCall, repo: str, sleep: Callable[[float], None]) -> tuple[str, list[PR]]:
    """(viewer login, every open PR) with one re-read of each UNKNOWN mergeability."""
    login, prs = _listing(gh, repo)
    unknown = [p for p in prs if p.mergeable not in ("MERGEABLE", "CONFLICTING")]
    if not unknown:
        return login, prs
    sleep(REREAD_WAIT_SECONDS)
    owner, name = repo.split("/", 1)
    fields = " ".join(f"p{p.number}:pullRequest(number:{p.number}){{mergeable headRefOid}}" for p in unknown)
    query = f"query{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{{fields}}}}}"
    live = graphql(gh, query).get("repository")
    for p in unknown:
        node = live.get(f"p{p.number}") if isinstance(live, dict) else None
        if not isinstance(node, dict):
            raise GhError(f"PR #{p.number}: the mergeability re-read returned no pull request")
        p.mergeable = str(node["mergeable"]) if node["headRefOid"] == p.head else "UNKNOWN"
    return login, prs


def find_notice(gh: GhCall, repo: str, pr: int, login: str) -> tuple[int, cn.Notice, str] | None:
    """``login``'s newest notice comment on ``pr``: (id, parsed notice, body), or None. Another author's is skipped."""
    out = gh(["api", "--paginate", f"repos/{repo}/issues/{pr}/comments?per_page=100", "--jq", NOTICE_JQ], None)
    mine = [c for c in (json.loads(line) for line in out.splitlines() if line.strip()) if c["login"] == login]
    if not mine:
        return None
    newest = max(mine, key=lambda c: int(c["id"]))
    notice = cn.parse(str(newest["body"]))
    if notice is None:
        raise GhError(f"PR #{pr}: comment {newest['id']} matched the marker filter but does not parse")
    return int(newest["id"]), notice, str(newest["body"])


def write_comment(gh: GhCall, repo: str, pr: int, comment_id: int | None, body: str) -> int:
    """Post the notice (``comment_id`` None) or edit it in place; the comment id."""
    payload = json.dumps({"body": body})
    if comment_id is None:
        return int(json.loads(gh(["api", "-X", "POST", f"repos/{repo}/issues/{pr}/comments", "--input", "-"],
                                 payload))["id"])
    gh(["api", "-X", "PATCH", f"repos/{repo}/issues/comments/{comment_id}", "--input", "-"], payload)
    return comment_id
