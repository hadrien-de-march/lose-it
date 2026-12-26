"""The records of session reviews on GitHub: commit statuses on main's commit of the day, and one tag of evidence.

A status cannot be deleted through the API and its creator is GitHub's own field, so a started review that never
delivers stays visible. Every status has the state ``success``: main never looks red. The state of a review is in the
description, whose grammar is exact: a description that does not match it is dropped, never guessed at.
Python 3.8 and the standard library only: the review job runs this file too. ``_GRAMMAR`` lists the records.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from session_review_github import MAX_DESCRIPTION, fitted, json_list
from session_review_github import Api as Api, ApiError as ApiError, gh_api as gh_api, pages as pages  # isort: skip

PREFIX = "session-review"
BOT = "github-actions[bot]"
HASHES_PER_BLOCK = 12
COMMITS_PER_PUSH_RECORD = 6
#: The patch of a push that changes nothing against main.
NO_PATCH = "0" * 12


@dataclass(frozen=True)
class Status:
    id: int
    context: str
    description: str
    creator: str
    at: float
    anchor: str


@dataclass(frozen=True)
class Start:
    """A prepared review; ``run_id`` is the id GitHub gave its status."""

    run_id: str
    head12: str
    patch12: str
    branch8: str
    session8: str
    server_free: bool
    at: float
    lent: bool = False
    reason: str = ""


@dataclass(frozen=True)
class Push:
    """The session that pushed a head to a branch; ``record_id`` is its status id. ``unseen``: it was written by hand,
    and neither this machine nor the session's log showed that push. ``commits`` are commits of the push below its head
    (a long push has several records), ``patch12`` is its whole change (``NO_PATCH`` for none), and ``partial`` says
    that not all is named."""

    record_id: str
    head12: str
    branch8: str
    session8: str
    at: float
    unseen: bool = False
    patch12: str = ""
    commits: tuple[str, ...] = ()
    partial: bool = False


@dataclass(frozen=True)
class Text:
    """The harness text the review job saw in a session's run that passed every check."""

    run_id: str
    session8: str
    harness8: str
    at: float


@dataclass(frozen=True)
class End:
    run_id: str
    reason: str
    at: float


@dataclass(frozen=True)
class Verdict:
    """What the review job took from a session review. ``agree``: ``1``, ``miss`` (the server found a HIGH the session
    missed), ``extra`` (the reverse) or ``-`` (not compared). ``harness8`` names the harness text of the run, and
    ``evidence`` is the object id of the evidence tag that was checked: a tag moved later has another one."""

    run_id: str
    pr: int
    session8: str
    patch12: str
    verdict: str
    high: int
    medium: int
    sampled: bool
    agree: str
    harness8: str
    evidence: str
    at: float = 0.0


@dataclass(frozen=True)
class Draw:
    pr: int
    patch12: str
    sampled: bool
    at: float


@dataclass(frozen=True)
class Block:
    pr: int
    patch12: str
    severity: str
    by: str
    lines: tuple[str, ...]
    at: float


@dataclass(frozen=True)
class Audit:
    run_id: str
    result: str
    at: float


@dataclass(frozen=True)
class Refusal:
    """Evidence the review job did not accept: the check's row, 0 when the checker itself failed."""

    run_id: str
    row: int
    reason: str
    at: float


@dataclass(frozen=True)
class Records:
    """Every valid record of the anchors read, oldest first; ``carried``: runs whose findings a later one took over."""

    starts: tuple[Start, ...] = field(default=())
    ends: tuple[End, ...] = field(default=())
    verdicts: tuple[Verdict, ...] = field(default=())
    draws: tuple[Draw, ...] = field(default=())
    blocks: tuple[Block, ...] = field(default=())
    audits: tuple[Audit, ...] = field(default=())
    refusals: tuple[Refusal, ...] = field(default=())
    carried: tuple[str, ...] = field(default=())
    pushes: tuple[Push, ...] = field(default=())
    texts: tuple[Text, ...] = field(default=())


def short(value: str) -> str:
    """The first 12 characters of a commit or patch id."""
    return value[:12]


def branch8(branch: str) -> str:
    """A branch's name in a record: 8 hex, so no name is published."""
    return hashlib.sha256(branch.encode("utf-8")).hexdigest()[:8]


def session8(session_id: str) -> str:
    """The first 8 characters of a session id."""
    return session_id[:8]


def line_hash(path: str, text: str) -> str:
    """A flagged line in a block record."""
    return hashlib.sha256(f"{path}\n{text.strip()}".encode("utf-8", "backslashreplace")).hexdigest()[:8]


