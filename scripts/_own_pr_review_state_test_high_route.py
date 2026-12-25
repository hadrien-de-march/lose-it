"""The classifier's ``test_only_high_defer`` route (``review.test_only_high``, founders' decision 2026-12-23).

A verdict that classifies as blocked by its HIGHs is read a second time with the shared rule applied
(``_own_pr_review_state_test_high.fold_verdict``). When that reading is an ordinary MEDIUM deferral, the state is
``test_only_high_defer``, its own name so a board can count it; in every other case the first reading stands.

The tools that ACT on such a deferral read the verdict through the same fold: :func:`deferrable_reading` for one body
(the merge janitor), :func:`deferrable_pr_data` for a pull request payload (the re-stamp), :func:`fold_rows` for the
rows of the guarded merge (``review_test_high_fold.py``).

Guard tests: tests/test_test_only_high_route.py, tests/test_test_only_high_readers.py
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Sequence

from _gh_rest_etag_cache import RestRateLimited, RestUnavailable, get_all
from _own_pr_review_state_parse import _SHA_RE, JsonObject
from _own_pr_review_state_policy import ReviewKnobError, git_cwd
from _own_pr_review_state_test_high import Fold, TestOnlyHigh, fold_verdict, read_test_only_high

STATE = "test_only_high_defer"
_DEFERRED = "medium_only_defer"
_PR_URL_RE = re.compile(r"\Ahttps://[^/]+/([^/]+/[^/]+)/pull/(\d+)")
#: ``gh pr view --json files`` cuts its list at 100 entries, and GitHub's own listing ends at 3,000.
_PAYLOAD_FILES_CAP, _LISTED_FILES_CAP = 100, 3000


def _blocked_by_high(result: JsonObject) -> bool:
    """Whether the HIGH count alone routed *result*, directly or through the round cap."""
    high = result.get("high")
    routed = result.get("routed_state", result.get("state"))
    return routed == "high_findings" and isinstance(high, int) and high > 0


def has_ultramerge(pr_data: JsonObject) -> bool:
    """Whether the pull request carries ``ultramerge``: that label has its own HIGH deferral, left as it is."""
    labels = pr_data.get("labels")
    return isinstance(labels, list) and any(
        (label.get("name") if isinstance(label, dict) else label) == "ultramerge" for label in labels)


def base_files(base_ref: str) -> frozenset[str]:
    """Every file of ``origin/<base_ref>``; unreadable raises, since a program file could then go unseen."""
    argv = ["git", "ls-tree", "-r", "-z", "--name-only", f"origin/{base_ref}"]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, check=True, timeout=60, cwd=git_cwd())
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReviewKnobError(f"cannot list the files of origin/{base_ref} for review.test_only_high: {exc}") from exc
    return frozenset(name for name in done.stdout.split("\0") if name)


def _listed_files(pr_data: JsonObject, list_rows: Callable[[str], list[object]]) -> list[object]:
    named = _PR_URL_RE.match(str(pr_data.get("url") or ""))
    if named is None:
        raise ReviewKnobError("cannot list the pull request's files for review.test_only_high: its payload has no url")
    try:
        return list_rows(f"repos/{named.group(1)}/pulls/{named.group(2)}/files")
    except (RestUnavailable, RestRateLimited) as exc:
        raise ReviewKnobError(f"cannot list the pull request's files for review.test_only_high: {exc}") from exc


def changed_files(pr_data: JsonObject, list_rows: Callable[[str], list[object]] = get_all) -> frozenset[str]:
    """Every file the pull request changes: one it adds is in no listing of the base. A list that cannot be read whole
    raises, since a program file could then go unseen."""
    rows = pr_data.get("files")
    if not isinstance(rows, list) or not 0 < len(rows) < _PAYLOAD_FILES_CAP:
        rows = _listed_files(pr_data, list_rows)
    names = [(row.get("path") or row.get("filename")) if isinstance(row, dict) else None for row in rows]
    read = frozenset(name for name in names if isinstance(name, str) and name)
    if not names or len(names) >= _LISTED_FILES_CAP or not all(isinstance(name, str) and name for name in names):
        raise ReviewKnobError(f"the pull request's file list is not whole ({len(names)} row(s), {len(read)} named), "
                              "so review.test_only_high cannot tell which files it adds")
    return read


def known_files(pr_data: JsonObject) -> frozenset[str]:
    """The files a HIGH of *pr_data* could name: those of its base, and those it changes."""
    return base_files(str(pr_data.get("baseRefName") or "main")) | changed_files(pr_data)


def defer_test_only_highs(
    result: JsonObject, pr_data: JsonObject, reclassify: Callable[[JsonObject], JsonObject], *,
    read_policy: Callable[[str], TestOnlyHigh] = read_test_only_high,
    list_files: Callable[[JsonObject], frozenset[str]] = known_files,
) -> JsonObject:
    """*result*, or the ``test_only_high_defer`` reading of the same pull request when the base allows it."""
    if not _blocked_by_high(result) or result.get("is_followup") is not False or has_ultramerge(pr_data):
        return result
    policy = read_policy(str(pr_data.get("baseRefName") or "main"))
    if not policy.defer:
        return result
    files = list_files(pr_data)
    folds: list[Fold] = []
    folded = reclassify(_folded(pr_data, policy, files, folds))
    if folded.get("state") != _DEFERRED or not any(fold.moved for fold in folds):
        why = next((fold.reason for fold in reversed(folds) if fold.reason), "")
        return {**result, "rationale": f"{result['rationale']}. Not deferred as test-only: {why}"} if why else result
    return {**folded, "state": "test_only_high_defer", "test_only_highs": result["high"],
            "rationale": f"HIGH={result['high']}, every one only in files review.test_only_high declares as tests: "
                         f"file the deferral, the follow-up is due 24 h after the merge. {folded['rationale']}"}


def _folded(pr_data: JsonObject, policy: TestOnlyHigh, files: frozenset[str], folds: list[Fold]) -> JsonObject:
    """*pr_data* with the rule applied to each comment and review that names the current head."""
    head = str(pr_data.get("headRefOid") or "")
    lists = {key: fold_rows(rows, head, policy, files, folds) for key in ("comments", "reviews")
             if isinstance(rows := pr_data.get(key), list)}
    return {**pr_data, **lists}


def fold_rows(
    rows: Sequence[object], head: str, policy: TestOnlyHigh, files: frozenset[str], folds: list[Fold]
) -> list[object]:
    """*rows* with the rule applied to each body whose ``**SHA:**`` is *head*; every answer is added to *folds*.

    For a pull request that is no deferral follow-up: the caller has proven it.
    """
    def fold(row: object) -> object:
        body = row.get("body") if isinstance(row, dict) else None
        named = _SHA_RE.search(body) if isinstance(body, str) else None
        if not isinstance(row, dict) or not isinstance(body, str) or named is None or named.group(1) != head:
            return row
        folds.append(fold_verdict(body, policy, is_followup=False, program_files=files))
        return {**row, "body": folds[-1].body}

    return [fold(row) for row in rows]


def deferrable_reading(
    pr_data: JsonObject, *, read_policy: Callable[[str], TestOnlyHigh] = read_test_only_high,
    list_files: Callable[[JsonObject], frozenset[str]] = known_files,
) -> Callable[[str], str]:
    """``verdict body -> the body its deferral is filed from``, for a head the classifier answered :data:`STATE`.

    *pr_data* carries ``baseRefName`` and ``url`` (or ``files``).
    """
    policy = read_policy(str(pr_data.get("baseRefName") or "main"))
    files = list_files(pr_data) if policy.defer else frozenset()
    return lambda body: fold_verdict(body, policy, is_followup=False, program_files=files).body


def deferrable_pr_data(pr_data: JsonObject, state: str) -> JsonObject:
    """*pr_data* as the deferral of a *state* head reads it: unchanged unless *state* is :data:`STATE`."""
    if state != STATE:
        return pr_data
    policy = read_test_only_high(str(pr_data.get("baseRefName") or "main"))
    return _folded(pr_data, policy, known_files(pr_data), []) if policy.defer else pr_data
