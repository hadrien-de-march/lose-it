"""GitHub's REST API through ``gh``, for the session reviews. Python 3.8 and the standard library only."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Mapping, Optional
from urllib.parse import quote

API_TIMEOUT_SECONDS = 60
#: What GitHub keeps of a status's description.
MAX_DESCRIPTION = 140
#: Where the review job gives ``gh`` a wrapper that waits for a spent call limit by itself, a read may last this long:
#: ended after a minute, that wait reads as a broken check, and a finished review is not used.
WAITING_READ_SECONDS = 900
#: One answer of GitHub's list of pushes holds no more, and its next page has no number.
MAX_PUSHES = 100
#: (method, REST path, JSON body or None) to the decoded JSON answer. From ``typing``: this line is
#: evaluated, and Python 3.8 has no ``X | None`` and no subscript on ``collections.abc``.
Api = Callable[[str, str, Optional[Mapping[str, object]]], object]
#: How a paged list is read, by its path: ``pages``, or something that needs fewer calls for the same items. The review
#: job hands in ``read_once(pages)`` at most, never a reader that keeps a file.
ReadList = Callable[[Api, str], List[Dict[str, object]]]
#: The most items GitHub puts on one page.
PER_PAGE = 100
#: How ``gh`` names the HTTP status of an answer, and what it prints when the connection failed and none came.
HTTP_STATUS = re.compile(r"\(HTTP (\d{3})\)")
NO_ANSWER = re.compile(r"TLS handshake timeout|dial tcp|connection reset|i/o timeout|unexpected EOF|stream error|"
                       r": EOF$", re.IGNORECASE | re.MULTILINE)
ASK_AGAIN_AFTER_SECONDS = 2.0


class ApiError(RuntimeError):
    """GitHub refused or did not answer; ``status`` is the HTTP status when it gave one."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def answered(read: Callable[[], subprocess.CompletedProcess[str]]) -> subprocess.CompletedProcess[str]:
    """What the ``gh`` call *read* got from GitHub, asked once more when its connection failed. Two of the audit's 107
    passes of 28 and 29 December 2026 stopped at one TLS handshake that timed out. Never for a write: GitHub may have
    done it. The first failure is said on stderr, since the second answer replaces it. ``gh_read_retry.py`` is not
    used, because the review job loads a closed list of modules on Python 3.8."""
    done = read()
    if done.returncode and NO_ANSWER.search(done.stderr) and not HTTP_STATUS.search(done.stderr):
        cause, command = " ".join(done.stderr.split())[:300], " ".join(done.args)
        print(f"session review: no answer to `{command}` ({cause}); asked once more in {ASK_AGAIN_AFTER_SECONDS:g} s",
              file=sys.stderr, flush=True)
        time.sleep(ASK_AGAIN_AFTER_SECONDS)
        return read()
    return done


def gh_api(token: str | None = None) -> Api:
    """GitHub's REST API through ``gh``, with *token* or the environment's login."""
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
    if token:
        env["GH_TOKEN"] = token

    limit = WAITING_READ_SECONDS if env.get("AGENT_REVIEW_CALL_LIMIT_STATE") else API_TIMEOUT_SECONDS

    def call(method: str, path: str, body: Mapping[str, object] | None) -> object:
        command = ["gh", "api", "--method", method, path] + (["--input", "-"] if body is not None else [])
        sent = "" if body is None else json.dumps(body)

        def ask() -> subprocess.CompletedProcess[str]:
            return subprocess.run(command, input=sent, capture_output=True, text=True, encoding="utf-8", env=env,
                                  timeout=limit, check=False)

        try:
            done = answered(ask) if method == "GET" else ask()
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ApiError(f"{method} {path} did not run: {error}") from error
        if done.returncode:
            code = HTTP_STATUS.search(done.stderr)
            raise ApiError(f"{method} {path}: {done.stderr.strip()[:300]}", int(code[1]) if code else None)
        try:
            return json.loads(done.stdout) if done.stdout.strip() else None
        except ValueError as error:
            raise ApiError(f"{method} {path} answered no JSON: {error}") from error

    return call


def fitted(said: str) -> str:
    """A description that GitHub keeps whole; one that is too long ends with ``...``."""
    return said if len(said) <= MAX_DESCRIPTION else f"{said[:MAX_DESCRIPTION - 3]}..."


def json_list(answer: object, path: str) -> list[dict[str, object]]:
    """The answer when it is a list of objects."""
    if not isinstance(answer, list) or not all(isinstance(item, dict) for item in answer):
        raise ApiError(f"GET {path} answered no list")
    return answer


def one_page(api: Api, path: str, page: int) -> list[dict[str, object]]:
    """One page of a list; the last one holds fewer than ``PER_PAGE`` items."""
    here = f"{path}{'&' if '?' in path else '?'}per_page={PER_PAGE}&page={page}"
    return json_list(api("GET", here, None), here)


def pages(api: Api, path: str) -> list[dict[str, object]]:
    """Every item of a paged list."""
    found, page = [], 1
    while True:
        items = one_page(api, path, page)
        found += items
        if len(items) < PER_PAGE:
            return found
        page += 1


def read_once(read: ReadList = pages) -> ReadList:
    """*read* for one command: each list is read a single time, and every step of the command sees the same items."""
    seen: dict[str, list[dict[str, object]]] = {}

    def again(api: Api, path: str) -> list[dict[str, object]]:
        if path not in seen:
            seen[path] = read(api, path)
        return seen[path]

    return again


def branch_heads(api: Api, repo: str, branch: str) -> list[tuple[str, float]]:
    """Every commit GitHub ever had at the tip of *branch*, oldest first, with its time: GitHub's own list, which no
    client writes. More pushes than one answer holds raise: a part of them proves nothing."""
    path = f"repos/{repo}/activity?ref={quote(f'refs/heads/{branch}')}&per_page={MAX_PUSHES}"
    rows = json_list(api("GET", path, None), path)
    if len(rows) >= MAX_PUSHES:
        raise ApiError(f"the branch has {MAX_PUSHES} pushes or more, and one answer lists no more")
    found = []
    for row in reversed(rows):
        at = datetime.strptime(str(row["timestamp"])[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        if str(row["after"]).strip("0"):  # a deleted branch has no commit
            found.append((str(row["after"]), at.timestamp()))
    return found