def start_text(head: str, patch_id: str, branch: str, session_id: str, random8: str,
               server_free: bool, lent: bool = False, reason: str = "") -> tuple[str, str]:
    """Context and description of a start. A lent one says so: its session is none of the change's."""
    said = f"h={short(head)} p={short(patch_id)} b={branch8(branch)} s={session8(session_id)} f={int(server_free)}"
    said += (" l=1" if lent else "") + (f" r={' '.join(reason.split())}" if reason.strip() else "")
    return f"{PREFIX}/start/{short(head)}-{random8}", fitted(said)


def push_text(head: str, branch: str, session_id: str, random8: str, unseen: bool = False, patch12: str = "",
              commits: Sequence[str] = (), partial: bool = False) -> tuple[str, str]:
    """Context and description of a push, with at most ``COMMITS_PER_PUSH_RECORD`` of its commits."""
    more = (f" p={patch12}" if patch12 else "", f" c={','.join(map(short, commits))}" if commits else "",
            " m=1" if partial else "", " u=1" if unseen else "")
    return (f"{PREFIX}/push/{short(head)}-{random8}",
            f"h={short(head)} b={branch8(branch)} s={session8(session_id)}{''.join(more)}")


def text_text(run_id: str, session: str, harness8: str) -> tuple[str, str]:
    """Context and description of a harness text seen in a run."""
    return f"{PREFIX}/text/{run_id}", f"s={session8(session)} t={harness8}"


def end_text(run_id: str, reason: str = "") -> tuple[str, str]:
    """Context and description of an abandoned run."""
    return f"{PREFIX}/end/{run_id}", f"abandoned {reason}".strip()


def verdict_text(one: Verdict) -> tuple[str, str]:
    """Context and description of an accepted verdict."""
    return (f"{PREFIX}/verdict/{one.run_id}",
            f"pr={one.pr} s={one.session8} p={one.patch12} v={one.verdict} h={one.high} m={one.medium} "
            f"sampled={int(one.sampled)} agree={one.agree} t={one.harness8} e={one.evidence}")


def draw_text(pr: int, patch12: str, sampled: bool) -> tuple[str, str]:
    """Context and description of the one draw of a pull request and patch."""
    return f"{PREFIX}/draw/{pr}-{patch12}", f"sampled={int(sampled)}"


def block_texts(pr: int, patch12: str, severity: str, by: str, lines: Sequence[str]) -> list[tuple[str, str]]:
    """Contexts and descriptions of a block, at most ``HASHES_PER_BLOCK`` flagged lines in each."""
    groups = [lines[at:at + HASHES_PER_BLOCK] for at in range(0, len(lines), HASHES_PER_BLOCK)]
    return [(f"{PREFIX}/block/{pr}-{patch12}", f"sev={severity} by={by} l={','.join(group)}") for group in groups]


def audit_text(run_id: str, result: str) -> tuple[str, str]:
    """Context and description of an audit."""
    return f"{PREFIX}/audit/{run_id}", result


def carried_text(run_id: str, pr: int) -> tuple[str, str]:
    """Context and description of a review whose findings the verdict of pull request *pr* took over."""
    return f"{PREFIX}/carried/{run_id}", f"pr={pr}"


def refused_text(run_id: str, row: int, reason: str) -> tuple[str, str]:
    """Context and description of refused evidence; a reason that does not fit ends with ``...``."""
    return f"{PREFIX}/refused/{run_id}", fitted(f"row={row} {' '.join(reason.split())}")


