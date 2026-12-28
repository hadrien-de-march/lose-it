"""What a refusal for GitHub's call limit looks like, when it ends, what a verdict comment says it judged, and what the
pull request is told when a review ends without its verdict.

The reading half of ``agent-review-call-limit.py``: nothing here waits or writes. Tests:
tests/test_agent_review/test_agent_review_call_limit.py.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

#: Read a few seconds after the reset, so the new hour has begun on GitHub's clock.
RESET_MARGIN_SECONDS = 5
#: GitHub's documented wait when a refusal names neither a reset nor ``retry-after``.
UNNAMED_WAIT_SECONDS = 60
OWN_CALL_SECONDS = 60  # a probe, a lookup, the closing comment
LAST_LOOK_SECONDS = 20  # the lookup before the closing comment, in the time the job keeps free for its end
_LIMIT = re.compile(r"API rate limit (?:already )?exceeded|secondary rate limit|abuse detection mechanism"
                    r"|\b(?:HTTP|status code:) 429\b", re.IGNORECASE)
_STATUS_PATH = re.compile(r"repos/[^/]+/[^/]+/statuses/([0-9a-f]{40})")
_LIMIT_TYPES = frozenset({"RATE_LIMITED", "RATE_LIMIT"})
_HEADER = re.compile(r"^(?:x-ratelimit-(remaining|reset)|(retry-after)):[ \t]*(\d+)[ \t]*$",
                     re.IGNORECASE | re.MULTILINE)
#: The two first lines of this form in a verdict comment: the head it judged, and the digest of the pull request's text.
_JUDGED = re.compile(r"^\*\*(?:SHA|Body SHA256):\*\*\s*`?([0-9a-f]{40,64})\b", re.MULTILINE)


@dataclass(frozen=True)
class Answer:
    """What one ``gh`` call gave back."""

    code: int
    out: bytes
    err: bytes


#: One ``gh`` call: its arguments, its stdin, and the seconds it may run (``None``: no limit).
Gh = Callable[[Sequence[str], "bytes | None", "float | None"], Answer]


def paris(moment: float) -> str:
    """*moment* as ``HH:MM Paris``; in UTC on a host without time zone data."""
    try:
        from zoneinfo import ZoneInfo
        return f"{datetime.fromtimestamp(moment, ZoneInfo('Europe/Paris')):%H:%M} Paris"
    except (ImportError, KeyError):  # ZoneInfoNotFoundError is a KeyError
        return time.strftime("%H:%M UTC", time.gmtime(moment))


def iso(moment: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))


def cause(answer: Answer) -> str:
    return f"exited {answer.code}: {' '.join(answer.err.decode('utf-8', 'replace').split())[-300:] or 'no stderr'}"


def asks_graphql(args: Sequence[str]) -> bool:
    """Whether this is ``gh api graphql``, also with options before ``graphql``."""
    return list(args[:1]) == ["api"] and "graphql" in args[1:]


def limited(args: Sequence[str], answer: Answer) -> bool:
    """Whether GitHub refused this call for its call limit; the payload of an answer is never read for the words."""
    if asks_graphql(args):
        text = answer.out.decode("utf-8", "replace")
        if "-i" in args:
            text = text.replace("\r\n", "\n").partition("\n\n")[2]
        with contextlib.suppress(ValueError):  # a --jq result is no envelope: gh's exit status and stderr decide
            value = json.loads(text)
            errors = value.get("errors") if isinstance(value, dict) else None
            if any(isinstance(error, dict) and error.get("type") in _LIMIT_TYPES for error in errors or ()):
                return True
    return answer.code != 0 and _LIMIT.search(answer.err.decode("utf-8", "replace")) is not None


def probe_args(args: Sequence[str], err: bytes, repo: str) -> list[str]:
    """A cheap real call that counts against the limit ``args`` met: GraphQL and REST have separate ones."""
    if asks_graphql(args) or b"graphql" in err.lower():
        return ["api", "-i", "graphql", "-f", "query={rateLimit{remaining resetAt}}"]
    return ["api", "-i", f"repos/{repo}"]


def read_limit(gh: Gh, args: Sequence[str], clock: Callable[[], float]) -> tuple[float, str]:
    """Run the probe ``args``: when calls can run again (now, when it was answered with room left), and what it said."""
    answer = gh(args, None, OWN_CALL_SECONDS)
    now = clock()  # a delay that GitHub names counts from its answer
    head = answer.out.decode("utf-8", "replace").replace("\r\n", "\n").partition("\n\n")[0]
    found = {(line[1] or line[2]).lower(): int(line[3]) for line in _HEADER.finditer(head)}
    refused = limited(args, answer)
    remaining, reset = found.get("remaining"), found.get("reset", 0)
    named = now - 60 <= reset <= now + 3660
    said = ", ".join(f"{name} {value}" for name, value in sorted(found.items())) or "no limit header"
    if refused and "retry-after" in found:
        ready_at = now + found["retry-after"]
    elif named and (remaining == 0 or (refused and remaining is None)):
        ready_at = float(reset + RESET_MARGIN_SECONDS)
    elif refused or answer.code != 0:
        ready_at = now + UNNAMED_WAIT_SECONDS
        said += f", no reset named, so {UNNAMED_WAIT_SECONDS} s assumed"
    else:
        ready_at = now
    if answer.code == 0:
        ended = "was refused inside its answer" if refused else "was answered"
    else:
        ended = f"was refused, {cause(answer)}" if refused else cause(answer)
    return ready_at, f"the probe gh {' '.join(args[:3])} {ended}, {said}"


def judged_of(comment: str) -> list[str]:
    """The head and the digest of the text a verdict comment judged; shorter when it does not name them."""
    return _JUDGED.findall(comment)[:2]


def same_input(mine: str, other: str) -> bool:
    """Whether two verdict comments judged the same head and text; one that names no text counts as the same text."""
    pairs = list(zip(judged_of(mine), judged_of(other)))
    return bool(pairs) and all(first == second for first, second in pairs)


def blocks(comment: str) -> bool:
    """Whether a verdict comment counts a finding that blocks the merge, by the rule of the reviewer's own guard."""
    names = "DESIGN_CONFLICT|HIGH" + ("" if os.environ.get("MEDIUM_BLOCKS_MERGE", "1") == "0" else "|MEDIUM")
    counted = re.search(rf"^###[ \t]+(?:{names})[ \t]*\([1-9]\d*\)", comment, re.MULTILINE)
    return comment.lstrip().startswith("## Agent Review") and counted is not None


