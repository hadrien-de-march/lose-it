"""Prove a closed tracker's disposition from default-branch bytes and a reviewed PR.

Shared by the MEDIUM watchdog and deferral audit. A path alone is not clearance:
its current blob must have landed in a doc-only PR with a trusted, head-bound PASS
whose issue digest still covers the tracker text. Only the OPEN -> CLOSED state
transition is allowed; a later reopen spends the earlier clearance.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import cast
from urllib.parse import urlencode

GhReader = Callable[[Sequence[str]], str]


class DispositionError(RuntimeError):
    """Disposition evidence could not be read; never treat this as absence."""


#: The folder of the records, as a field of a question's ``repository``.
RECORDS_FIELD = 'object(expression:"HEAD:docs/dispositions") { ... on Tree { entries { name type oid } } }'

_QUERY = """query DispositionEvidence($owner:String!, $name:String!, $number:Int!) {
  repository(owner:$owner, name:$name) {
    defaultBranchRef { name target { oid } }
    """ + RECORDS_FIELD + """
    issue(number:$number) {
      number title body state
      timelineItems(last:1, itemTypes:[REOPENED_EVENT]) { nodes { ... on ReopenedEvent { createdAt } } }
    }
  }
}"""

_REVIEWS_QUERY = """query DispositionReviews($owner:String!, $name:String!, $number:Int!, $endCursor:String) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$number) {
      reviews(first:100, after:$endCursor) {
        nodes { author { login } body lastEditedAt updatedAt }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}"""


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise DispositionError(f"expected an object, got {value!r}")
    return cast(dict[str, object], value)


def _rows(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise DispositionError(f"expected a list, got {value!r}")
    return [_object(row) for row in value]


def _text(row: dict[str, object], key: str) -> str:
    value = row[key]
    if not isinstance(value, str):
        raise DispositionError(f"expected text for {key}, got {value!r}")
    return value


def _instant(value: str) -> str:
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise DispositionError(f"noncanonical GitHub timestamp: {value!r}")
    return value


def _read(run_gh: GhReader, args: list[str]) -> object:
    return json.loads(run_gh(args))


def _pages(run_gh: GhReader, endpoint: str) -> list[dict[str, object]]:
    pages = _read(run_gh, ["api", "--paginate", "--slurp", endpoint])
    if not isinstance(pages, list):
        raise DispositionError(f"expected paginated lists from {endpoint}")
    return [row for page in pages for row in _rows(page)]


def _snapshot(run_gh: GhReader, repo: str, number: int) -> dict[str, object]:
    owner, name = repo.split("/", 1)
    data = _object(
        _read(
            run_gh,
            [
                "api",
                "graphql",
                "-f",
                f"query={_QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={number}",
            ],
        )
    )
    if data.get("errors"):
        raise DispositionError(f"GitHub GraphQL errors: {data['errors']}")
    return _object(_object(data["data"])["repository"])


def _records(snapshot: dict[str, object], number: int) -> list[dict[str, object]]:
    tree = snapshot["object"]
    if tree is None:
        return []
    return [
        row
        for row in _rows(_object(tree)["entries"])
        if row["type"] == "blob" and re.fullmatch(rf"{number}-.+\.md", _text(row, "name"))
    ]


def has_record(repository: dict[str, object], number: int) -> bool:
    """Whether an answer that holds ``RECORDS_FIELD`` names a record of this tracker; without one nothing is proven."""
    return bool(_records(repository, number))


def digest_tool(*copies: Path) -> Path:
    """The first copy of the review script whose parser has the digest mode; a repository's own copy may lack it.

    The merge gates choose it the same way (``disposition_digest_tool_path``).
    """
    mode = re.compile(r"^[ \t]*--disposition-issue-digest\)", re.MULTILINE)
    for copy in copies:
        if copy.is_file() and mode.search(copy.read_text(encoding="utf-8")):
            return copy
    named = ", ".join(str(copy) for copy in copies)
    raise DispositionError(f"no copy of the review script has --disposition-issue-digest: {named}")


def _issue_digests(issue: dict[str, object]) -> set[str]:
    """Use the review publisher's canonical digest, including its state field."""
    here = Path(__file__)
    script = digest_tool(here.with_name("agent-review.sh"), here.resolve().parents[1] / ".github" / "agent-review.sh")
    digests: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="disposition-evidence-") as directory:
        payload = Path(directory) / "issue.json"
        for state in ("OPEN", "CLOSED"):
            payload.write_text(json.dumps({**issue, "state": state}), encoding="utf-8")
            result = subprocess.run(
                ["bash", str(script), "--disposition-issue-digest", str(payload)],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            digest = result.stdout.strip()
            if result.returncode or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise DispositionError(f"canonical issue digest failed: {result.stderr.strip()}")
            digests.add(digest)
    return digests


def _formal_reviews(run_gh: GhReader, repo: str, number: int) -> list[dict[str, object]]:
    """REST reviews and gh pr view omit the edit times needed to trust the body."""
    owner, name = repo.split("/", 1)
    pages = _rows(_read(run_gh, [
        "api", "graphql", "--paginate", "--slurp", "-f", f"query={_REVIEWS_QUERY}",
        "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}",
    ]))
    if not pages:
        raise DispositionError(f"no formal-review evidence pages for {repo}#{number}")
    rows: list[dict[str, object]] = []
    for page in pages:
        if page.get("errors"):
            raise DispositionError(f"formal-review GraphQL errors for {repo}#{number}: {page['errors']}")
        repository = _object(_object(page["data"])["repository"])
        reviews = _object(_object(repository["pullRequest"])["reviews"])
        rows.extend(_rows(reviews["nodes"]))
    return rows


def _review_edit_time(row: dict[str, object]) -> str:
    key = "lastEditedAt" if row.get("lastEditedAt") is not None else "updatedAt"
    try:
        return _instant(_text(row, key))
    except (KeyError, ValueError, DispositionError) as exc:
        raise DispositionError(f"formal review has unreadable last-edit time ({key}): {exc}") from exc


def _review_rows(pr: dict[str, object]) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for field in ("comments", "reviews"):
        for row in _rows(pr[field]):
            if _object(row["user" if field == "comments" else "author"]).get("login") not in {
                "github-actions[bot]",
                "github-actions",
            }:
                continue
            body = _text(row, "body")
            if not body.startswith("## Agent Review"):
                continue
            stamp = _instant(_text(row, "updated_at")) if field == "comments" else _review_edit_time(row)
            rows.append((stamp, body))
    return rows


def _review_covers(pr: dict[str, object], repo: str, number: int, digests: set[str]) -> bool:
    rows = _review_rows(pr)
    if not rows:
        return False
    latest = max(stamp for stamp, _ in rows)
    if latest > _text(pr, "mergedAt"):
        return False
    bodies = {body for stamp, body in rows if stamp == latest}
    if len(bodies) != 1:
        return False
    body = bodies.pop()
    if not re.match(r"^## Agent Review — PASS\s*$", body.splitlines()[0]):
        return False
    if re.findall(r"(?m)^\*\*SHA:\*\* `([^`]+)`\s*$", body) != [pr["headRefOid"]]:
        return False
    lines = re.findall(r"(?m)^\*\*Disposition issue digests:\*\* `([^`]*)`\s*$", body)
    if len(lines) != 1:
        return False
    specs = {str(number), f"{repo}#{number}", f"https://github.com/{repo}/issues/{number}"}
    tokens = [token.split("=", 1) for token in lines[0].split()]
    matched = [digest for token in tokens if len(token) == 2 for spec, digest in [token] if spec in specs]
    return len(matched) == 1 and matched[0] in digests


def _doc_only_files(files: list[dict[str, object]], path: str, blob: str) -> bool:
    records = [row for row in files if row.get("filename") == path]
    if len(records) != 1 or records[0].get("sha") != blob or records[0].get("status") not in {"added", "modified"}:
        return False
    return all(
        row.get("status") in {"added", "modified"}
        and (row.get("filename") == path or re.fullmatch(r"changelog\.d/[^/]+\.md", _text(row, "filename")))
        for row in files
    )


def _candidate(run_gh: GhReader, repo: str, number: int, branch: str, after: str) -> dict[str, object] | None:
    pr = _object(
        _read(
            run_gh,
            [
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "state,mergedAt,baseRefName,headRefOid,url",
            ],
        )
    )
    if pr["state"] != "MERGED" or pr["baseRefName"] != branch:
        return None
    if _instant(_text(pr, "mergedAt")) <= after:
        return None
    if not re.fullmatch(r"[0-9a-f]{40,64}", _text(pr, "headRefOid")):
        raise DispositionError(f"PR #{number} has an unreadable head SHA")
    return pr


def _record_prs(run_gh: GhReader, repo: str, path: str, revision: str) -> list[dict[str, object]]:
    query = urlencode({"path": path, "sha": revision, "per_page": 1})
    commits = _rows(_read(run_gh, ["api", f"repos/{repo}/commits?{query}"]))
    if not commits:
        raise DispositionError(f"default-branch record {path} has no commit history")
    sha = _text(commits[0], "sha")
    return _pages(run_gh, f"repos/{repo}/commits/{sha}/pulls?per_page=100")


def _prove_record(
    run_gh: GhReader,
    repo: str,
    number: int,
    snapshot: dict[str, object],
    record: dict[str, object],
    after: str,
    digests: set[str],
) -> str | None:
    branch = _object(snapshot["defaultBranchRef"])
    revision = _text(_object(branch["target"]), "oid")
    path = "docs/dispositions/" + _text(record, "name")
    for row in _record_prs(run_gh, repo, path, revision):
        candidate = int(str(row["number"]))
        pr = _candidate(run_gh, repo, candidate, _text(branch, "name"), after)
        if pr is None:
            continue
        files = _pages(run_gh, f"repos/{repo}/pulls/{candidate}/files?per_page=100")
        if not _doc_only_files(files, path, _text(record, "oid")):
            continue
        pr["comments"] = _pages(run_gh, f"repos/{repo}/issues/{candidate}/comments?per_page=100")
        pr["reviews"] = _formal_reviews(run_gh, repo, candidate)
        if _review_covers(pr, repo, number, digests):
            return _text(pr, "url")
    return None


def merged_disposition(run_gh: GhReader, repo: str, number: int, *, after: str = "") -> str | None:
    """The merged disposition URL, None if unproven, or a loud evidence error.

    ``after`` is the watchdog's current verdict timestamp. The audit also gets
    reopen freshness here, from the live issue, without trusting a local checkout.
    """
    try:
        snapshot = _snapshot(run_gh, repo, number)
        records = _records(snapshot, number)
        if not records:
            return None
        issue = _object(snapshot["issue"])
        if issue["state"] != "CLOSED":
            return None
        if issue["number"] != number:
            raise DispositionError("the live issue number differs from the requested tracker")
        reopens = _rows(_object(issue["timelineItems"])["nodes"])
        after = max([_instant(after) if after else "", *(_instant(_text(row, "createdAt")) for row in reopens)])
        digests = _issue_digests(issue)
        for record in records:
            proof = _prove_record(run_gh, repo, number, snapshot, record, after, digests)
            if proof:
                return proof
        return None
    except (KeyError, ValueError, TypeError, OSError, subprocess.TimeoutExpired, DispositionError) as exc:
        raise DispositionError(f"cannot verify disposition for {repo}#{number}: {exc}") from exc
