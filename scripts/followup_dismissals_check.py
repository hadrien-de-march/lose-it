#!/usr/bin/env python3
"""Re-run the follow-up gate at the merge boundary, where ``review.grades_originals`` is on.

Run by ``pre-merge-checks.d/followup-dismissals.sh``, which ``guarded-gh-pr-merge.sh`` runs LAST on every route,
after every other pre-merge check.

The gate already runs ``followup_deferral_gate.py`` when it starts judging a pull request. Between that read and the
merge call, an acceptance comment (``NOT WORTH FIXING``) can be edited, its author can lose write access, or a tracker
can gain a finding. The merge then closes the tracker on a grade that no longer stands. This check asks the same gate
again right before the merge, so it reads those facts live: every DISMISSED original, every unresolved one, and the
tracker inventory the verdict graded.

``--medium-blocks-merge 0``: whether a new MEDIUM may be deferred was already decided by the first run.

Only a repository whose Agent Review grades a follow-up's originals is concerned, so with ``review.grades_originals``
off on the BASE branch (the default) this answers 0 and calls no GitHub API. A pull request that cannot be a
follow-up costs one read of its metadata.

The base configuration is read from the ref the merge script fetched for this run (``$HSTACK_MERGE_GATE_BASE_READ_REF``)
and, run by a caller that sets none, from a fresh private fetch of the base; never from the pull request's tree.

Exit status: 0 proceed; 3 the follow-up gate refused; 2 something could not be read, which also refuses.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _own_pr_review_state_policy import ReviewKnobError, read_review_grades_originals  # noqa: E402
from git_fetch_locked import fetch_private_base  # noqa: E402

BASE_REF_ENV = "HSTACK_MERGE_GATE_BASE_READ_REF"
PRIVATE_REF_TOOL = "hstack-followup-dismissals"
UNREADABLE_EXIT = 2
PR_FIELDS = "title,headRefName,closingIssuesReferences,body"
_GIT_SECONDS = 60


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True, timeout=_GIT_SECONDS).stdout


def base_config(base: str) -> str:
    """The base branch's ``.hstack.yaml``; an empty text when the base carries none (every knob at its default)."""
    ref = os.environ.get(BASE_REF_ENV) or fetch_private_base(".", base, PRIVATE_REF_TOOL)
    if not _git("ls-tree", "--name-only", f"{ref}^{{commit}}", ".hstack.yaml").strip():
        return ""
    return _git("show", f"{ref}:.hstack.yaml")


def grades_originals(base: str) -> bool:
    """The knob on the base branch. A text that never names it leaves it at its default, with no YAML parser needed;
    a YAML key can be spelled another way only with a backslash escape, so a text holding one is parsed."""
    text = base_config(base)
    if "grades_originals" not in text and "\\" not in text:
        return False
    return read_review_grades_originals(base, show_base=lambda _base: text)


def run_gate(repo: str, pr: int) -> int:
    """The follow-up gate's own exit status, on metadata read now."""
    with tempfile.TemporaryDirectory(prefix="followup-dismissals-") as scratch:
        payload = Path(scratch) / "pr.json"
        with payload.open("w", encoding="utf-8") as sink:
            read = subprocess.run([sys.executable, str(HERE / "gh_pr_view_rest.py"), str(pr), "--repo", repo,
                                   "--json", PR_FIELDS], stdout=sink, check=False)
        if read.returncode != 0:
            print(f"followup-dismissals: REFUSED: the metadata of {repo}#{pr} could not be read (exit "
                  f"{read.returncode}, its cause is above); the follow-up gate cannot run", file=sys.stderr)
            return UNREADABLE_EXIT
        return subprocess.run([sys.executable, str(HERE / "followup_deferral_gate.py"), "--repo", repo, "--pr", str(pr),
                               "--pr-json", str(payload), "--medium-blocks-merge", "0"], check=False).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--base", required=True)
    args = parser.parse_args(argv)
    try:
        graded = grades_originals(args.base)
    except (ReviewKnobError, ImportError, OSError, subprocess.SubprocessError) as exc:
        detail = (getattr(exc, "stderr", None) or "").strip()
        print(f"followup-dismissals: REFUSED: review.grades_originals of {args.base} could not be read: {exc} {detail}",
              file=sys.stderr)
        return UNREADABLE_EXIT
    if not graded:
        print(f"followup-dismissals: review.grades_originals is off on {args.base}; no graded original to re-check",
              file=sys.stderr)
        return 0
    rc = run_gate(args.repo, args.pr)
    if rc != 0:
        print(f"followup-dismissals: REFUSED: followup_deferral_gate.py exited {rc} for {args.repo}#{args.pr} "
              "(see its line above)", file=sys.stderr)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
