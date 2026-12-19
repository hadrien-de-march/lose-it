"""The ``gh`` reads behind ``own_pr_review_state.py``: the PR payload and its closing issues.

Split out of ``own_pr_review_state.py`` (hstack#1489); that module re-exports
every name a caller or test reads from it, and keeps the identity pin and the
``_fetch_pr_data`` entry point (both patched there by tests).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

from _own_pr_review_state_parse import JsonObject
from _own_pr_review_state_rest import rest_issue_view, rest_or_legacy, rest_pr_view
from gh_backoff import run_with_backoff


def _closing_issue_targets(pr_data: JsonObject) -> list[tuple[int, str]]:
    """``(issue number, owner/repo)`` for each issue the PR closes.

    The repo comes from the reference's own ``repository`` object rather than
    the caller's ``--repo``, so a cross-repo closing reference is looked up
    where it actually lives instead of against a repo that does not have that
    number. References missing either part are skipped: they cannot be
    resolved, and an unresolvable reference is simply not a tracker signal.
    """
    raw = pr_data.get("closingIssuesReferences") or []
    if not isinstance(raw, list):
        return []
    targets: list[tuple[int, str]] = []
    for ref in raw:
        if not isinstance(ref, dict):
            continue
        number = ref.get("number")
        repository = ref.get("repository")
        if not isinstance(number, int) or not isinstance(repository, dict):
            continue
        owner = repository.get("owner")
        name = repository.get("name")
        login = owner.get("login") if isinstance(owner, dict) else None
        if not isinstance(login, str) or not isinstance(name, str):
            continue
        targets.append((number, f"{login}/{name}"))
    return targets


#: Consecutive TRANSIENT ``gh issue view`` failures tolerated per closing
#: issue before the lookup refuses (hstack#1975). The lookup is the ``gh``
#: call per closing reference that the structural follow-up signal (hstack#1764)
#: added to every classifier run, so without tolerance a single rate-limit or
#: network hiccup hard-failed the pre-push medium gate, own-pr routing and the
#: Claude daemon's follow-up probe (which then fails closed to "is follow-up").
#: The value mirrors the operator's #1974 ruling for guard monitoring failures:
#: tolerate 3 consecutive, re-trying each time, refuse on the 4th. It stays
#: bounded so a PERSISTENT failure is still loud -- never "closes nothing".
CLOSING_ISSUE_LOOKUP_TRANSIENT_TOLERANCE = 3

#: Linear back-off base between re-tries: re-try ``n`` waits ``n * base``.
DEFAULT_CLOSING_ISSUE_RETRY_BACKOFF_SECONDS = 2.0

#: Override for the back-off base (non-negative float seconds); a malformed
#: value refuses loudly instead of silently falling back to the default.
CLOSING_ISSUE_RETRY_BACKOFF_ENV = "OWN_PR_REVIEW_STATE_RETRY_BACKOFF_SECONDS"


def _closing_issue_retry_backoff() -> float:
    """Back-off base in seconds, from :data:`CLOSING_ISSUE_RETRY_BACKOFF_ENV`."""
    raw = os.environ.get(CLOSING_ISSUE_RETRY_BACKOFF_ENV)
    if raw is None or raw == "":
        return DEFAULT_CLOSING_ISSUE_RETRY_BACKOFF_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not value >= 0.0:
        raise SystemExit(
            f"own_pr_review_state: {CLOSING_ISSUE_RETRY_BACKOFF_ENV}={raw!r} is "
            "not a non-negative number of seconds"
        )
    return value


def _issue_title_lookup_failure(
    exc: Exception, number: int, repo: str, attempts: int
) -> SystemExit:
    """The loud ``SystemExit`` for a failed closing-issue title lookup."""
    if isinstance(exc, FileNotFoundError):
        return SystemExit("own_pr_review_state: gh CLI not found on PATH")
    if isinstance(exc, subprocess.CalledProcessError):
        cause = f"exited {exc.returncode}: {(exc.stderr or '').strip()}"
    else:
        cause = "timed out after 60s"
    return SystemExit(
        f"own_pr_review_state: gh issue view {repo}#{number} failed "
        f"{attempts} consecutive time(s) (tolerance "
        f"{CLOSING_ISSUE_LOOKUP_TRANSIENT_TOLERANCE} transient) while "
        "resolving the closing-issue title that decides whether this PR is a "
        f"deferral follow-up; last failure {cause}"
    )


def _gh_issue_title_once(number: int, repo: str) -> str:
    """One title read: REST (ETag-cached, hstack#6502), else ``gh issue view``, whose error is raised as-is."""
    return rest_or_legacy(
        f"{repo}#{number} (title)",
        lambda: str(rest_issue_view(number, repo, "title")["title"] or "").strip(),
        lambda: _gh_issue_view_title(number, repo),
    )


def _gh_issue_view_title(number: int, repo: str) -> str:
    """One ``gh issue view`` (GraphQL) title read; raises the subprocess error as-is."""
    cmd = [
        "gh", "issue", "view", str(number), "--repo", repo,
        "--json", "title", "--jq", ".title",
    ]
    result = run_with_backoff(
        lambda: subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60),
        f"gh issue view {repo}#{number}", transient=False,
    )
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, cmd, result.stdout, result.stderr)
    return result.stdout.strip()