_H12, _H8, _RUN = r"[0-9a-f]{12}", r"[0-9a-f]{8}", r"(?P<run_id>[0-9]{1,20})"
_SESSION = r"(?P<session8>[A-Za-z0-9_-]{1,8})"
_PR_PATCH = rf"(?P<pr>[0-9]{{1,9}})-(?P<patch12>{_H12})"
#: Kind: the context after its prefix, the description, and whether only the review job may write it.
_GRAMMAR: dict[str, tuple[re.Pattern[str], re.Pattern[str], bool]] = {
    "start": (re.compile(rf"(?P<named>{_H12})-{_H8}"),
              re.compile(rf"h=(?P<head12>{_H12}) p=(?P<patch12>{_H12}) b=(?P<branch8>{_H8}) "
                         rf"s={_SESSION} f=(?P<free>[01])(?P<lent> l=1)?(?: r=(?P<reason>.+))?"), False),
    "push": (re.compile(rf"(?P<named>{_H12})-{_H8}"),
             re.compile(rf"h=(?P<head12>{_H12}) b=(?P<branch8>{_H8}) s={_SESSION}(?: p=(?P<patch12>{_H12}))?"
                        rf"(?: c=(?P<commits>{_H12}(?:,{_H12})*))?(?P<partial> m=1)?(?P<unseen> u=1)?"), False),
    "text": (re.compile(_RUN), re.compile(rf"s={_SESSION} t=(?P<harness8>{_H8})"), True),
    "end": (re.compile(_RUN), re.compile(r"abandoned(?: (?P<reason>type-missing))?"), False),
    "verdict": (re.compile(_RUN),
                re.compile(rf"pr=(?P<pr>[0-9]{{1,9}}) s={_SESSION} p=(?P<patch12>{_H12}) "
                           r"v=(?P<verdict>PASS|FAIL) h=(?P<high>[0-9]{1,4}) m=(?P<medium>[0-9]{1,4}) "
                           rf"sampled=(?P<sampled>[01]) agree=(?P<agree>1|miss|extra|-) t=(?P<harness8>{_H8}) "
                           r"e=(?P<evidence>[0-9a-f]{40})"), True),
    "draw": (re.compile(_PR_PATCH), re.compile(r"sampled=(?P<sampled>[01])"), True),
    "block": (re.compile(_PR_PATCH),
              re.compile(rf"sev=(?P<severity>[HM]) by=(?P<by>server|session) l=(?P<lines>{_H8}(?:,{_H8})*)"), True),
    "audit": (re.compile(_RUN), re.compile(r"(?P<result>clean|missing|tampered)"), False),
    "carried": (re.compile(_RUN), re.compile(r"pr=[0-9]{1,9}"), True),
    "refused": (re.compile(_RUN), re.compile(r"row=(?P<row>[0-9]{1,2}) (?P<reason>.+)"), True),
}


def _record(status: Status) -> object | None:
    """The record a status holds, None when it is none or its writer does not count."""
    prefix, _, rest = status.context.partition("/")
    kind, _, name = rest.partition("/")
    if prefix != PREFIX or kind not in _GRAMMAR:
        return None
    named, described, bot_only = _GRAMMAR[kind]
    left, right = named.fullmatch(name), described.fullmatch(status.description)
    if left is None or right is None or (bot_only and status.creator != BOT):
        return None
    return _build(kind, {**left.groupdict(), **right.groupdict()}, status)


def _build(kind: str, got: dict[str, str | None], status: Status) -> object | None:
    text = {key: value or "" for key, value in got.items()}
    if text.get("named") != text.get("head12"):
        return None
    if kind == "start":
        return Start(str(status.id), text["head12"], text["patch12"], text["branch8"], text["session8"],
                     text["free"] == "1", status.at, bool(text["lent"]), text["reason"])
    if kind == "push":
        return Push(str(status.id), text["head12"], text["branch8"], text["session8"], status.at,
                    bool(text["unseen"]), text["patch12"], tuple(filter(None, text["commits"].split(","))),
                    bool(text["partial"]))
    if kind == "text":
        return Text(text["run_id"], text["session8"], text["harness8"], status.at)
    if kind == "end":
        return End(text["run_id"], text["reason"], status.at)
    if kind == "verdict":
        return Verdict(text["run_id"], int(text["pr"]), text["session8"], text["patch12"], text["verdict"],
                       int(text["high"]), int(text["medium"]), text["sampled"] == "1", text["agree"], text["harness8"],
                       text["evidence"], status.at)
    if kind == "draw":
        return Draw(int(text["pr"]), text["patch12"], text["sampled"] == "1", status.at)
    if kind == "block":
        return Block(int(text["pr"]), text["patch12"], text["severity"], text["by"], tuple(text["lines"].split(",")),
                     status.at)
    if kind == "audit":
        return Audit(text["run_id"], text["result"], status.at)
    if kind == "carried":
        return text["run_id"]
    return Refusal(text["run_id"], int(text["row"]), text["reason"], status.at)


def parse_records(statuses: Iterable[Status]) -> Records:
    """The valid records among *statuses*, oldest first."""
    ordered = sorted(statuses, key=lambda status: (status.at, status.id))
    found = [record for record in map(_record, ordered) if record is not None]
    kinds = (Start, End, Verdict, Draw, Block, Audit, Refusal, str, Push, Text)  # in the order of the fields
    return Records(*(tuple(one for one in found if isinstance(one, kind)) for kind in kinds))  # type: ignore[arg-type]


