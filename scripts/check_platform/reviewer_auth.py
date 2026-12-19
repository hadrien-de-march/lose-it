"""Section ``reviewer_auth`` (hstack#6072): a reviewer rung skipped because its login is dead, with the fix to run.

THE EVIDENCE IS THE REVIEW'S OWN. When the codex weekly-headroom gate skips a rung for a dead credential (``http_401``:
the access token expired and its refresh was refused, or still answered 401; ``auth_missing``; ``auth_malformed``),
``agent-review.sh``'s ``report_reviewer_credential_health`` opens, or refreshes in place, ONE rolling issue per rung
and cause, titled ``Reviewer credential dead: <rung> (<cause>)`` and labelled :data:`LABEL`. Every later review that
still sees the dead login rewrites its body: ``Gate said: <the gate's line>``, ``Last seen: <time> on runner
`<runner>```. So the newest review run that skipped the rung is the issue's body, and this row reads it: one REST
listing, no second check.

* FAIL: an open such issue. The row names the rung, the cause, when and on which runner it was last seen, the box
  (the ``linux_runners.pool.guest_boxes`` entry of ``.hstack.yaml`` whose name starts the runner's name) and the
  operator's re-login command, ``ssh -t <box> 'sudo -u <account> -H codex login --device-auth'``. The account is the
  one the gate's own re-login hint names, else the owner of the CODEX_HOME (its parent directory's name).
* PASS: no open credential issue. NA never: a repository with no such issue has every rung's login alive as far as
  its reviews saw.

Since hstack#6072 the gate refreshes an expired token itself, so a FAIL means the refresh token was refused too: only
the operator's re-login heals it. Close the issue after the re-login; a review that still sees the dead login
re-opens a fresh one.
"""

from __future__ import annotations

import re
from pathlib import Path

from check_platform.context import Context, guarded, parse_instant
from check_platform.rows import MeasureError, Row, Status

SECTION = "reviewer_auth"
ROW = "reviewer_credentials"
#: ``agent-review.sh``'s ``REVIEWER_CREDENTIAL_HEALTH_LABEL`` default.
LABEL = "reviewer-health"
TARGET = "no reviewer rung skipped for a dead login (no open 'Reviewer credential dead' issue)"
ISSUES_PATH = "repos/{repo}/issues?labels=" + LABEL + "&state=open&per_page=100"
ISSUES_JQ = "[.[] | select(.pull_request == null) | {number, title, body, html_url}]"
_TITLE = re.compile(r"^Reviewer credential dead: (?P<rung>\S+) \((?P<cause>[a-z0-9_]+)\)$")
_RUNNER = re.compile(r"Last seen: (?P<at>\S+) on runner `(?P<runner>[^`]+)`")
_HOME = re.compile(r"at CODEX_HOME `(?P<home>[^`]+)`")
_ACCOUNT = re.compile(r"sudo -u (?P<account>[\w.-]+) -H codex login")
CONFIG_NAME = ".hstack.yaml"


def _guest_boxes(repo_root: Path) -> list[tuple[str, str]]:
    """``(name, ssh host)`` of every ``linux_runners.pool.guest_boxes`` entry; none without the block."""
    path = repo_root / CONFIG_NAME
    if not path.is_file():
        return []
    import yaml

    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise MeasureError(f"read {path}", f"not readable YAML ({type(exc).__name__})") from None
    runners = doc.get("linux_runners") if isinstance(doc, dict) else None
    pool = runners.get("pool") if isinstance(runners, dict) else None
    boxes = pool.get("guest_boxes") if isinstance(pool, dict) else None
    return [(str(box["name"]), str(box["host"])) for box in boxes or []
            if isinstance(box, dict) and box.get("name") and box.get("host")]


def _box(runner: str, boxes: list[tuple[str, str]]) -> str:
    """The ssh host of the box running ``runner``: the longest declared box name that starts the runner's name."""
    owners = sorted((box for box in boxes if runner == box[0] or runner.startswith(box[0] + "-")),
                    key=lambda box: len(box[0]), reverse=True)
    return owners[0][1] if owners else f"<the host of runner {runner}>"


def _account(body: str) -> str:
    named = _ACCOUNT.search(body)
    if named is not None:
        return named.group("account")
    home = _HOME.search(body)
    return Path(home.group("home")).parent.name if home is not None else "<the account that owns CODEX_HOME>"


def _finding(ctx: Context, issue: dict[str, object], boxes: list[tuple[str, str]]) -> tuple[str, str] | None:
    """``(value part, action part)`` of one open credential issue; None for another issue under the label."""
    title = _TITLE.match(str(issue.get("title") or ""))
    if title is None:
        return None
    body = str(issue.get("body") or "")
    seen = _RUNNER.search(body)
    runner = seen.group("runner") if seen is not None else "an unnamed runner"
    command = f"ssh -t {_box(runner, boxes)} 'sudo -u {_account(body)} -H codex login --device-auth'"
    where = "runner unnamed" if seen is None else f"last seen {ctx.when(parse_instant(seen.group('at')))} on {runner}"
    value = f"#{issue.get('number')} {title.group('rung')} ({title.group('cause')}), {where}"
    return value, f"{command}, then close #{issue.get('number')}"


def _row(ctx: Context) -> Row:
    path = ISSUES_PATH.format(repo=ctx.repo)
    answer = ctx.gh.json(path, jq=ISSUES_JQ)
    if not isinstance(answer, list) or not all(isinstance(item, dict) for item in answer):
        raise MeasureError(path, f"expected a list of issues, got {str(answer)[:200]}")
    boxes = _guest_boxes(ctx.repo_root)
    found = [item for issue in answer if (item := _finding(ctx, issue, boxes)) is not None]
    if not found:
        return Row(ROW, SECTION, Status.PASS, f"no open '{LABEL}' credential issue", TARGET, (path,))
    return Row(ROW, SECTION, Status.FAIL, "; ".join(value for value, _ in found)[:400], TARGET, (path,),
               action="operator re-login (only he can): " + "; ".join(action for _, action in found))


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx))
