"""``merge_flow`` section, row ``merge_flow_dirty``: each conflicting open PR with its age and owner, from its notice.

Programme loseit-reference-2026-12, row b4b (inventory row a16), ported from the reference consumer's merge-flow board.
GitHub runs no ``pull_request`` workflow on a PR that conflicts with its base, so such a PR gets no CI, no ``quality``
and no Agent Review, and nothing on the board said why. The merge janitor's conflict step
(``merge_janitor_conflicts.py``, running ``conflict_notify.py``, row b4a) computes since when each head conflicts and
who owns it, and writes that on the PR as ONE notice comment, edited in place. This row reads those notices back,
never recomputing them: the notice is the one place the facts live.

* PASS: no open PR conflicts (and every mergeability is settled).
* WARN: at least one conflicts. The evidence holds one line per conflicting PR: its age, since when (in
  ``merge_janitor.timezone``), the owner and the room member told, the files; or, for a head with no conflicting
  notice yet, that it has none and which step posts one (past the notifier's ``min_age_minutes`` plus a tick, a
  missing notice means the step is not running).
* UNMEASURED: no conflict, but GitHub had not settled some PR's mergeability; they are named.
* NA: this checkout ships no conflict notifier (the ``scripts`` group's ``conflict_notice.py`` and
  ``conflict_notify_config.py``), or ``conflict_notify.enabled`` is false.
* UNKNOWN: an unreadable listing, comment read, notice or `.hstack.yaml`.

Only the janitor account's comments count (``repo.github_login``, else the owner part of ``repo.github``, read by
``conflict_notify_config`` exactly as the notifier reads it): anyone can type the marker. A legacy marker of the
consumer's own earlier notifier is read too (``conflict_notice.MARKER_OPENING``). Reads: one listing call per 100 open
PRs (cached :data:`TTL_LIVE_SECONDS`), then one call per :data:`BATCH` conflicting PRs for their newest
:data:`COMMENTS` comments, and one more per page back for a PR whose newest page holds no notice (the notice is
edited in place, so newer comments can push it off the first page); kept as the parsed notices only, never the
comment bodies.
"""

from __future__ import annotations

import importlib
import json
from dataclasses import asdict
from datetime import datetime
from types import ModuleType
from typing import Final

from check_platform.context import TTL_LIVE_SECONDS, Context, guarded
from check_platform.reviews_listing import as_object, nodes_and_cursor, objects
from check_platform.rows import MeasureError, Row, Status

SECTION: Final = "merge_flow"
ROW: Final = "merge_flow_dirty"
TARGET: Final = "no conflicting open PR; each conflicting one carries a notice naming its age and owner"
#: Comments read per page, newest first. The notice is edited in place, so once newer comments push it off the
#: first page the read goes back page by page until it finds one (never by widening this).
COMMENTS: Final = 50
#: Conflicting PRs per comment query.
BATCH: Final = 20
#: Comment pages read back per PR while it shows no notice; more is refused, never cut.
MAX_COMMENT_PAGES: Final = 20
#: Pages of 100 open PRs the listing may read; more is refused, never cut.
MAX_PAGES: Final = 20
SETTLED: Final = ("MERGEABLE", "CONFLICTING")
NOTIFIER: Final = "scripts/merge_janitor_conflicts.py (the merge janitor tick's conflict step)"
MODULES: Final = ("conflict_notice", "conflict_notify_config")
CONFIG_NAME: Final = ".hstack.yaml"
LISTING: Final = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $after) {
      nodes { number headRefOid mergeable }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
PR = dict[str, object]


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: build(ctx))


def _na(value: str) -> Row:
    return Row(ROW, SECTION, Status.NA, value, "no target: this repository runs no conflict notifier")