def is_comment(args: Sequence[str]) -> bool:
    return len(args) == 5 and list(args[:2]) == ["pr", "comment"] and args[3] == "--body-file" and args[4] != "-"


def status_sha(args: Sequence[str]) -> str | None:
    """The commit of a ``gh api -X POST .../statuses/<sha>`` call, else ``None``."""
    found = _STATUS_PATH.fullmatch(args[3]) if len(args) > 3 and list(args[:3]) == ["api", "-X", "POST"] else None
    return found.group(1) if found else None


def _status_fields(args: Sequence[str]) -> dict[str, str]:
    return dict(field.split("=", 1) for flag, field in zip(args, args[1:]) if flag == "-f")


def is_there(args: Sequence[str], rows: Sequence[dict[str, object]]) -> bool:
    """Whether the comment or the status ``args`` writes is one of ``rows``."""
    if is_comment(args):
        wanted = Path(args[4]).read_text(encoding="utf-8").rstrip().splitlines()
        return any(str(row["body"] or "").rstrip().splitlines() == wanted for row in rows)
    fields = _status_fields(args)
    return any(all(row[name] == value for name, value in fields.items()) for row in rows)


def comments_since(repo: str, number: str, since: float) -> list[str]:
    """The call that lists the comments since then, and an hour before: this host's clock is not GitHub's."""
    path = f"repos/{repo}/issues/{number}/comments?per_page=100&since={iso(since - 3600)}"
    return ["api", "--paginate", path, "--jq", ".[] | @json"]


def rows_of(answer: Answer) -> list[dict[str, object]]:
    """The rows of a listing asked for with ``--jq '.[] | @json'``: one a line."""
    return [json.loads(line) for line in answer.out.decode("utf-8").splitlines() if line.strip()]


