#!/usr/bin/env python3
"""File hstack issues for consumer Agent Review REDIRECT_TO_HSTACK entries.

Use this during HStack propagation. Consumer sync PRs should not patch
HStack-managed content locally just to satisfy downstream Agent Review;
the canonical feedback belongs in the HStack repo. Regular blocking
findings against drifted or consumer-owned files are intentionally ignored
by this helper and must still be fixed in the consumer PR.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# gh identity pinning and the gh runner (hstack#1977), and the verdict reader,
# each beside this file. Re-exported so ``run_gh``/``run_gh_json`` below stay
# this module's own patchable functions.
from sync_review_feedback_gh import (  # noqa: E402,F401 — re-exported
    DEFAULT_HSTACK_REPO,
    GhIdentity,
    _run_gh_text,
    argv_repo,
    pin_repo_identities,
)

# The ONE parser and matcher of REDIRECT_TO_HSTACK entries, shared with the
# merge gate so the two cannot disagree about what a comment says (hstack#1616).
try:
    from redirect_entry_ingest import (  # noqa: E402,F401 — parse_redirect_entries is re-exported
        ENTRY_OPENING_LINE,
        ISSUE_BODY_ENCODING_MARKER,
        comment_bodies_or_none,
        encode_title_for_body,
        issue_body_carries_entry,
        issue_body_detail,
        parse_redirect_entries,
    )
except ModuleNotFoundError as _exc:  # noqa: E402
    if _exc.name != "redirect_entry_ingest":
        raise
    raise SystemExit(
        "hstack-sync-review-feedback: cannot import redirect_entry_ingest, the one "
        "parser of REDIRECT_TO_HSTACK entries this script shares with "
        "guarded-gh-pr-merge.sh (hstack#1616). Refusing rather than filing issues "
        "the merge gate might read differently.\n"
        f"  expected at: {Path(__file__).resolve().parent / 'redirect_entry_ingest.py'}\n"
        "  fix: re-run hstack sync, which ships it beside this file"
    ) from _exc

from sync_review_feedback_findings import (  # noqa: E402,F401 — re-exported
    AGENT_REVIEW_BOT_LOGINS,
    REVIEW_SHA_RE,
    Finding,
    body_targets_head_sha,
    comment_author_login,
    extract_findings,
    flatten_issue_comment_pages,
    is_agent_review_feedback,
    lossy_title_warning,
    parse_redirect_findings,
    refuse_omitted_entries,
)

# The section text (hstack#4841), and the ONE open tracker it is filed to, beside this file.
from sync_redirect_tracker import TRACKER_TITLE, Gh, file_sections, run_with_body_file  # noqa: E402
from sync_review_feedback_release import (  # noqa: E402,F401 — re-exported
    comment_marker,
    hstack_version_from_config,
    section_comments,
)

# One sentence, appended to the issue body when the channel was dropped. The
# matcher checks its expected parts by SUBSTRING, so an extra paragraph here
# cannot break the match it performs against this same body.
LOSSY_TITLE_DISCLOSURE = (
    "Suggested-issue title fidelity: the exact-bytes title channel was dropped "
    "from that Agent Review comment because the assembled body exceeded the "
    "GitHub comment limit, so the title above was recovered from the RENDERED "
    "cell and is not guaranteed to be byte-for-byte what the reviewer emitted "
    "(a literal `|` renders as `&#124;`, and the two cannot be told apart from "
    "the cell alone). The reviewer original is in the runner log of that review."
)


def run_gh_json(args: list[str]) -> object:
    stdout = _run_gh_text(args)
    try:
        return json.loads(stdout or "null")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh {' '.join(args)} returned invalid JSON: {exc}") from exc


def run_gh(args: list[str]) -> str:
    return _run_gh_text(args).strip()


def repo_from_pr_url(pr_ref: str) -> str | None:
    match = re.match(r"^https://github\.com/([^/]+/[^/]+)/pull/\d+/?$", pr_ref)
    return match.group(1) if match else None


def normalize_repo_label(repo: str) -> str:
    name = repo.rsplit("/", 1)[-1]
    known = {
        "Quant" + "Trading" + "Poule": "QTP",
        "Kieu" + "LLM": "KLLM",
    }
    return known.get(name, name)


def fetch_issue_comments(repo: str, pr_number: int) -> list[dict[str, object]]:
    payload = run_gh_json(
        [
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/issues/{pr_number}/comments",
        ]
    )
    return flatten_issue_comment_pages(payload)


def issue_body(repo: str, pr: dict[str, object], finding: Finding) -> str:
    pr_number = pr.get("number")
    pr_url = pr.get("url")
    head = pr.get("headRefName") or "<unknown>"
    title = pr.get("title") or "<unknown>"
    severity_label = "canonical redirect" if finding.severity == "REDIRECT_TO_HSTACK" else finding.severity
    return (
        # HEADER REGION, before any field: see redirect_entry_ingest.issue_body_is_tagged and _marker_led_blocks.
        f"{ISSUE_BODY_ENCODING_MARKER}\n"
        f"{ENTRY_OPENING_LINE}\n\n"
        f"Source PR: {pr_url}\n"
        f"Source repo: `{repo}`\n"
        f"Source PR number: #{pr_number}\n"
        f"Source branch: `{head}`\n"
        f"Source title: {title}\n"
        f"Review source: {finding.source}\n"
        f"Severity: {severity_label}\n"
        f"Redirect entry: {finding.entry_index}\n"
        # The path VERBATIM and the title ENCODED, and the difference is not an
        # inconsistency: the path arrives already encoded by agent-review.sh,
        # the title arrives RAW on the base64 channel. See the OWNERSHIP
        # paragraph above ``_encode_for_body``. The one matcher of this body,
        # redirect_entry_ingest.issue_body_carries_entry, reads it back the
        # same way for the dedup search here and for the merge gate.
        f"Path: `{finding.path}`\n\n"
        f"Finding title: {encode_title_for_body(finding.title)}\n\n"
        f"Finding detail:\n{issue_body_detail(finding)}\n\n"
        + (f"{LOSSY_TITLE_DISCLOSURE}\n\n" if finding.title_from_lossy_cell else "")
        + "Propagation policy: downstream sync PRs should not patch HStack-managed "
        "canonical content locally or block propagation on Agent Review feedback "
        "against that content. Track and fix the canonical defect in HStack, then "
        "let the consumer sync PR merge once non-review gates are green.\n"
    )


def consumer_hstack_version(repo: str, head_sha: str) -> str:
    """The ``hstack_version`` the consumer PR pins at ``head_sha``, from its ``.hstack.yaml``."""
    source = f"{repo}@{head_sha}:.hstack.yaml"
    payload = run_gh_json(["api", f"repos/{repo}/contents/.hstack.yaml?ref={head_sha}"])
    content = payload.get("content") if isinstance(payload, dict) else None
    if not isinstance(content, str):
        raise RuntimeError(f"cannot read {source}: observed {payload!r}")
    try:
        text = base64.b64decode(content).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise RuntimeError(f"cannot decode {source}: {exc}") from exc
    return hstack_version_from_config(text, source)


def run_gh_with_body(args: list[str], body: str) -> str:
    """``gh <args> --body-file <file holding body>``; the file is removed whatever happens."""
    return run_with_body_file(args, body, run_gh)


def post_redirect_comment(repo: str, pr_ref: str, issue_numbers: list[int], review_sha: str) -> None:
    issue_refs = ", ".join(f"hstack#{number}" for number in issue_numbers)
    body = (
        f"HStack sync Agent Review redirected to {issue_refs}\n"
        f"**SHA:** `{review_sha}`\n\n"
        "Canonical Agent Review feedback from this propagation PR has been filed "
        "upstream in HStack. Per HStack propagation policy, this sync PR may merge "
        "once non-review gates are green; the canonical fixes are tracked in the "
        f"linked HStack issue(s): {issue_refs}.\n"
    )
    run_gh_with_body(["pr", "comment", pr_ref, "--repo", repo], body)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("pr", help="consumer PR number or GitHub PR URL")
    parser.add_argument("--repo", help="consumer repo, e.g. owner/name")
    parser.add_argument("--hstack-repo", default=DEFAULT_HSTACK_REPO)
    parser.add_argument("--include-low", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--hstack-version",
        help="the hstack version each section names on its Release: line (default: the PR head's .hstack.yaml pin)",
    )
    args = parser.parse_args()

    repo = args.repo or repo_from_pr_url(args.pr)
    if not repo:
        parser.error("--repo is required when PR is not a GitHub URL")
    pin_repo_identities(repo, args.hstack_repo)

    pr = fetch_pr(repo, args.pr)
    findings = extract_findings(pr, include_low=args.include_low)
    if not findings:
        print("No Agent Review findings found to redirect.")
        return 0

    version = args.hstack_version or consumer_hstack_version(repo, str(pr.get("headRefOid") or ""))
    issue_numbers = file_findings(
        repo, pr, findings, hstack_repo=args.hstack_repo, dry_run=args.dry_run, hstack_version=version
    )

    if not args.dry_run and issue_numbers:
        post_redirect_comment(repo, args.pr, issue_numbers, str(pr.get("headRefOid") or ""))
        print("Posted propagation redirect comment.")
    return 0


def fetch_pr(repo: str, pr_ref: str) -> dict[str, object]:
    """The consumer PR's metadata plus every issue comment on it."""
    pr = run_gh_json(
        [
            "pr",
            "view",
            pr_ref,
            "--repo",
            repo,
            "--json",
            "number,url,title,headRefName,headRefOid,latestReviews",
        ]
    )
    if not isinstance(pr, dict):
        raise RuntimeError("gh pr view returned a non-object payload")
    pr["comments"] = fetch_issue_comments(repo, int(pr["number"]))
    return pr