def build(ctx: Context) -> Row:
    """The row, or NA when the notifier is absent or off; a broken `.hstack.yaml` raises (UNKNOWN)."""
    try:
        cn, ncfg = (importlib.import_module(name) for name in MODULES)
    except ModuleNotFoundError as exc:
        return _na(f"this checkout ships no conflict notifier ({exc}); its `scripts` group carries it")
    config_error: type[Exception] = ncfg.NotifyConfigError
    try:
        settings = ncfg.load(ctx.repo_root / CONFIG_NAME)
    except config_error as exc:
        raise MeasureError(f"read {CONFIG_NAME} conflict_notify", str(exc)) from exc
    if not settings.enabled:
        return _na("conflict_notify.enabled is false in .hstack.yaml: the notifier is off")
    return grade(ctx, cn, str(settings.janitor_login), str(settings.timezone))


def open_prs(ctx: Context) -> list[PR]:
    """Every open PR's number, head and mergeability; a listing past :data:`MAX_PAGES` pages is refused."""
    owner, name = ctx.repo.split("/", 1)
    prs: list[PR] = []
    after: dict[str, str] = {}
    for _ in range(MAX_PAGES):
        answer = ctx.gh.graphql(LISTING, {"owner": owner, "name": name, **after}, ttl=TTL_LIVE_SECONDS)
        repository = as_object(as_object(as_object(answer, "answer").get("data"), "data").get("repository"),
                               "repository")
        nodes, cursor = nodes_and_cursor(repository.get("pullRequests"), "open PR listing")
        prs += nodes
        if cursor is None:
            return prs
        after = {"after": cursor}
    raise MeasureError("gh api graphql", f"more than {MAX_PAGES * 100} open PRs; the listing is refused, never cut")


def _fields(numbers: list[int], cursors: dict[int, str]) -> str:
    """The aliased comment reads; a PR in ``cursors`` reads the page BEFORE its cursor, not the newest one."""
    fields = []
    for n in numbers:
        before = f",before:{json.dumps(cursors[n])}" if n in cursors else ""
        fields.append(f"p{n}:pullRequest(number:{n}){{comments(last:{COMMENTS}{before})"
                      "{pageInfo{hasPreviousPage startCursor} nodes{body author{login}}}}")
    return " ".join(fields)


def _read_page(ctx: Context, numbers: list[int], cursors: dict[int, str]) -> dict[str, object]:
    owner, name = ctx.repo.split("/", 1)
    query = f"query{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{{_fields(numbers, cursors)}}}}}"
    answer = ctx.gh.graphql_uncached(query, {})
    return as_object(as_object(as_object(answer, "answer").get("data"), "data").get("repository"), "repository")


def _earlier_cursor(n: int, node: object, cursors: dict[int, str]) -> str | None:
    """The cursor of PR ``n``'s previous comment page, or None on its first; a page that does not say is refused."""
    comments = as_object(as_object(node, f"PR #{n}").get("comments"), f"PR #{n} comments")
    info = as_object(comments.get("pageInfo"), f"PR #{n} comments.pageInfo")
    more = info.get("hasPreviousPage")
    if not isinstance(more, bool):
        raise MeasureError("conflict notices", f"PR #{n}: pageInfo.hasPreviousPage is {more!r}; the read may be partial")
    if not more:
        return None
    cursor = info.get("startCursor")
    if not isinstance(cursor, str) or not cursor or cursor == cursors.get(n):
        raise MeasureError("conflict notices", f"PR #{n}: invalid previous-page cursor {cursor!r}")
    return cursor


def _newest(cn: ModuleType, n: int, node: object, login: str) -> dict[str, object] | None:
    """PR ``n``'s newest notice written by ``login``, as a dict; another author's marker is skipped, never parsed."""
    newest = None
    for comment in objects(as_object(node, f"PR #{n}").get("comments"), f"PR #{n} comments"):
        author = comment.get("author")
        if not isinstance(author, dict) or author.get("login") != login:
            continue
        try:
            notice = cn.parse(str(comment.get("body", "")))
        except ValueError as exc:
            raise MeasureError("conflict notice", f"PR #{n}: {exc}") from exc
        newest = notice if notice is not None else newest
    return {**asdict(newest), "files": list(newest.files)} if newest is not None else None


