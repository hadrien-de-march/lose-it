#!/usr/bin/env python3
"""Repository board pages and their publication metadata (hstack#4246).

Pages live at ``boards/<name>.md`` on the orphan ``boards`` branch. Every commit
carries ``[skip ci]``; nothing writes main or falls back to an issue. Readers
require the board name and publication instant in the first-line header, and so does
the publisher before it overwrites a page: a page without that header is refused.
Callers supply a credential-pinned ``gh`` transport or an isolated environment.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

BRANCH: Final[str] = "boards"
HEADER: Final[str] = "<!-- board-page:{name} published_at={instant} -->"
_HEADER: Final[re.Pattern[str]] = re.compile(r"\A<!-- board-page:(?P<name>[a-z0-9-]+) published_at=(?P<at>\S+) -->\n")
SKIP_CI: Final[str] = "[skip ci]"

#: ``gh api <args>`` with an optional stdin; returns stdout or raises :class:`GhApiError`.
GhApi = Callable[[Sequence[str], "str | None"], str]


class BoardPageError(RuntimeError):
    """A board page could not be read or written; the message names the board and the cause."""


class BoardPageMissingError(BoardPageError):
    """The board's page (or the ``boards`` branch) does not exist yet."""


class GhApiError(RuntimeError):
    def __init__(self, args: Sequence[str], stderr: str) -> None:
        super().__init__(f"`gh api {' '.join(args)}` failed: {stderr.strip()[-300:]}")
        self.not_found = "HTTP 404" in stderr


@dataclass(frozen=True)
class BoardPage:
    name: str
    text: str
    published_at: datetime
    blob_sha: str
    html_url: str


