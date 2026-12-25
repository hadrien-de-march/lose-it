#!/usr/bin/env python3
"""``review.test_only_high`` for the merge gate, and for an agent that files a deferral by hand.

``gate`` is called by ``guarded-gh-pr-merge.sh`` when the BASE config names the setting. It reads the setting and the
file list from the base commit the gate already refreshed (never from the pull request), applies the shared rule
(``_own_pr_review_state_test_high.fold_verdict``) to every verdict of the head, and writes the comments and reviews the
gate then validates: a deferrable HIGH reads as a MEDIUM tagged ``[HIGH]``, so it needs the same validated tracker and
cross-link. Its first output line is how many HIGHs moved, the second why a HIGH still blocks (empty when none does).

Nothing moves unless the classifier answers ``test_only_high_defer`` for the same rows. So a deferral follow-up, a
parent whose deferral rounds are spent, an ``ultramerge`` pull request (its own route) and a head whose newest verdict
holds no such HIGH are validated exactly as printed. GitHub is asked only when the payload cannot rule a follow-up out,
or when a HIGH would move and the payload does not list every file the pull request changes.

``verdict`` prints the current head's verdict as its deferral is filed from: the ``--verdict-file`` of
``codex_own_pr.deferral_theme_tracker`` and ``codex_own_pr.deferral_tracker_key``.

Exit status: 0 with the answer; 2 when anything could not be read (the gate refuses the merge on it).

Guard tests: tests/test_test_only_high_readers.py
"""

from __future__ import annotations

import argparse
import functools
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _own_pr_review_state_test_high_route as route  # noqa: E402
import own_pr_review_state as ors  # noqa: E402
from _own_pr_review_state_parse import JsonObject  # noqa: E402
from _own_pr_review_state_policy import ReviewKnobError  # noqa: E402
from _own_pr_review_state_test_high import Fold, TestOnlyHigh, read_test_only_high  # noqa: E402
from followup_deferral_gate import may_be_followup, shape_error  # noqa: E402

FOLLOWUP_REASON = "a deferral follow-up fixes its HIGHs in place"
FetchPr = Callable[[int, "str | None"], JsonObject]


class FoldError(RuntimeError):
    """An input that could not be read; nothing is guessed from it."""


def _git(repo_root: Path, *args: str) -> str:
    try:
        done = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True, timeout=60,
                              check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FoldError(f"git {args[0]} did not answer: {exc}") from exc
    if done.returncode != 0:
        raise FoldError(f"git {' '.join(args)} exited {done.returncode}: {done.stderr.strip()[:200]}")
    return done.stdout


def _rows(path: Path) -> list[object]:
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FoldError(f"cannot read {path}: {exc}") from exc
    if not isinstance(rows, list):
        raise FoldError(f"{path} holds a {type(rows).__name__}, not a list of comments")
    return rows


