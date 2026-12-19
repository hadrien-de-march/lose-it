"""One shared, TTL-cached listing of a repository's OPEN ``deferred-medium`` trackers, read through the REST issues
LIST endpoint, never GitHub's issue SEARCH.

BEFORE: every deferral, dedup check and watchdog sweep asked GitHub's issue search for "this exact title" or "this
head SHA in a body". Search has its own limit, 30 requests a minute per user. On 2026-12-19 ~02:40 Paris about twenty
agents and the merge retry loops of one consumer starved it ("API rate limit already exceeded") in bursts while the
core quota still read 4,047 of 5,000 left, which blocked every deferral, dedup check and merge preflight there. Search
also lags its index: a tracker filed seconds before was not found and was filed again (hstack#5721, hstack#6668).

NOW the deferral path lists the open trackers by label (``repos/<repo>/issues?labels=deferred-medium&state=open``,
every page) and matches title or body locally. :func:`open_trackers` keeps that listing per repository in a file
under ``$HSTACK_TRACKER_LISTING_DIR`` (default ``~/.hstack/tracker-listing``) for :data:`LISTING_TTL_SECONDS`, under
an exclusive ``fcntl`` lock, so N callers inside the TTL make ONE listing. A caller about to FILE a tracker passes
``fresh=True``: it re-lists under its filing claim and never trusts the cache, and its listing refreshes the cache for
the others. :func:`invalidate` drops the cache after this host writes a tracker.

Each refresh is CONDITIONAL: every page is asked with the ``ETag`` it was last read with, and GitHub's ``304 Not
Modified``, exact and free of the core limit, keeps the cached page. Fail loud: an unreadable, empty or malformed
answer, a status other than 200 or 304, or a listing past :data:`MAX_PAGES` pages raises
:class:`TrackerListingError`, which each caller turns into its own refusal with :func:`refusals_as`; "could not list"
is never read as "no tracker", which files a duplicate. Throttles are
retried by the caller's runner (``gh_backoff``: ``Retry-After``, then a bounded schedule, then a refusal naming the
limit, hstack#6433), and a refused listing writes no cache. Stdlib only.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import NoReturn

GhRunner = Callable[[Sequence[str]], str]

TRACKER_LABEL = "deferred-medium"
#: How long a listing answers every caller of this host before one of them lists again (seconds).
LISTING_TTL_SECONDS = 60.0
TTL_ENV = "HSTACK_TRACKER_LISTING_TTL_SECONDS"
CACHE_DIR_ENV = "HSTACK_TRACKER_LISTING_DIR"
#: How long a caller waits for another caller's listing before refusing, naming the lock (seconds). ``flock`` dies
#: with its holder, so a crashed holder never leaves a stale lock; this only bounds a holder stuck in a hung call.
LOCK_WAIT_SECONDS = 300.0
#: Rows per REST page, and how many pages a listing may run to before it is refused rather than trusted whole.
PER_PAGE = 100
MAX_PAGES = 50
#: The most rows a listing can hold before it is refused: the window the identity pass reports a full page against.
MAX_LISTED = MAX_PAGES * PER_PAGE
#: gh's stderr for a ``304 Not Modified`` answer to ``If-None-Match`` (it exits 1 and prints no body).
_NOT_MODIFIED = re.compile(r"\bHTTP 304\b")


class TrackerListingError(RuntimeError):
    """The listing could not be read whole: never "no tracker"."""


def _refuse(message: str) -> NoReturn:
    raise TrackerListingError(message)


@contextmanager
def refusals_as(error: type[Exception]) -> Iterator[None]:
    """Re-raise a :class:`TrackerListingError` as the caller's own refusal *error* (``OrchestrateDeferError`` on the
    deferral path, which loads this module, so this module cannot import it)."""
    try:
        yield
    except TrackerListingError as exc:
        raise error(str(exc)) from exc


def page_args(repo: str, page: int, etag: str | None = None) -> list[str]:
    """One REST page of the listing, with its headers (``--include``: the ``ETag``), conditional on *etag*."""
    url = f"repos/{repo}/issues?labels={TRACKER_LABEL}&state=open&per_page={PER_PAGE}&page={page}"
    return ["api", url, "--include", *(["-H", f"If-None-Match: {etag}"] if etag else [])]


def ttl_seconds() -> float:
    """:data:`LISTING_TTL_SECONDS`, or ``$HSTACK_TRACKER_LISTING_TTL_SECONDS``; a malformed value refuses."""
    raw = os.environ.get(TTL_ENV, "").strip()
    if not raw:
        return LISTING_TTL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        _refuse(f"${TTL_ENV}={raw!r} is not a number of seconds")
    if value < 0:
        _refuse(f"${TTL_ENV}={raw!r} is negative")
    return value


def cache_path(repo: str) -> Path:
    """The cache file of *repo*: its readable name plus a digest, so two repositories never share one."""
    root = Path(os.environ.get(CACHE_DIR_ENV) or Path.home() / ".hstack" / "tracker-listing")
    digest = hashlib.sha256(repo.encode()).hexdigest()[:16]
    return root / f"{repo.replace('/', '__')}.{digest}.json"


def open_trackers(run_gh: GhRunner, *, repo: str, fresh: bool = False) -> list[dict[str, object]]:
    """Every OPEN ``deferred-medium`` issue of *repo*, oldest first, as ``number``, ``title``, ``state`` (``OPEN``),
    ``body``, ``labels`` and ``updated_at``. Answered from the cache while it is younger than the TTL, unless
    *fresh*, which lists live (a filing path, under its claim) and refreshes the cache. A refresh revalidates each
    cached page with its ``ETag``: GitHub's ``304 Not Modified`` is exact and does not count against the core limit."""
    path = cache_path(repo)
    with _locked(path):
        cached = _cached_pages(path, repo)
        if cached is not None and not fresh and 0 <= time.time() - cached[0] < ttl_seconds():
            return _rows_of(cached[1])
        pages = _listed_pages(run_gh, repo, cached[1] if cached is not None else [])
        _write_cache(path, repo, pages)
        return _rows_of(pages)


