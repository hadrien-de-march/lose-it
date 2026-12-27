"""What is already written about each reviewer's login on each review machine, read once for ``review_machines``.

Nothing is asked of a machine here, and no login or credential file is opened. Two sources:

* the STORED RESULT of a machine, ``~/.hstack/review-logins/<machine>.json`` on the board's host. hstack ships no job
  that writes it; ``docs/check_platform.md``, section ``reviewer_auth``, gives its format to the machine's owner;
* the open ``reviewer-auth`` ALERT ISSUES that ``scripts/review-rung-auth.py`` keeps, one per reviewer and runner. The
  last state it wrote on an issue counts, and only from an account with a role in the repository.

A review machine is a runner of ``review_rung_auth.runner_hosts``, or a ``linux_runners.pool.guest_boxes`` entry with
``role: review``, in ``.hstack.yaml``. A malformed result is refused by its file and field, never by its text: a job
that wrote an account name or a token there must not see it printed on the board.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from check_platform.context import Context, as_list, parse_instant
from check_platform.reviewer_auth import CONFIG_NAME
from check_platform.rows import MeasureError

FOLDER: Final = Path(".hstack") / "review-logins"
SCHEMA: Final = 1
OK: Final = "ok"
REFUSED: Final = "refused"
UNKNOWN: Final = "unknown"
STATES: Final = (OK, REFUSED, UNKNOWN)
#: A machine's clock may run a little ahead of the board's.
AHEAD: Final = timedelta(minutes=5)
#: ``review_rung_auth_alert.LABEL``.
LABEL: Final = "reviewer-auth"
PAGE: Final = 100
ISSUES_PATH: Final = f"repos/{{repo}}/issues?labels={LABEL}&state=open&per_page={PAGE}"
ISSUES_JQ: Final = ("{listed: length, issues: [.[] | select(.pull_request == null) "
                    "| {number, title, body, comments, who: .author_association}]}")
COMMENTS_JQ: Final = "[.[] | {body, who: .author_association}]"
#: Who may have written a state: the rule of ``review_infra_waiting``, which reads the same issues.
WRITERS: Final = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_MACHINE: Final = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
_REVIEWER: Final = re.compile(r"[a-z][a-z0-9_-]{0,19}")
_CAUSE: Final = re.compile(r"[a-z0-9_]{1,40}")
_TITLE: Final = re.compile(r"Reviewer login refused: (?P<reviewer>[a-z][a-z0-9_-]{0,19})"
                            r"@(?P<runner>[A-Za-z0-9_][A-Za-z0-9._-]*)")
_STATE: Final = re.compile(r"<!-- reviewer-auth-state:(ok|refused) at=(\S+) -->")


@dataclass(frozen=True)
class Machine:
    """A declared review machine, and where a person signs a reviewer in; ``None``: not declared."""

    name: str
    host: str | None = None
    account: str | None = None


@dataclass(frozen=True)
class Weekly:
    """The weekly allowance of the account a login uses, in percent."""

    used: float
    floor: float
    resets: datetime


@dataclass(frozen=True)
class Said:
    """The last word on one reviewer on one machine, and the instant of its evidence."""

    state: str
    at: datetime
    cause: str = ""
    weekly: Weekly | None = None


@dataclass(frozen=True)
class Stored:
    """One machine's stored result."""

    taken: datetime
    said: Mapping[str, Said]