def blocked_meanwhile(gh: Gh, repo: str, since: float, env: Mapping[str, str]) -> bool:
    """Whether another review blocked the input of this one, which began at ``since``. It is the last look before the
    closing comment, so it is made once. When it fails, that comment is posted all the same: it passes nothing."""
    mine = f"**SHA:** `{env['REVIEW_SHA']}`\n**Body SHA256:** `{env.get('AGENT_REVIEW_BODY_SHA256') or ''}`"
    lookup = comments_since(repo, env["PR_NUMBER"], since)
    answer = gh(lookup, None, LAST_LOOK_SECONDS)
    try:
        if answer.code != 0:
            raise ValueError(cause(answer))
        recent = [str(row["body"] or "") for row in rows_of(answer) if str(row["created_at"]) >= iso(since)]
        return any(blocks(body) and same_input(mine, body) for body in recent)
    except (ValueError, KeyError, TypeError) as error:
        print(f"::warning::whether another review has answered is not known: {lookup[2]}: {error!r}", flush=True)
        return False


def is_overruled(args: Sequence[str], rows: Sequence[dict[str, object]], since: float) -> bool:
    """Whether another review blocks what ``args`` would pass: the same head and text, or a newer failed status."""
    if is_comment(args):
        mine = Path(args[4]).read_text(encoding="utf-8")
        others = [str(row["body"] or "") for row in rows]
        return not blocks(mine) and any(blocks(body) and same_input(mine, body) for body in others)
    fields = _status_fields(args)
    newest = [row for row in rows if row["context"] == fields["context"]][:1]  # GitHub lists the newest first
    return any(fields["state"] == "success" != row["state"] and str(row["created_at"]) >= iso(since) for row in newest)


#: What follows a review without a verdict: the same job runs again, or nothing does, because the head it judged is gone
#: or because the verdict of another review stands.
AGAIN, NEW_HEAD, STANDS = "again", "new head", "stands"
OVERRULED = "another review of the same input blocks the merge, and its verdict stands"


class Withheld(Exception):
    """A verdict may not be sent after a wait: the reason, and what follows (``AGAIN``, ``NEW_HEAD`` or ``STANDS``)."""

    def __init__(self, reason: str, then: str = AGAIN) -> None:
        super().__init__(reason)
        self.then = then


@dataclass(frozen=True)
class Ending:
    """Why a review ends without its verdict; ``until`` is the reset of a call limit that still holds."""

    reason: str
    then: str = AGAIN
    until: float | None = None


def comment_body(env: Mapping[str, str], ending: Ending) -> str:
    """The INFRASTRUCTURE comment of ``ending``: no findings and no verdict. ``review_infra_rerun`` runs its job again
    at the reset it names, without one after its backoff, and never for a head that is no longer the pull request's."""
    job = env.get("AGENT_REVIEW_JOB_ID") or env.get("JOB_CHECK_RUN_ID") or ""
    server = env.get("GITHUB_SERVER_URL") or "https://github.com"
    run = f"{server}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}"
    after = "" if ending.until is None else " after that time"
    follows = ("The new head gets a review of its own." if ending.then == NEW_HEAD else
               f"This review runs again by itself{after}." if job else
               f"The number of its job is not known here, so run the Agent Review job again by hand{after}.")
    found = (f"verdict withheld: {ending.reason}" if ending.until is None else
             f"QUOTA-REFUSED (GitHub's call limit refused a call of this review): resets at {iso(ending.until)}")
    return "\n".join([
        "## Agent Review — INFRASTRUCTURE",
        f"**SHA:** `{env['REVIEW_SHA']}`",
        f"**Run:** {run}{f'/job/{job}' if job else ''} (attempt {env.get('GITHUB_RUN_ATTEMPT') or '1'})",
        "**Used reviewer:** `infrastructure`",
        "",
        "**Verdict:** INFRASTRUCTURE — findings=0",
        f"**Infrastructure note:** {ending.reason}. {follows}",
        "",
        "### Reviewer Diagnostics",
        f"- github: {found}",
        *(f"\n### {severity} (0)\n_None._" for severity in ("DESIGN_CONFLICT", "HIGH", "MEDIUM", "LOW")), ""])