def titled_numbers(rows: Sequence[Mapping[str, object]], title: str) -> list[int]:
    """The listed rows titled exactly *title*, oldest first."""
    return sorted(int(str(row["number"])) for row in rows if row.get("title") == title)


#: A per-parent tracker title names its parent last (``Deferred MEDIUM findings from #<parent>``).
_PARENT_OF_TITLE = re.compile(r"\bfindings from #(\d+)$")


def filing_title_numbers(run_gh: GhRunner, *, repo: str, title: str) -> list[int]:
    """Every OPEN issue titled exactly *title*, oldest first, for a caller about to FILE one: the live listing,
    plus, for a per-parent title, the OPEN issues of that title its parent's timeline cross-references whatever
    their label (a legacy ``codex:fix`` tracker, a mislabelled one), which the title search found and the reuse
    path re-labels (hstack#1691). One extra REST read per filing, never a search."""
    numbers = set(titled_numbers(open_trackers(run_gh, repo=repo, fresh=True), title))
    parent = _PARENT_OF_TITLE.search(title)
    if parent is not None:
        references = parent_references(run_gh, repo=repo, title=title, parent=int(parent.group(1)))
        numbers.update(number for number, state in references if state == "OPEN")
    return sorted(numbers)


def parent_references(run_gh: GhRunner, *, repo: str, title: str, parent: int) -> list[tuple[int, str]]:
    """``(number, STATE)`` of every issue of *repo* titled exactly *title*, OPEN or CLOSED, that cross-references
    parent #*parent*, newest first: ONE read of the parent's timeline, every page (a tracker's parent link or a
    section's ``## Parent #<pr>`` heading is such a reference). Pull requests and other repositories are left out;
    an unreadable or malformed answer refuses."""
    where = f"the timeline of {repo}#{parent}"
    raw = run_gh(["api", f"repos/{repo}/issues/{parent}/timeline?per_page=100", "--paginate"])
    found: dict[int, str] = {}
    for page in json_pages(raw, where):
        for event in page:
            row = _titled_reference(event, repo=repo, title=title, where=where)
            if row is not None:
                found[row[0]] = row[1]
    return sorted(found.items(), reverse=True)


