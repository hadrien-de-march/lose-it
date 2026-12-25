"""Janitor Actions listings: plain, ETag-cacheable GETs followed by local filtering.

The heartbeat already sends plain GETs. This adapter preserves the janitor's
page/slurp/jq interface without passing cache-bypassing flags to the gh wrapper.
Nothing is emitted until every requested page has been validated.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

Read = Callable[[str], str]
Run = dict[str, object]
MAX_PAGES = 10000
#: UNVALIDATED: operational pause, not a strategy parameter. A status-filtered listing (?status=queued) counts the
#: runs in that state and lists them a moment later, so a run changing state in between makes the rows disagree with
#: total_count (hstack#4444, 5 failed janitor ticks on 2026-11-16). One re-read after this pause settles it.
COUNT_RACE_PAUSE_SECONDS = 2.0
#: The stderr prefix of a CountRace that survived its re-read. The janitor (ci-janitor-sweeps-gh-guard.sh,
#: janitor_is_count_race) matches this exact prefix to skip the listing for one tick instead of failing it.
COUNT_RACE_PREFIX = "gh_actions_listing: count race: "
#: The states a run enters and leaves; only a listing filtered on one can have its race explained.
LIVE_STATUSES = frozenset({"queued", "in_progress", "pending", "waiting", "requested"})
#: UNVALIDATED: operational bound, not a strategy parameter. The runs read one by one to explain a race, beyond the
#: rows the second read lacks; more churn than that is left unexplained (CountRace) instead of read run by run.
EXPLAIN_EXTRA_READS = 2
#: The stderr prefix of a count race that was explained and accepted (:func:`listing_pages`).
SETTLED_PREFIX = "gh_actions_listing: count race settled: "
#: A file each settled line is also appended to when set: a sweep discards a successful listing's stderr.
SETTLED_LOG_ENV = "HSTACK_LISTING_SETTLED_LOG"


class CountRace(ValueError):
    """The rows and ``total_count`` of one listing disagree: a read race, read again once before refusing.

    ``pages`` and ``total`` are set only for rows SHORT of ``total``, the one disagreement that may be explained.
    """

    def __init__(self, message: str, *, pages: list[object] | None = None, total: int | None = None) -> None:
        super().__init__(message)
        self.pages = pages
        self.total = total


def read_page(endpoint: str) -> str:
    """Read one page through the installed quota/cache wrapper, preserving failures."""
    result = subprocess.run(["gh", "api", endpoint], capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        raise ValueError(f"gh api {endpoint} exited {result.returncode}: {result.stderr.strip()}")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    return result.stdout


def listing_pages(endpoint: str, *, paginate: bool, read: Read = read_page,
                  pause: Callable[[float], None] = time.sleep) -> list[object]:
    """Enumerate complete pages or fail; no partial listing can authorize a mutation.

    A listing whose rows disagree with its ``total_count`` (:class:`CountRace`) is read again once, from page 1,
    after :data:`COUNT_RACE_PAUSE_SECONDS`. A second disagreement is accepted only when :func:`_explain` accounts
    for it with runs whose state changed, and refused otherwise. Every other refusal is never retried. The ETag
    wrapper revalidates each GET, so the re-read is GitHub's current answer.
    """
    try:
        return _complete_pages(endpoint, paginate=paginate, read=read)
    except CountRace as first:
        pause(COUNT_RACE_PAUSE_SECONDS)
        try:
            return _complete_pages(endpoint, paginate=paginate, read=read)
        except CountRace as second:
            return _settle_or_refuse(endpoint, first, second, read)


def _settle_or_refuse(endpoint: str, first: CountRace, second: CountRace, read: Read) -> list[object]:
    """Accept the second read when its shortfall is explained, naming the runs in one line; else raise CountRace.

    A read the explanation could not make keeps its error in the refusal, before the ``(read twice`` suffix the
    janitor matches, so a rate limit or an outage met there still reds the tick instead of passing for a race.
    """
    reads = f"(read twice, {COUNT_RACE_PAUSE_SECONDS:g}s apart; first read: {first})"
    try:
        settled = _explain(endpoint, first, second, read)
    except ValueError as failed:
        raise CountRace(f"{second}; not explained: {failed} {reads}") from second
    if settled is None:
        raise CountRace(f"{second} {reads}") from second
    pages, why = settled
    _report_settled(f"{SETTLED_PREFIX}{second} {reads}; {why}")
    return pages


def _explain(endpoint: str, first: CountRace, second: CountRace, read: Read) -> tuple[list[object], str] | None:
    """The second read's pages, completed, when its shortfall is explained by runs whose state changed; else None.

    Explained means all of this holds:

    * the listing is ``actions/runs`` filtered on a live ``status`` (:data:`LIVE_STATUSES`), and the second read's
      rows fell short of its ``total_count`` by a gap of at least one (rows over the total are never explained);
    * neither read lists one run twice (a page that shifted between two reads may have lost a row);
    * the runs that changed state are identified: (a) runs in that status that the second read does not list, from
      the newest page of the same listing without its status filter (GitHub lists a run there before its filtered
      listing does); (b) runs the first read listed and the second does not, each read by itself
      (``actions/runs/<id>``, at most the gap plus :data:`EXPLAIN_EXTRA_READS` of them, else unexplained): one
      still in that status is kind (a), one now in another state left the status between the two reads;
    * the gap is at most the number of runs of (a) and (b) together.

    Every run of kind (a) is ADDED to the last page, so no run known to be in that status is missing; a run that
    left is not. A run missing from both reads and the newest page cannot be told from one GitHub counts and never
    lists, so that gap stays a CountRace.
    """
    status = _live_status(endpoint)
    # A read with no pages is one whose rows exceeded its total: never explained, on either read.
    if status is None or first.pages is None or second.pages is None or second.total is None:
        return None
    listed, earlier = _run_rows(second.pages), _run_rows(first.pages)
    if listed is None or earlier is None:
        return None
    gap = second.total - len(listed)
    ids = {run["id"] for run in listed}
    newest = {run["id"]: run for run in _newest_runs(endpoint, read)}
    dropped = [run["id"] for run in earlier if run["id"] not in ids]
    unread = [run_id for run_id in dropped if run_id not in newest]
    if len(unread) > gap + EXPLAIN_EXTRA_READS:
        return None
    current = {**newest, **{run_id: _run(endpoint, run_id, read) for run_id in unread}}
    added = [run for run in newest.values() if run.get("status") == status and run["id"] not in ids]
    added += [current[run_id] for run_id in unread if current[run_id].get("status") == status]
    left = [current[run_id] for run_id in dropped if current[run_id].get("status") != status]
    if not 0 < gap <= len(added) + len(left):
        return None
    return _with_rows(second.pages, added), _why(status, gap, added, left)


def _complete_pages(endpoint: str, *, paginate: bool, read: Read) -> list[object]:
    """One read of every page of ``endpoint``; a count disagreement raises :class:`CountRace`."""
    parts = urlsplit(endpoint)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    size = int(query.get("per_page", "30"))
    if parts.scheme or parts.netloc or parts.fragment or "page" in query or not 1 <= size <= 100:
        raise ValueError(f"invalid Actions listing endpoint: {endpoint}")
    key = "jobs" if parts.path.endswith("/jobs") else "workflow_runs"
    pages: list[object] = []
    seen = 0
    for number in range(1, MAX_PAGES + 1):
        path = urlunsplit(("", "", parts.path, urlencode({**query, "page": number}), ""))
        node = json.loads(read(path))
        if not isinstance(node, dict) or not isinstance(node.get(key), list) or len(node[key]) > size:
            raise ValueError(f"gh api {path}: expected an object with at most {size} {key}")
        pages.append(node)
        seen += len(node[key])
        total = node.get("total_count")
        if total is not None and (type(total) is not int or total < 0):
            raise ValueError(f"gh api {path}: invalid total_count")
        if total is not None and seen > total:
            raise CountRace(f"gh api {path}: {seen} rows exceed total_count={total}")
        if not paginate or seen == total:
            return pages
        if len(node[key]) < size:
            if total is not None and seen < total:
                raise CountRace(f"gh api {path}: incomplete listing ({seen} of {total})", pages=pages, total=total)
            return pages
    raise ValueError(f"gh api {endpoint}: no last page after {MAX_PAGES} requests")


def _live_status(endpoint: str) -> str | None:
    """The live status an ``actions/runs`` listing is filtered on, or None when its race cannot be explained."""
    parts = urlsplit(endpoint)
    status = dict(parse_qsl(parts.query, keep_blank_values=True)).get("status")
    if not parts.path.endswith("/actions/runs") or status not in LIVE_STATUSES:
        return None
    return status


def _run_rows(pages: list[object]) -> list[Run] | None:
    """Every run row of ``pages``, or None when a row has no integer id or one run is listed twice."""
    rows: list[Run] = []
    for page in pages:
        page_rows = page.get("workflow_runs") if isinstance(page, dict) else None
        if not isinstance(page_rows, list):
            return None
        for row in page_rows:
            if not isinstance(row, dict) or type(row.get("id")) is not int:
                return None
            rows.append(row)
    return rows if len({row["id"] for row in rows}) == len(rows) else None


def _newest_runs(endpoint: str, read: Read) -> list[Run]:
    """The newest page of ``endpoint`` without its status filter, one GET; ValueError when it is not run rows."""
    parts = urlsplit(endpoint)
    query = {key: value for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key not in {"status", "per_page", "page"}}
    path = urlunsplit(("", "", parts.path, urlencode({**query, "per_page": 100, "page": 1}), ""))
    rows = _run_rows([json.loads(read(path))])
    if rows is None:
        raise ValueError(f"gh api {path}: expected workflow_runs rows with distinct integer ids")
    return rows


def _run(endpoint: str, run_id: object, read: Read) -> Run:
    """One run read by itself (``actions/runs/<id>``); ValueError when the answer is not that run."""
    path = f"{urlsplit(endpoint).path}/{run_id}"
    node = json.loads(read(path))
    if not isinstance(node, dict) or node.get("id") != run_id:
        raise ValueError(f"gh api {path}: expected the run {run_id}")
    return node


def _with_rows(pages: list[object], added: list[Run]) -> list[object]:
    """``pages`` with ``added`` appended to the rows of the last page; the earlier pages are kept as read."""
    last = pages[-1]
    if not isinstance(last, dict) or not isinstance(last.get("workflow_runs"), list):
        raise ValueError("the last page of an explained listing has no workflow_runs rows")
    return [*pages[:-1], {**last, "workflow_runs": [*last["workflow_runs"], *added]}]


def _why(status: str, gap: int, added: list[Run], left: list[Run]) -> str:
    """Name, on one line, the runs that explained a gap of ``gap`` rows."""
    named = [f"{run['id']} still {status}, not listed yet, added" for run in added]
    named += [f"{run['id']} left {status} (now {run.get('status')})" for run in left]
    return f"a gap of {gap} explained by runs that changed state: " + ", ".join(named)


def _report_settled(line: str) -> None:
    """Say on stderr which runs explained an accepted race, and append it to :data:`SETTLED_LOG_ENV` when set.

    The log is opened without following a link and without blocking (a FIFO with no reader fails at once with
    ENXIO instead of hanging the tick), and anything but a regular file is refused, naming the path, before a
    byte is written.
    """
    print(line, file=sys.stderr)
    target = os.environ.get(SETTLED_LOG_ENV, "")
    if target:
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(target, flags, 0o600), "a", encoding="utf-8") as log:
            if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
                raise ValueError(f"the settled count-race log {target} is not a regular file; nothing was written")
            log.write(line + "\n")


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["api"])
    parser.add_argument("endpoint")
    parser.add_argument("--method", "-X", choices=["GET"], default="GET")
    parser.add_argument("--paginate", action="store_true")
    parser.add_argument("--slurp", action="store_true")
    parser.add_argument("--jq", "-q")
    parser.add_argument("-f", "-F", "--field", "--raw-field", action="append", default=[])
    args = parser.parse_args(argv)
    if args.slurp and (args.jq or not args.paginate):
        parser.error("--slurp needs --paginate and cannot be combined with --jq")
    return args


def _endpoint(args: argparse.Namespace) -> str:
    parts = urlsplit(args.endpoint)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    for field in args.field:
        key, separator, value = field.partition("=")
        if not separator or not key or value.startswith("@"):
            raise ValueError(f"unsupported Actions query field: {key}")
        query[key] = value
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def main(argv: list[str] | None = None, *, read: Read = read_page,
         pause: Callable[[float], None] = time.sleep) -> int:
    """Preserve gh's output shapes while keeping every network request cacheable."""
    args = _arguments(argv)
    try:
        pages = listing_pages(_endpoint(args), paginate=args.paginate, read=read, pause=pause)
        output = json.dumps(pages) if args.slurp else "\n".join(json.dumps(page) for page in pages)
        if args.jq:
            result = subprocess.run(["jq", "-rc", args.jq], input=output, capture_output=True,
                                    text=True, timeout=60, check=False)
            if result.returncode:
                raise ValueError(f"Actions listing jq failed: {result.stderr.strip()}")
            output = result.stdout
        print(output, end="" if output.endswith("\n") else "\n")
        return 0
    except CountRace as exc:
        print(f"{COUNT_RACE_PREFIX}{exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"gh_actions_listing: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