def run_gh_api(args: Sequence[str], stdin: str | None) -> str:
    """The single ``gh`` seam the tests replace."""
    try:
        proc = subprocess.run(["gh", "api", *args], input=stdin, capture_output=True, text=True,
                              check=False, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GhApiError(args, str(exc)) from exc
    if proc.returncode != 0:
        raise GhApiError(args, proc.stderr or proc.stdout)
    return proc.stdout


def page_path(name: str) -> str:
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise BoardPageError(f"board {name!r}: expected a lowercase slug (letters, digits and hyphens)")
    return f"boards/{name}.md"


def contents_endpoint(repo: str, name: str) -> str:
    return f"repos/{repo}/contents/{page_path(name)}?ref={BRANCH}"


def page_url(repo: str, name: str) -> str:
    return f"https://github.com/{repo}/blob/{BRANCH}/{page_path(name)}"


def parse_contents(name: str, payload: object) -> BoardPage:
    """A contents-API answer as the board's page; anything else is refused naming the board."""
    where = f"board page {page_path(name)} on branch {BRANCH}"
    if not isinstance(payload, dict) or payload.get("encoding") != "base64" or not isinstance(payload.get("content"), str):
        raise BoardPageError(f"{where} is unreadable: the contents API gave no base64 content ({str(payload)[:200]})")
    try:
        raw = base64.b64decode("".join(payload["content"].split()), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise BoardPageError(f"{where} is unreadable: its content does not decode ({exc})") from exc
    header = _HEADER.match(raw)
    if header is None or header["name"] != name:
        raise BoardPageError(f"{where} is unreadable: its first line is not the header for board {name!r}")
    try:
        published = datetime.fromisoformat(header["at"])
    except ValueError as exc:
        raise BoardPageError(f"{where} is unreadable: published_at {header['at']!r} is not ISO-8601") from exc
    if published.tzinfo is None:
        raise BoardPageError(f"{where} is unreadable: published_at {header['at']!r} carries no time zone")
    return BoardPage(name, raw[header.end():], published, str(payload.get("sha", "")), str(payload.get("html_url", "")))


def _get_json(gh: GhApi, args: Sequence[str], name: str) -> object:
    try:
        out = gh(args, None)
    except GhApiError as exc:
        kind = BoardPageMissingError if exc.not_found else BoardPageError
        raise kind(f"board page {page_path(name)} on branch {BRANCH}: {exc}") from exc
    try:
        return json.loads(out)
    except ValueError as exc:
        raise BoardPageError(f"board page {page_path(name)}: `gh api {' '.join(args)}` answered non-JSON ({exc})") from exc


def read(repo: str, name: str, *, gh: GhApi | None = None) -> BoardPage:
    """The board's page and its last-published instant; missing or unreadable raises, naming the board."""
    return parse_contents(name, _get_json(gh or run_gh_api, [contents_endpoint(repo, name)], name))


def _instant(name: str, now: datetime) -> str:
    if now.tzinfo is None:
        raise BoardPageError(f"board {name!r}: publication instant {now!r} carries no time zone")
    return now.astimezone(UTC).isoformat(timespec="seconds")


def render(name: str, markdown: str, now: datetime) -> str:
    """The page as stored: the header naming the board and the instant, then the board's markdown."""
    page_path(name)
    return HEADER.format(name=name, instant=_instant(name, now)) + "\n" + markdown


def _sha_at(answer: object, keys: tuple[str, ...], what: str, name: str) -> str:
    """The SHA at ``keys`` of a GitHub answer; an answer without it is refused, naming the board and the call."""
    value: object = answer
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    if not isinstance(value, str) or not value:
        raise BoardPageError(f"board page {page_path(name)}: {what} answered no {'.'.join(keys)}: {str(answer)[:200]}")
    return value


def _post(gh: GhApi, endpoint: str, body: dict[str, object], name: str) -> str:
    return _sha_at(_get_json_input(gh, endpoint, body, name), ("sha",), f"POST {endpoint}", name)


def _get_json_input(gh: GhApi, endpoint: str, body: dict[str, object], name: str, method: str = "POST") -> object:
    args = ["-X", method, endpoint, "--input", "-"]
    try:
        return json.loads(gh(args, json.dumps(body)))
    except GhApiError as exc:
        raise BoardPageError(f"board page {page_path(name)}: writing it failed: {exc}") from exc
    except ValueError as exc:
        raise BoardPageError(f"board page {page_path(name)}: {method} {endpoint} answered non-JSON ({exc})") from exc


def _create_branch(repo: str, name: str, text: str, message: str, gh: GhApi) -> None:
    """First publication ever: an orphan ``boards`` branch holding only this page."""
    tree = _post(gh, f"repos/{repo}/git/trees", {"tree": [
        {"path": page_path(name), "mode": "100644", "type": "blob", "content": text}]}, name)
    commit = _post(gh, f"repos/{repo}/git/commits", {"message": message, "tree": tree, "parents": []}, name)
    refs = f"repos/{repo}/git/refs"
    answer = _get_json_input(gh, refs, {"ref": f"refs/heads/{BRANCH}", "sha": commit}, name)
    if not isinstance(answer, dict) or answer.get("ref") != f"refs/heads/{BRANCH}":
        raise BoardPageError(f"board page {page_path(name)}: branch creation answered no boards ref")
    created = _sha_at(answer, ("object", "sha"), f"POST {refs}", name)
    if created != commit:
        raise BoardPageError(f"board page {page_path(name)}: branch {BRANCH} was created at {created}, "
                             f"not at the board's commit {commit}")


def _previous_sha(repo: str, name: str, gh: GhApi) -> str | None:
    """The blob SHA of the page to overwrite; ``None`` only when GitHub answers 404 for it.

    A page that is not this board's, or cannot be read as one, is refused. Over 1 MB the contents
    API gives ``encoding: none`` and no text, so the text is then read from the blob.
    """
    try:
        answer = _get_json(gh, [contents_endpoint(repo, name)], name)
    except BoardPageMissingError:
        return None
    sha = _sha_at(answer, ("sha",), "the contents API", name)
    if isinstance(answer, dict) and answer.get("encoding") == "none":
        try:
            answer = _get_json(gh, [f"repos/{repo}/git/blobs/{sha}"], name)
        except BoardPageMissingError as exc:
            raise BoardPageError(f"{exc}; the page exists, its blob {sha} was not found") from exc
    try:
        parse_contents(name, answer)
    except BoardPageError as exc:
        raise BoardPageError(f"{exc}. It is not overwritten: move or delete {page_path(name)} on branch {BRANCH}, "
                             "then publish again") from exc
    return sha


def publish(repo: str, name: str, markdown: str, *, now: datetime, gh: GhApi | None = None) -> str:
    """Write the board's page (one contents-API PUT on an existing branch); return its URL.

    The PUT counts as published only when its answer names the page's blob and the commit.
    """
    gh = gh or run_gh_api
    text = render(name, markdown, now)
    message = f"board {name}: published {_instant(name, now)} {SKIP_CI}"
    try:
        _get_json(gh, [f"repos/{repo}/git/ref/heads/{BRANCH}"], name)
    except BoardPageMissingError:
        _create_branch(repo, name, text, message, gh)
        return page_url(repo, name)
    previous = _previous_sha(repo, name, gh)
    body: dict[str, object] = {"message": message, "branch": BRANCH,
                               "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}
    if previous is not None:
        body["sha"] = previous
    endpoint = f"repos/{repo}/contents/{page_path(name)}"
    answer = _get_json_input(gh, endpoint, body, name, method="PUT")
    for keys in (("content", "sha"), ("commit", "sha")):
        _sha_at(answer, keys, f"PUT {endpoint}", name)
    return page_url(repo, name)