def _titled_reference(event: object, *, repo: str, title: str, where: str) -> tuple[int, str] | None:
    """A ``cross-referenced`` event's source issue of *repo* titled exactly *title*, as ``(number, STATE)``; any
    other event or source is ``None``, a malformed one refuses."""
    if not isinstance(event, Mapping):
        _refuse(f"{where} returned an event that is not an object: {event!r:.160}")
    if event.get("event") != "cross-referenced":
        return None
    source = event.get("source")
    issue = source.get("issue") if isinstance(source, Mapping) else None
    repository = issue.get("repository") if isinstance(issue, Mapping) else None
    if not isinstance(issue, Mapping) or not isinstance(repository, Mapping):
        _refuse(f"{where} returned a reference with no source issue: {event!r:.160}")
    if "pull_request" in issue or str(repository.get("full_name", "")).lower() != repo.lower():
        return None
    number, state = issue.get("number"), issue.get("state")
    if isinstance(number, bool) or not isinstance(number, int) or not isinstance(state, str):
        _refuse(f"{where} returned a reference with no integer number or state: {event!r:.160}")
    if not isinstance(issue.get("title"), str):
        _refuse(f"{where} returned #{number} with no title: {event!r:.160}")
    return (number, state.upper()) if issue["title"] == title else None


def invalidate(repo: str) -> None:
    """Drop *repo*'s cache: this host just wrote a tracker, so the next reader lists again."""
    path = cache_path(repo)
    with _locked(path):
        path.unlink(missing_ok=True)


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """*path*'s exclusive lock, waited for at most :data:`LOCK_WAIT_SECONDS`, then refused naming the lock file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(".lock")
    with lock.open("a") as handle:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    _refuse(f"the tracker listing lock {lock} stayed held for {LOCK_WAIT_SECONDS:.0f} s")
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _cached_pages(path: Path, repo: str) -> tuple[float, list[dict[str, object]]] | None:
    """*repo*'s cached pages and when they were listed, else ``None``; an unreadable file is named and relisted."""
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        pages = cached["pages"]
        if cached["repo"] != repo or not isinstance(pages, list) or not all(isinstance(p, dict) for p in pages):
            raise ValueError(f"the file holds {cached['repo']!r}, not {repo!r}, or no page list")
        return float(cached["listed_at"]), [dict(page) for page in pages]
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError) as exc:
        print(f"tracker-listing: ignoring the unreadable cache {path} ({exc}); listing {repo} again", file=sys.stderr)
        return None


def _write_cache(path: Path, repo: str, pages: list[dict[str, object]]) -> None:
    """Replace *path* atomically, so a reader never sees half a listing."""
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps({"repo": repo, "listed_at": time.time(), "pages": pages}), encoding="utf-8")
    os.replace(temporary, path)