def day_anchor(api: Api, repo: str, day: date, branch: str = "main") -> str:
    """The last commit of the default branch before *day* began, in UTC."""
    path = f"repos/{repo}/commits?sha={branch}&until={day.isoformat()}T00:00:00Z&per_page=1"
    items = json_list(api("GET", path, None), path)
    if not items or not re.fullmatch(r"[0-9a-f]{40}", str(items[0].get("sha"))):
        raise ApiError(f"GET {path} names no commit")
    return str(items[0]["sha"])


def recent_anchors(api: Api, repo: str, now: float, days: int = 8, branch: str = "main") -> tuple[str, ...]:
    """The anchors of the last *days* days, newest first, each once."""
    today = datetime.fromtimestamp(now, timezone.utc).date()
    return tuple(dict.fromkeys(day_anchor(api, repo, today - timedelta(days=back), branch) for back in range(days)))


def _status(item: Mapping[str, object], anchor: str) -> Status:
    creator = item.get("creator")
    login = creator.get("login") if isinstance(creator, Mapping) else ""
    at = datetime.strptime(str(item["created_at"]), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return Status(int(str(item["id"])), str(item.get("context") or ""), str(item.get("description") or ""),
                  str(login or ""), at.timestamp(), anchor)


def read_records(api: Api, repo: str, now: float, days: int = 8, branch: str = "main",
                 read: Callable[[Api, str], list[dict[str, object]]] = pages) -> Records:
    """Every record of the last *days* days, in UTC: while main stands still, one anchor holds older ones too."""
    today = datetime.fromtimestamp(now, timezone.utc).date()
    found = [_status(item, anchor) for anchor in recent_anchors(api, repo, now, days, branch)
             for item in read(api, f"repos/{repo}/commits/{anchor}/statuses")
             if str(item.get("context")).startswith(f"{PREFIX}/")]
    age = {status: (today - datetime.fromtimestamp(status.at, timezone.utc).date()).days for status in found}
    return parse_records([status for status in found if 0 <= age[status] < days])


def post_status(api: Api, repo: str, anchor: str, text: tuple[str, str]) -> int:
    """Write one record; the id GitHub gave it."""
    context, description = text
    if len(description) > MAX_DESCRIPTION:
        raise ValueError(f"the description of {context} is {len(description)} characters, over {MAX_DESCRIPTION}")
    answer = api("POST", f"repos/{repo}/statuses/{anchor}",
                 {"state": "success", "context": context, "description": description})
    if not isinstance(answer, dict) or not isinstance(answer.get("id"), int):
        raise ApiError(f"GitHub gave the status {context} no id")
    return int(answer["id"])


def publish_evidence(api: Api, repo: str, run_id: str, anchor: str, message: str) -> None:
    """The evidence as an annotated tag on the anchor: no commit of the pull request leaves the machine with it."""
    name = f"{PREFIX}/{run_id}"
    answer = api("POST", f"repos/{repo}/git/tags", {"tag": name, "message": message, "object": anchor,
                                                    "type": "commit"})
    if not isinstance(answer, dict) or not re.fullmatch(r"[0-9a-f]{40}", str(answer.get("sha"))):
        raise ApiError(f"GitHub gave the tag {name} no id")
    api("POST", f"repos/{repo}/git/refs", {"ref": f"refs/tags/{name}", "sha": answer["sha"]})


def read_evidence(api: Api, repo: str, run_id: str) -> str | None:
    """The message of a run's tag, None when there is no such tag."""
    found = evidence_tag(api, repo, run_id)
    return found[1] if found else None


def evidence_tag(api: Api, repo: str, run_id: str) -> tuple[str, str] | None:
    """The object id and the message of a run's tag, None when there is no such tag."""
    try:
        ref = api("GET", f"repos/{repo}/git/ref/tags/{PREFIX}/{run_id}", None)
    except ApiError as error:
        if error.status == 404:
            return None
        raise
    target = ref.get("object") if isinstance(ref, dict) else None
    if not isinstance(target, dict) or target.get("type") != "tag":
        raise ApiError(f"the tag {PREFIX}/{run_id} is not an annotated tag")
    sha = str(target.get("sha"))
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ApiError(f"the tag {PREFIX}/{run_id} has no object id")
    tag = api("GET", f"repos/{repo}/git/tags/{sha}", None)
    if not isinstance(tag, dict) or not isinstance(tag.get("message"), str):
        raise ApiError(f"the tag {PREFIX}/{run_id} has no message")
    return sha, str(tag["message"])