def _batch_notices(ctx: Context, cn: ModuleType, batch: list[int], login: str) -> dict[str, dict[str, object] | None]:
    """The newest notice of each PR of ``batch``; a PR with none on its newest comments reads earlier pages."""
    found: dict[str, dict[str, object] | None] = {}
    cursors: dict[int, str] = {}
    for _ in range(MAX_COMMENT_PAGES):
        repository = _read_page(ctx, batch, cursors)
        pending: list[int] = []
        for n in batch:
            node = repository.get(f"p{n}")
            found[str(n)] = _newest(cn, n, node, login)
            cursor = _earlier_cursor(n, node, cursors)
            if found[str(n)] is None and cursor is not None:
                cursors[n] = cursor
                pending.append(n)
        batch = pending
        if not batch:
            return found
    raise MeasureError("conflict notices", f"PRs {batch}: no notice within {MAX_COMMENT_PAGES} comment pages; refused")


def notices(ctx: Context, cn: ModuleType, dirty: list[PR], login: str) -> dict[str, dict[str, object] | None]:
    """The newest janitor notice of each conflicting PR, by number (None: it has none); cached as notices only."""
    numbers = sorted(int(str(p["number"])) for p in dirty)

    def produce() -> object:
        found: dict[str, dict[str, object] | None] = {}
        for start in range(0, len(numbers), BATCH):
            found.update(_batch_notices(ctx, cn, numbers[start:start + BATCH], login))
        return found

    key = f"conflict-notices:v1:{login}:" + ",".join(f"{p['number']}@{p['headRefOid']}" for p in dirty)
    cached = ctx.gh.remember(key, TTL_LIVE_SECONDS, produce) if numbers else {}
    if not isinstance(cached, dict):
        raise MeasureError("conflict notices", f"the cached notices are not an object: {type(cached).__name__}")
    return cached


def evidence(cn: ModuleType, pr: PR, notice: dict[str, object] | None, now: datetime, tz: str) -> str:
    """One line: age, since, owner, files for this head; or the missing notice named."""
    number, head = pr.get("number"), str(pr.get("headRefOid", ""))
    if notice is None or notice.get("head") != head or notice.get("state") != cn.CONFLICTING:
        return (f"#{number}: conflicting; NO conflict notice for head {head[:8]} yet ({NOTIFIER} posts one once the "
                "conflict is older than conflict_notify.min_age_minutes)")
    since = str(notice["since"])
    age = cn.age_text((now - datetime.fromisoformat(since)).total_seconds())
    files = ", ".join(str(f) for f in notice.get("files") or []) or "(git named no file)"
    return (f"#{number}: conflicting {age} (since {cn.local(since, tz)}); owner {notice.get('owner')} -> "
            f"@{notice.get('member')} (room {notice.get('room')}); files: {files}")


def grade(ctx: Context, cn: ModuleType, login: str, tz: str) -> Row:
    prs = open_prs(ctx)
    dirty = [p for p in prs if p.get("mergeable") == "CONFLICTING"]
    unsettled = [f"#{p.get('number')}" for p in prs if p.get("mergeable") not in SETTLED]
    found = notices(ctx, cn, dirty, login)
    lines = tuple(evidence(cn, p, found.get(str(p["number"])), ctx.now, tz) for p in dirty)
    value = f"{len(dirty)} conflicting of {len(prs)} open PRs"
    if unsettled:
        value += f"; mergeability not yet computed by GitHub for {', '.join(unsettled)}"
    if dirty:
        missing = [line.split(":", 1)[0] for line in lines if "NO conflict notice" in line]
        action = ("ask each named owner to merge the base into the branch and fix the listed files (no CI, quality or "
                  "Agent Review runs until then)")
        if missing:
            action += f"; no notice on {', '.join(missing)}: check {NOTIFIER} in the merge janitor log"
        return Row(ROW, SECTION, Status.WARN, value, TARGET, lines, action)
    if unsettled:
        return Row(ROW, SECTION, Status.UNMEASURED, value, TARGET, (),
                   "rerun the board in a minute: GitHub computes a PR's mergeability lazily after a push")
    return Row(ROW, SECTION, Status.PASS, value, TARGET)
