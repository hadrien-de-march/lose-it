"""Janitor Actions listings: plain, ETag-cacheable GETs followed by local filtering.

The heartbeat already sends plain GETs. This adapter preserves the janitor's
page/slurp/jq interface without passing cache-bypassing flags to the gh wrapper.
Nothing is emitted until every requested page has been validated.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

Read = Callable[[str], str]
MAX_PAGES = 10000
#: UNVALIDATED: operational pause, not a strategy parameter. A status-filtered listing (?status=queued) counts the
#: runs in that state and lists them a moment later, so a run changing state in between makes the rows disagree with
#: total_count (hstack#4444, 5 failed janitor ticks on 2026-11-16). One re-read after this pause settles it.
COUNT_RACE_PAUSE_SECONDS = 2.0
#: The stderr prefix of a CountRace that survived its re-read. The janitor (ci-janitor-sweeps-gh-guard.sh,
#: janitor_is_count_race) matches this exact prefix to skip the listing for one tick instead of failing it.
COUNT_RACE_PREFIX = "gh_actions_listing: count race: "


class CountRace(ValueError):
    """The rows and ``total_count`` of one listing disagree: a read race, read again once before refusing."""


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
    after :data:`COUNT_RACE_PAUSE_SECONDS`; a second disagreement is refused. Every other refusal is never retried.
    The ETag wrapper revalidates each GET, so the re-read is GitHub's current answer.
    """
    try:
        return _complete_pages(endpoint, paginate=paginate, read=read)
    except CountRace as first:
        pause(COUNT_RACE_PAUSE_SECONDS)
        try:
            return _complete_pages(endpoint, paginate=paginate, read=read)
        except CountRace as second:
            raise CountRace(f"{second} (read twice, {COUNT_RACE_PAUSE_SECONDS:g}s apart; first read: {first})") \
                from second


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
                raise CountRace(f"gh api {path}: incomplete listing ({seen} of {total})")
            return pages
    raise ValueError(f"gh api {endpoint}: no last page after {MAX_PAGES} requests")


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