def _fetch_closing_issue_title(number: int, repo: str) -> str:
    """Title of one closing issue via ``gh issue view``.

    A non-zero exit or a timeout is re-tried up to
    :data:`CLOSING_ISSUE_LOOKUP_TRANSIENT_TOLERANCE` times, each re-try
    announced on stderr (no tolerance is silent); the next failure refuses
    loudly. A missing ``gh`` binary is not transient and refuses at once.
    """
    backoff = _closing_issue_retry_backoff()
    limit = CLOSING_ISSUE_LOOKUP_TRANSIENT_TOLERANCE
    for attempt in range(1, limit + 2):
        try:
            return _gh_issue_title_once(number, repo)
        except FileNotFoundError as exc:
            raise _issue_title_lookup_failure(exc, number, repo, attempt) from exc
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            if attempt > limit:
                raise _issue_title_lookup_failure(exc, number, repo, attempt) from exc
            delay = attempt * backoff
            print(
                f"own_pr_review_state: gh issue view {repo}#{number} transient "
                f"failure {attempt}/{limit} ({type(exc).__name__}); "
                f"re-trying in {delay:g}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise AssertionError("unreachable: the loop returns or raises")


def gh_pr_view(pr: int, repo: str | None) -> JsonObject:
    """The ``gh pr view <pr> --json ...`` payload; every failure is a loud ``SystemExit``.

    Read over REST first (ETag-cached, hstack#6502: :mod:`_own_pr_review_state_rest`), in the same shape; when REST
    cannot answer, the GraphQL ``gh pr view`` below is the named fallback. The identity pin and the closing-issue
    titles are the caller's (``own_pr_review_state._fetch_pr_data``).
    """
    return rest_or_legacy(
        f"PR #{pr}",
        lambda: rest_pr_view(pr, repo),
        lambda: _decode_pr_view(_run_pr_view(_pr_view_command(pr, repo))),
    )


def _pr_view_command(pr: int, repo: str | None) -> list[str]:
    cmd = [
        "gh",
        "pr",
        "view",
        str(pr),
        "--json",
        "comments,reviews,headRefOid,headRefName,baseRefName,title,"
        # The issues this PR closes. gh exports their NUMBERS, not their
        # titles; _own_pr_review_state_chain.resolve_trackers fetches the titles that
        # carry the structural follow-up signal (hstack#1764).
        "closingIssuesReferences,"
        # The PR's own owner/name when no --repo was given: a ledger-mode
        # real-fix branch names its tracker there (hstack#4702).
        "url,"
        # A partial theme follow-up names its tracker in the body (`Sections:` plus `Refs #N` or
        # `Partially addresses #N`): _own_pr_review_state_chain.partial_theme_candidates reads it, and its
        # `Sections:` line scopes a theme tracker's originals digest (_theme_inventory_scope).
        "body,"
        # The head's checks, read through the shared tests-green predicate so
        # a red medium_only_defer head is routed by --ci-red-cause (hstack#1683).
        "statusCheckRollup,"
        # A head conflicting with its base gets no pull_request run at all: _own_pr_review_state_dirty reads these
        # FIRST, so the owner is told to resolve the conflict instead of waiting on a review that never starts.
        "mergeable,mergeStateStatus,"
        # ``hstack-sync`` asserts pure canonical propagation: such a PR is never a deferral follow-up, whatever
        # its ``Fixes <tracker>`` lines say (hstack#6313).
        "labels",
    ]
    if repo:
        cmd.extend(["--repo", repo])
    return cmd


def _run_pr_view(cmd: list[str]) -> str:
    """stdout of the ``gh pr view`` *cmd*."""
    try:
        result = run_with_backoff(
            lambda: subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60), "gh pr view",
            transient=False,
        )
        if result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, cmd, result.stdout, result.stderr)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(
            f"own_pr_review_state: gh pr view exited "
            f"{exc.returncode}: {exc.stderr.strip()}"
        ) from exc
    except FileNotFoundError as exc:
        raise SystemExit(
            "own_pr_review_state: gh CLI not found on PATH"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(
            "own_pr_review_state: gh pr view timed out after 60s"
        ) from exc
    return result.stdout


def _decode_pr_view(stdout: str) -> JsonObject:
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise SystemExit(
            f"own_pr_review_state: failed to parse gh JSON output: {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise SystemExit(
            "own_pr_review_state: gh pr view returned non-object JSON"
        )
    return parsed