def _mapping(value: object, what: str) -> Mapping[str, object]:
    """A block of the configuration, ``{}`` when absent; any other shape is a named failure."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise MeasureError(f"read {CONFIG_NAME}", f"{what} is a {type(value).__name__}, not a mapping")
    return {str(key): item for key, item in value.items()}


def _document(repo_root: Path) -> Mapping[str, object]:
    path = repo_root / CONFIG_NAME
    if not path.is_file():
        return {}
    import yaml

    try:
        return _mapping(yaml.safe_load(path.read_text(encoding="utf-8")), CONFIG_NAME)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise MeasureError(f"read {path}", f"not readable YAML ({type(exc).__name__})") from None


def _named(name: object, where: str) -> str:
    """A machine name, which is also the name of its result: nothing that could leave the folder."""
    if not isinstance(name, str) or not _MACHINE.fullmatch(name):
        raise MeasureError(f"read {CONFIG_NAME}", f"{where} names a machine {name!r}: letters, digits, '.', '_', '-'")
    return name


def _host(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def machines(repo_root: Path) -> list[Machine]:
    """The declared review machines; none without a declaration."""
    document = _document(repo_root)
    watch = _mapping(document.get("review_rung_auth"), "review_rung_auth")
    account = str(watch.get("runner_user") or "runner")
    hosts = _mapping(watch.get("runner_hosts"), "review_rung_auth.runner_hosts")
    found = [Machine(_named(name, "review_rung_auth.runner_hosts"), _host(host), account)
             for name, host in hosts.items()]
    pool = _mapping(_mapping(document.get("linux_runners"), "linux_runners").get("pool"), "linux_runners.pool")
    boxes = as_list(pool.get("guest_boxes") or [], f"{CONFIG_NAME} linux_runners.pool.guest_boxes")
    found += [Machine(_named(box.get("name"), "linux_runners.pool.guest_boxes"), _host(box.get("host")))
              for box in boxes if box.get("role") == "review"]
    return list({machine.name: machine for machine in reversed(found)}.values())[::-1]


def _percent(value: object) -> float | None:
    valid = isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and value >= 0
    return float(str(value)) if valid else None


def _instant(value: object, where: str, what: str) -> datetime:
    try:
        return parse_instant(str(value))
    except ValueError:
        raise MeasureError(where, f"{what} is no time with a zone") from None


def _weekly(raw: object, where: str, name: str) -> Weekly | None:
    if raw is None:
        return None
    block = raw if isinstance(raw, dict) else {}
    used, floor = _percent(block.get("used_percent")), _percent(block.get("floor_percent"))
    if used is None or floor is None or floor >= 100:
        raise MeasureError(where, f"{name}: weekly needs used_percent (0 or more) and floor_percent (0 to under 100)")
    return Weekly(used, floor, _instant(block.get("resets_at"), where, f"{name}: weekly.resets_at"))


def _reviewer(entry: object, taken: datetime, where: str, name: str) -> Said:
    fields = entry if isinstance(entry, dict) else {}
    state, cause = fields.get("state"), fields.get("cause", "")
    if state not in STATES:
        raise MeasureError(where, f"{name}: state is none of {', '.join(STATES)}")
    if cause != "" and not (isinstance(cause, str) and _CAUSE.fullmatch(cause)):
        raise MeasureError(where, f"{name}: cause is no short code (a-z, 0-9, _)")
    return Said(str(state), taken, str(cause), _weekly(fields.get("weekly"), where, name))


def stored(ctx: Context, machine: str) -> Stored | None:
    """The machine's stored result, whatever its age; ``None`` only when there is none."""
    path = ctx.home / FOLDER / f"{machine}.json"
    where = f"read {path}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:  # the type alone: an error's own text may quote the file
        raise MeasureError(where, f"not readable JSON ({type(exc).__name__})") from None
    entries = raw.get("reviewers") if isinstance(raw, dict) and raw.get("schema") == SCHEMA else None
    if not isinstance(entries, dict) or not entries:
        raise MeasureError(where, f"it is no result of schema {SCHEMA} that names a reviewer")
    taken = _instant(raw.get("taken_at"), where, "taken_at")
    if taken > ctx.now + AHEAD:
        raise MeasureError(where, f"it is dated {ctx.when(taken)}, after now")
    said: dict[str, Said] = {}
    for number, (name, entry) in enumerate(entries.items(), start=1):
        if not _REVIEWER.fullmatch(name):
            raise MeasureError(where, f"its reviewer {number} has no plain name")
        said[name] = _reviewer(entry, taken, where, f"its reviewer {number}")  # the key may be an account's name
    return Stored(taken, said)


def _last_comments(ctx: Context, number: object, count: int) -> list[dict[str, object]]:
    """The newest page of an issue's comments, where the last state stands; a page that ends short is refused."""
    if count == 0:
        return []
    page = (count - 1) // PAGE + 1
    path = f"repos/{ctx.repo}/issues/{number}/comments?per_page={PAGE}&page={page}"
    found = as_list(ctx.gh.json(path, jq=COMMENTS_JQ), path)
    if len(found) < count - (page - 1) * PAGE:
        raise MeasureError(f"gh api {path}", f"{len(found)} comment(s) on its last page, of {count} in all")
    return found


def _last_state(ctx: Context, issue: Mapping[str, object]) -> Said | None:
    """The last state written on one alert; ``None`` when no account with a role in the repository wrote one."""
    count = int(str(issue["comments"]))
    comments = _last_comments(ctx, issue["number"], count)
    texts = comments if count > PAGE else [issue, *comments]  # a page not read may hold a later state than the issue
    marks = [mark for text in texts if text.get("who") in WRITERS
             for mark in _STATE.findall(str(text.get("body") or ""))]
    if not marks:
        if count > PAGE:
            raise MeasureError(f"read issue #{issue['number']}", f"no state among the newest of its {count} comments")
        return None
    state, at = marks[-1]
    where = f"read issue #{issue['number']}"
    instant = datetime.min.replace(tzinfo=UTC) if at == "unknown" else _instant(at, where, "its last state")
    if instant > ctx.now + AHEAD:
        raise MeasureError(where, f"its last state is dated {ctx.when(instant)}, after now")
    return Said(state, instant)


def alerts(ctx: Context, unread: list[MeasureError]) -> dict[tuple[str, str], Said]:
    """``(runner, reviewer)`` to the last state of its open alert issue; ``unread`` gets the failure of each alert that
    could not be read, so that it hides none of the others."""
    path = ISSUES_PATH.format(repo=ctx.repo)
    answer = ctx.gh.json(path, jq=ISSUES_JQ)
    if not isinstance(answer, dict) or not isinstance(answer.get("listed"), int):
        raise MeasureError(f"gh api {path}", "expected an object with listed and issues")
    if answer["listed"] >= PAGE:
        raise MeasureError(f"gh api {path}", f"{answer['listed']} open issues fill its one page: the rest is not read")
    found: dict[tuple[str, str], Said] = {}
    for issue in as_list(answer.get("issues"), path):
        title = _TITLE.fullmatch(str(issue["title"]))
        try:
            said = _last_state(ctx, issue) if title is not None else None
        except MeasureError as exc:
            unread.append(exc)
            continue
        if title is not None and said is not None:
            key = (title["runner"], title["reviewer"])
            found[key] = newest(found.get(key), said)
    return found


def newest(one: Said | None, other: Said) -> Said:
    """The later word of two; an ``unknown`` never replaces what a machine or a review did show."""
    if one is None or one.state == UNKNOWN:
        return other
    return other if other.state != UNKNOWN and other.at > one.at else one