def _pr_payload(args: argparse.Namespace) -> JsonObject:
    try:
        payload = json.loads(args.pr_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FoldError(f"cannot read --pr-json {args.pr_json}: {exc}") from exc
    problem = shape_error(args.repo, payload, args.pr_json)
    if problem is not None:
        raise FoldError(problem)
    return dict(payload)


def _refusal(pr_data: JsonObject, read_policy: Callable[[str], TestOnlyHigh],
             list_files: Callable[[JsonObject], frozenset[str]]) -> str | None:
    """Why the classifier does not defer the HIGHs of *pr_data* as test-only; ``None`` when it does."""
    strict = functools.partial(ors.classify, medium_blocks_merge=True)
    try:
        result = route.defer_test_only_highs(
            ors.classify(pr_data), pr_data, strict, read_policy=read_policy, list_files=list_files)
    except ValueError as exc:
        raise FoldError(f"the verdict cannot be classified: {exc}") from exc
    if result["state"] == route.STATE:
        return None
    return FOLLOWUP_REASON if result.get("is_followup") else f"{result['state']}: {result['rationale']}"


def _fold_all(sources: list[list[object]], pr_json: JsonObject, policy: TestOnlyHigh,
              files: frozenset[str]) -> tuple[list[list[object]], int, str]:
    """Each list with the rule applied to the verdicts of the head, how many HIGHs moved, and why one did not."""
    folds: list[Fold] = []
    folded = [route.fold_rows(rows, str(pr_json.get("headRefOid") or ""), policy, files, folds) for rows in sources]
    reason = next((fold.reason for fold in reversed(folds) if fold.reason), "")
    return folded, sum(fold.moved for fold in folds), reason


def gate(args: argparse.Namespace, fetch_pr_data: FetchPr) -> tuple[int, str]:
    """Write the rows the merge gate validates; how many HIGHs moved, and why one still blocks."""
    policy = read_test_only_high(
        args.base_ref, show_base=lambda _base: _git(args.repo_root, "show", f"{args.read_ref}:.hstack.yaml"))
    sources = [_rows(args.comments), _rows(args.reviews)]
    pr_json, files = _pr_payload(args), frozenset[str]()
    folded, moved, reason = sources, 0, ""
    if policy.defer:
        names = _git(args.repo_root, "ls-tree", "-r", "-z", "--name-only", args.read_ref)
        files = frozenset(name for name in names.split("\0") if name)
        folded, moved, reason = _fold_all(sources, pr_json, policy, files)
    if moved:  # a longer list can only block more HIGHs, so the pull request's own files are read only now
        files |= route.changed_files(pr_json)
        folded, moved, reason = _fold_all(sources, pr_json, policy, files)
    if moved:
        pr_data = fetch_pr_data(args.pr, args.repo) if may_be_followup(pr_json) else pr_json
        published: JsonObject = {"comments": sources[0], "reviews": sources[1]}
        refusal = _refusal({**pr_data, **published}, lambda _base: policy, lambda _pr_data: files)
        if refusal is not None:
            folded, moved, reason = sources, 0, refusal
    for path, rows in zip((args.out_comments, args.out_reviews), folded):
        path.write_text(json.dumps(rows), encoding="utf-8")
    return moved, reason


def verdict(args: argparse.Namespace, fetch_pr_data: FetchPr) -> str:
    """The current head's verdict, its test-only HIGHs in the MEDIUM section when the head may defer them."""
    pr_data = fetch_pr_data(args.pr, args.repo)
    if _refusal(pr_data, read_test_only_high, route.known_files) is None:
        pr_data = route.deferrable_pr_data(pr_data, route.STATE)
    head = str(pr_data.get("headRefOid") or "")
    body = ors._latest_review_at_head(ors.trusted_publications(pr_data), head) if head else None
    if not body:
        raise FoldError(f"{args.repo} PR #{args.pr} has no Agent Review verdict at its head {head or '(unknown)'}")
    return str(body)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=str(__doc__).splitlines()[0])
    modes = parser.add_subparsers(dest="mode", required=True)
    for name in ("gate", "verdict"):
        mode = modes.add_parser(name)
        mode.add_argument("--repo", required=True, help="owner/name")
        mode.add_argument("--pr", required=True, type=int)
    reader = modes.choices["gate"]
    reader.add_argument("--base-ref", required=True, help="the base branch's name, for messages")
    reader.add_argument("--read-ref", required=True, help="the refreshed base commit the setting is read from")
    for flag in ("--repo-root", "--pr-json", "--comments", "--reviews", "--out-comments", "--out-reviews"):
        reader.add_argument(flag, required=True, type=Path)
    return parser


def main(argv: list[str] | None = None, *, fetch_pr_data: FetchPr = ors._fetch_pr_data) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.mode == "verdict":
            print(verdict(args, fetch_pr_data))
            return 0
        moved, reason = gate(args, fetch_pr_data)
    except (FoldError, ReviewKnobError, SystemExit) as exc:
        print(f"review_test_high_fold: PR #{args.pr}: {exc}", file=sys.stderr)
        return 2
    print(moved)
    print(" ".join(reason.split()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