def tracker_gh() -> Gh:
    """This module's gh calls, looked up at call time so a test can replace ``run_gh``/``run_gh_json``."""
    return Gh(json=lambda args: run_gh_json(args), text=lambda args: run_gh(args),
              with_body=lambda args, body: run_gh_with_body(args, body))


def file_findings(
    repo: str,
    pr: dict[str, object],
    findings: list[Finding],
    *,
    hstack_repo: str,
    dry_run: bool,
    hstack_version: str,
) -> list[int]:
    """Append this PR head's section to the ONE open tracker; return its number, empty on a dry run.

    One open tracker for every release, not one issue per release (hstack#4841 filed one per release,
    one per finding per consumer before it). Each finding is one block, exactly the per-entry body
    ``issue_body`` wrote before, so the gate's matcher reads it unchanged, under a ``Release:`` line
    naming ``hstack_version``. A rerun skips a part only when a comment of a tracker of the title,
    open or closed, still holds its whole text, not its marker alone (#4912).
    """
    if dry_run:
        print(f"DRY RUN: would append {len(findings)} finding(s) to: {TRACKER_TITLE}")
        return []
    blocks = [issue_body(repo, pr, finding) for finding in findings]
    comments = section_comments(
        normalize_repo_label(repo), int(str(pr["number"])), str(pr["url"]), str(pr.get("headRefOid") or ""), blocks,
        hstack_version,
    )
    return file_sections(tracker_gh(), hstack_repo, comments)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"hstack-sync-review-feedback: {exc}", file=sys.stderr)
        raise SystemExit(1)