def _rows_of(pages: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """The pages' rows, one per number, oldest first."""
    rows = {int(str(row["number"])): dict(row) for page in pages for row in _page_rows(page)}
    return [rows[number] for number in sorted(rows)]


def _page_rows(page: Mapping[str, object]) -> list[Mapping[str, object]]:
    rows = page.get("rows")
    return [row for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []


def _listed_pages(run_gh: GhRunner, repo: str, known: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    """Every page, until one holds fewer than :data:`PER_PAGE` items; past :data:`MAX_PAGES` refuses."""
    pages: list[dict[str, object]] = []
    for number in range(1, MAX_PAGES + 1):
        page = _listed_page(run_gh, repo, number, known[number - 1] if number <= len(known) else None)
        pages.append(page)
        if int(str(page["count"])) < PER_PAGE:
            return pages
    _refuse(f"the REST listing of open {TRACKER_LABEL} issues of {repo} runs past {MAX_PAGES} pages of {PER_PAGE}: "
            "refusing to trust it whole")


def _listed_page(run_gh: GhRunner, repo: str, number: int, known: dict[str, object] | None) -> dict[str, object]:
    """Page *number*: the *known* page again when GitHub answers ``304 Not Modified`` to its ``ETag`` (the runner
    raises on gh's exit 1, naming its ``gh: HTTP 304``), else the page read, its items counted and checked."""
    where = f"page {number} of the REST listing of open {TRACKER_LABEL} issues of {repo}"
    etag = known.get("etag") if known is not None else None
    try:
        raw = run_gh(page_args(repo, number, etag if isinstance(etag, str) else None))
    except Exception as exc:
        if known is not None and isinstance(etag, str) and _NOT_MODIFIED.search(str(exc)):
            return known
        raise
    status, new_etag, body = _split_include(raw, where)
    if status != 200:
        _refuse(f"{where} answered HTTP {status}")
    items = [item for page in json_pages(body, where) for item in page]
    rows = [row for row in (_listed_row(item, f"{where}, row at index {index},") for index, item in enumerate(items))
            if row is not None]
    return {"etag": new_etag, "count": len(items), "rows": rows}


def _split_include(raw: str, where: str) -> tuple[int, str | None, str]:
    """``gh api --include``'s answer as (status, ``ETag``, body). An answer with no status line (a runner that
    strips the headers) reads as a 200 that cannot be revalidated; its body is still checked whole."""
    if not raw.startswith("HTTP/"):
        return 200, None, raw
    parts = re.split(r"\r?\n\r?\n", raw, maxsplit=1)
    head, body = parts[0], parts[1] if len(parts) > 1 else ""
    status = re.match(r"HTTP/\S+ (\d{3})", head)
    if status is None:
        _refuse(f"{where} has no readable status line: {head[:120]!r}")
    etag = re.search(r"^etag:\s*(.+?)\s*$", head, re.I | re.M)
    return int(status.group(1)), etag.group(1) if etag else None, body


def _listed_row(item: object, where: str) -> dict[str, object] | None:
    """One listed issue in ``gh issue list --json`` shape, ``None`` for a pull request; a malformed one refuses."""
    if not isinstance(item, dict):
        _refuse(f"{where} returned a row that is not an object: {item!r:.160}")
    if "pull_request" in item:
        return None
    number, title, state, body = item.get("number"), item.get("title"), item.get("state"), item.get("body")
    if isinstance(number, bool) or not isinstance(number, int) or not isinstance(title, str):
        _refuse(f"{where} returned a row with no integer number or no title: {item!r:.160}")
    if not isinstance(state, str) or state.lower() != "open" or not isinstance(body, (str, type(None))):
        _refuse(f"{where} returned #{number} with state {state!r} or a non-text body")
    labels = item.get("labels")
    if not isinstance(labels, list) or not all(isinstance(label, dict) for label in labels):
        _refuse(f"{where} returned #{number} with no label list")
    names = [{"name": label.get("name")} for label in labels]
    return {"number": number, "title": title, "state": "OPEN", "body": body or "", "labels": names,
            "updated_at": item.get("updated_at")}


def json_pages(raw: str, where: str) -> list[list[object]]:
    """``gh api --paginate``'s answer, one JSON array per page; nothing printed or a non-array page refuses."""
    text, at = raw.strip(), 0
    pages: list[list[object]] = []
    if not text:
        _refuse(f"{where} printed nothing (an unanswered query is not an empty listing)")
    while at < len(text):
        try:
            page, at = json.JSONDecoder().raw_decode(text, at)
        except json.JSONDecodeError as exc:
            _refuse(f"{where} is not JSON at offset {at}: {exc}")
        if not isinstance(page, list):
            _refuse(f"{where} returned a page that is not a JSON array: {page!r:.160}")
        pages.append(page)
        while at < len(text) and text[at].isspace():
            at += 1
    return pages
