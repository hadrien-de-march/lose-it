#!/usr/bin/env python3
"""Exhaustive Main CI history pages, revalidated individually on every invocation."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from hcloud_ci_scaler_http_cache import CacheError, ConditionalCache, not_modified_output, parsed

PAGE_SIZE = 100
MAX_PAGES = 10000


def run(argv: list[str], *, env: dict[str, str], stdin: str | None,
        allow_not_modified: bool = False) -> str:
    try:
        result = subprocess.run(argv, env=env, input=stdin, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CacheError(f"GitHub history transport {argv[2]}: {exc}") from exc
    if result.returncode == 0 or (allow_not_modified and result.returncode == 1
                                  and not_modified_output(result.stdout)):
        return result.stdout
    raise CacheError(f"GitHub history {argv[2]} exited {result.returncode}: {result.stderr.strip()}")


def page_endpoint(endpoint: str, page: int) -> str:
    parts = urlsplit(endpoint)
    query = dict(parse_qsl(parts.query))
    if parts.scheme or parts.netloc or parts.fragment or "page" in query:
        raise CacheError(f"history endpoint must be a relative API path starting at page 1: {endpoint}")
    if query.get("per_page") != str(PAGE_SIZE) or "branch" in query:
        raise CacheError(f"history endpoint needs per_page={PAGE_SIZE} and no branch filter: {endpoint}")
    return urlunsplit(("", "", parts.path, urlencode({**query, "page": page}), ""))


def history_pages(endpoint: str, cache: ConditionalCache) -> list[object]:
    pages: list[object] = []
    seen = 0
    for number in range(1, MAX_PAGES + 1):
        path = page_endpoint(endpoint, number)
        body = cache.get(["gh", "api", path], path, run, dict(os.environ))
        page = parsed(body, f"GitHub history {path}")
        if not isinstance(page, dict) or not isinstance(page.get("workflow_runs"), list):
            raise CacheError(f"GitHub history {path}: expected an object with workflow_runs array")
        rows = page["workflow_runs"]
        if len(rows) > PAGE_SIZE:
            raise CacheError(f"GitHub history {path}: {len(rows)} rows exceeds page size {PAGE_SIZE}")
        pages.append(page)
        seen += len(rows)
        if len(rows) < PAGE_SIZE:
            total = page.get("total_count")
            if total is not None and (type(total) is not int or total < 0 or total > seen):
                raise CacheError(f"GitHub history {path}: ended after {seen} rows, total_count={total!r}")
            return pages
    raise CacheError(f"GitHub history {endpoint}: no last page after {MAX_PAGES} requests; refusing partial history")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("endpoint")
    args = parser.parse_args()
    base = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
    root = Path(os.environ.get("HSTACK_MAIN_CI_HTTP_CACHE_DIR", str(base / "hstack/main-ci-http")))
    try:
        pages = history_pages(args.endpoint, ConditionalCache(root))
    except CacheError as exc:
        print(f"main_ci_cached_pages: {exc}", file=sys.stderr)
        return 1
    # Emit nothing until the complete history has been validated.
    print(json.dumps(pages))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
