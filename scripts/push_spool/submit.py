"""``submit``: write one request for the commit a worktree is on. It is the agent's last step, so it refuses, before the
agent ends, what would leave the commit unpushed: a wrong branch, an origin that is another repository, a commit other
than the one ``--head`` names, one that origin's branch has moved past, a title or body the agent may not post itself,
a body whose ``Sections:`` line nothing can read, an unknown member, or a spool nothing ticks.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final

from .config import Repo
from .processes import Runner
from .pushing import (
    NoResult,
    Refused,
    check_repository,
    contains,
    git,
    origin_head,
    refuse_protected,
    refuse_text,
)
from .store import (
    DEFAULT_BASE,
    IDENTITY_VARIABLES,
    Request,
    Spool,
    SpoolError,
    file_name,
    parse_stamp,
    read_object,
    utc_stamp,
    write_request,
)

#: The service ticks every minute; past this the submitter is told that nobody would push the commit.
TICK_LATE_SECONDS: Final = 900


@dataclass(frozen=True)
class Order:
    """What ``submit`` was asked."""

    worktree: Path
    branch: str
    session: str
    pr: int | None = None
    title: str | None = None
    body: Path | None = None
    review_json: Path | None = None
    base: str | None = None
    ruling: str | None = None
    notify: str | None = None
    #: The one commit that may be queued, in full: what the submitter tested. Without it, the worktree's HEAD.
    head: str | None = None


def last_tick(spool: Spool) -> datetime | None:
    if not spool.tick_path.exists():
        return None
    return parse_stamp(str(read_object(spool.tick_path).get("at")), str(spool.tick_path))


def check_service(spool: Spool, now: datetime) -> None:
    last = last_tick(spool)
    if last is not None and now - last <= timedelta(seconds=TICK_LATE_SECONDS):
        return
    since = "no tick has ever run" if last is None else f"the last tick ran at {utc_stamp(last)}"
    raise SpoolError(f"nothing would push this commit: {since} in {spool.root}. Push it yourself with "
                     "scripts/pr-push.sh, or have a person start the service: python3 scripts/push_spool job install")


def check_ruling(ruling: str, repo: Repo) -> str:
    """The comment a request that starts first carries out: one on this repository, nothing else."""
    form = f"https://github.com/{repo.github}/(issues|pull)/<number>#issuecomment-<id>"
    shape = rf"https://github\.com/{re.escape(repo.github)}/(?:issues|pull)/[1-9][0-9]*#issuecomment-[1-9][0-9]*"
    if not re.fullmatch(shape, ruling):
        raise SpoolError(f"--priority {ruling!r} is not the URL of a decision comment, {form}")
    return ruling


def _check_order(order: Order, run: Runner) -> None:
    if not order.worktree.is_absolute() or not order.worktree.is_dir():
        raise SpoolError(f"--worktree {order.worktree} must be an existing folder, given as an absolute path")
    if not order.session.strip():
        raise SpoolError("--session is empty: nobody could be told what became of the push")
    if order.pr is None and not ((order.title or "").strip() and order.body):
        raise SpoolError("a new pull request needs --title and --body-file (or name the open one with --pr)")
    if order.pr is not None and order.base is not None:
        raise SpoolError(f"--base is for a new pull request; PR #{order.pr} keeps its own")
    if order.body is not None and not order.body.is_file():
        raise SpoolError(f"--body-file {order.body} does not exist")
    if order.review_json is not None and not order.review_json.is_absolute():
        raise SpoolError(f"--review-json {order.review_json} must be an absolute path: the worker runs elsewhere")
    if order.head is not None and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", order.head):
        raise SpoolError(f"--head {order.head!r} is not a full commit id: give what `git rev-parse HEAD` prints")
    refuse_protected(order.branch, order.base or DEFAULT_BASE)
    current = git(run, order.worktree, "rev-parse", "--abbrev-ref", "HEAD")
    if current != order.branch:
        raise SpoolError(f"the worktree {order.worktree} is on {current}, not on --branch {order.branch}")


def _declare_base(order: Order, run: Runner, body: Path | None) -> None:
    """The branch declares a new pull request's base, for a push by hand. ``body``, the copy kept, goes when it cannot.

    Called once nothing can refuse the order any more, so a refused one leaves no setting."""
    from pr_push_base_ref import DECLARED_BASE_KEY  # scripts/, only when a base is given

    if order.base is None:
        return
    try:
        git(run, order.worktree, "config", f"branch.{order.branch}.{DECLARED_BASE_KEY}", order.base)
    except (Refused, NoResult) as exc:
        if body is not None:
            body.unlink(missing_ok=True)
        raise SpoolError(str(exc)) from exc


def _commits(order: Order, run: Runner) -> tuple[str, str]:
    """(the worktree's HEAD, the commit origin's branch holds), refused when the first does not contain the second."""
    head = git(run, order.worktree, "rev-parse", "HEAD")
    if order.head is not None and head != order.head:  # the commit read here is the one queued
        raise SpoolError(f"the worktree {order.worktree} is on {head}, not on --head {order.head}: nothing is queued")
    held = origin_head(run, order.worktree, order.branch)
    if held and not contains(run, order.worktree, held, head):
        raise SpoolError(f"origin's {order.branch} holds {held}, which {head} does not contain: take it in, then "
                         "submit again (the spool never forces a push)")
    return head, held


def _checked(order: Order, repo: Repo, run: Runner) -> tuple[str, str]:
    """What :func:`_commits` reads of an order the spool takes; any other raises, and nothing is written."""
    _check_order(order, run)
    check_repository(run, order.worktree, repo.github)
    if order.base is not None and not origin_head(run, order.worktree, order.base):
        raise SpoolError(f"--base {order.base}: origin has no such branch")
    return _commits(order, run)


def check(order: Order, repo: Repo, run: Runner) -> None:
    """Refuse what :func:`submit` would refuse now, and leave nothing behind."""
    try:
        _checked(order, repo, run)
    except (Refused, NoResult) as exc:
        raise SpoolError(str(exc)) from exc
    with TemporaryDirectory() as folder:  # judged as submit judges it: a copy under a plain name
        _kept_body(order, Path(folder) / "body.md")


def _refuse_unread_sections(body: Path | None) -> None:
    """Refuse a body with a ``Sections:`` line that its one grammar cannot read.

    The review takes from that line which sections of a theme tracker the follow-up answers. From a line it cannot read
    it grades none of them, so the review is spent and the sections stay open."""
    from _deferral_theme_close import declared_sections  # scripts/, only for a real body

    if body is None:
        return
    try:
        declared_sections(body.read_text(encoding="utf-8"))
    except ValueError as exc:  # the grammar's own refusal, bytes that are no UTF-8, or a number too long for Python
        raise Refused(f"the body cannot be read: {exc}") from exc


def _kept_body(order: Order, copy: Path) -> Path | None:
    """The body copied to ``copy``. The title and that copy are judged: no copy stays of a refused one."""
    if order.body is not None:
        shutil.copyfile(order.body, copy)
    kept = None if order.body is None else copy
    try:
        refuse_text(order.title, kept)
        _refuse_unread_sections(kept)
    except Refused as exc:
        copy.unlink(missing_ok=True)
        raise SpoolError(str(exc)) from exc
    return kept


def submit(spool: Spool, order: Order, repo: Repo, run: Runner, now: datetime,
           env: Mapping[str, str] | None = None) -> Request:
    """Check the order and write its request; the submitted commit is the worktree's HEAD at this moment."""
    try:
        head, held = _checked(order, repo, run)
    except (Refused, NoResult) as exc:
        raise SpoolError(str(exc)) from exc
    stamp = f"{now.astimezone(UTC):%Y%m%dT%H%M%SZ}"
    request_id = f"{stamp}-{file_name(order.branch)}-{secrets.token_hex(3)}"
    spool.ensure()
    body = _kept_body(order, spool.folder("bodies") / f"{request_id}.md")
    _declare_base(order, run, body)
    source = os.environ if env is None else env
    request = Request(
        id=request_id, created_at=utc_stamp(now), owner_session=order.session, worktree=str(order.worktree),
        branch=order.branch, expected_head=head, origin_head=held, pr=order.pr, title=order.title,
        body_file=str(body) if body else None, review_json=str(order.review_json) if order.review_json else None,
        base=order.base or DEFAULT_BASE, ruling=order.ruling, notify=order.notify,
        identity={name: source[name] for name in IDENTITY_VARIABLES if source.get(name)})
    write_request(spool, request)
    return request
