#!/usr/bin/env python3
"""Open ONE pull request with the ledger of the sections the proven-gone sweep closes. The weekly job's script.

``.github/workflows/tracker-proven-gone.yml`` runs it (knobs: ``review.tracker_proven_gone`` and
``watchdog_schedules.tracker_proven_gone``). It runs ``tracker_proven_gone.py`` and, when a section closes, commits its
``ledger.md`` under ``review.tracker_regrade_ledger_dir`` on a new branch and opens a pull request with its ``body.md``.

It never merges, closes, comments on, ticks or edits anything: the pull request is reviewed and merged like any other,
and the Medium Defer Watchdog ticks its sections afterwards. It opens nothing when no section closes, nor while an
earlier pull request of its own is open. The commit is built from main without touching the checkout.

``--dispatch-ci <workflow file>``: GitHub starts no CI for a pull request its own ``GITHUB_TOKEN`` opened, but accepts a
dispatch from it, so the job starts that workflow for the new pull request. Not needed with a personal token.

A repository that forbids Actions to create pull requests is healthy, so that refusal is no failure: the run
removes the branch it just pushed and prints a workflow warning that names the setting and the knobs.

Exit 0: done, nothing to do, or that refusal. Exit 2: nothing could be read, or git or GitHub refused a step
(named on stderr). Exit 3: the sweep was partial; what it proved is published all the same.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import tracker_proven_gone as sweep  # noqa: E402 -- sys.path bootstrap must precede the import
from _deferral_original_main_fix import ledger_dir  # noqa: E402

#: Every branch this script opens starts with it; an open pull request from one holds the next run back.
BRANCH_PREFIX = "chore/proven-gone-ledger-"
TITLE = "Deferred findings whose code no longer exists: {n} tracker section(s) recorded as fixed on main"
_BOT = {"NAME": "github-actions[bot]", "EMAIL": "41898282+github-actions[bot]@users.noreply.github.com"}
#: Reads GH_TOKEN from its own environment, so the token is in no argument, URL or git config file.
_HELPER = '!f() { test "$1" = get || return 0; echo username=x-access-token; echo "password=${GH_TOKEN}"; }; f'


#: GitHub's answer to ``GITHUB_TOKEN`` where Settings, Actions, General does not allow it to open pull requests.
_FORBIDDEN = "GitHub Actions is not permitted to create or approve pull requests"
_FORBIDDEN_NOTICE = (
    "::warning title=Proven-gone ledger not opened::{n} tracker section(s) could be recorded as fixed on main, but "
    "this repository does not allow GitHub Actions to create pull requests. Either allow it (Settings, Actions, "
    "General, Workflow permissions), or name a personal-token secret in review.tracker_proven_gone.token_secret of "
    ".hstack.yaml, or switch the weekly job off with review.tracker_proven_gone.enabled: false."
)


class StepError(RuntimeError):
    """A command failed; the message names it and quotes what it said."""


def run(command: Sequence[str], root: Path, env: Mapping[str, str] | None = None, data: str | None = None) -> str:
    done = subprocess.run(list(command), cwd=root, input=data, capture_output=True, text=True, check=False,
                          env={**os.environ, **(env or {})})
    if done.returncode != 0:
        raise StepError(f"`{' '.join(command[:5])}` exited {done.returncode}: "
                        f"{(done.stderr or done.stdout).strip()}")
    return done.stdout.strip()


def git_token_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The settings that make every ``git`` call authenticate with ``GH_TOKEN``; empty without one."""
    if not environ.get("GH_TOKEN"):
        return {}
    return {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "", "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": _HELPER}


def open_ledger_pull(repo: str, root: Path) -> int | None:
    """The number of an open pull request of this script in *repo* itself (a fork's branch name counts for nothing)."""
    rows = run(["gh", "api", f"repos/{repo}/pulls?state=open&per_page=100", "--paginate", "--jq",
                '.[] | [.number, .head.repo.full_name // "", .head.ref] | @tsv'], root)
    for row in rows.splitlines():
        number, owner, branch = row.split("\t")
        if owner.lower() == repo.lower() and branch.startswith(BRANCH_PREFIX):
            return int(number)
    return None


def commit_ledger(root: Path, base: str, path: str, text: str) -> str:
    """A commit on *base* that adds *path*; the checkout, its index and its branch stay as they are."""
    if run(["git", "ls-tree", base, "--", path], root):
        raise StepError(f"{path} is already on main ({base[:12]}): this run would overwrite a reviewed ledger")
    who = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER") for key, value in _BOT.items()}
    with tempfile.TemporaryDirectory() as scratch:
        index = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        blob = run(["git", "hash-object", "-w", "--stdin"], root, data=text)
        run(["git", "read-tree", base], root, index)
        run(["git", "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}"], root, index)
        tree = run(["git", "write-tree"], root, index)
    return run(["git", "commit-tree", tree, "-p", base, "-m", "Record deferred findings whose code no longer exists"],
               root, who)


def open_pull(repo: str, base_branch: str, branch: str, sections: int, root: Path, out: Path) -> str:
    """The URL of the new pull request; empty, after the notice, when the repository's setting forbids it. The branch
    pushed for it is then removed, so that no week leaves one behind."""
    try:
        return run(["gh", "pr", "create", "--repo", repo, "--base", base_branch, "--head", branch, "--title",
                    TITLE.format(n=sections), "--body-file", str(out / "body.md")], root)
    except StepError as exc:
        if _FORBIDDEN not in str(exc):
            raise
    print(_FORBIDDEN_NOTICE.format(n=sections), flush=True)
    run(["git", "push", "origin", f":refs/heads/{branch}"], root)
    return ""


def publish(repo: str, base_branch: str, root: Path, out: Path, dispatch_ci: str) -> None:
    """Push the ledger's commit to a new branch, open its pull request and, when asked, start its CI."""
    counts = json.loads((out / "counts.json").read_text(encoding="utf-8"))
    base = str(counts["main"])
    config = run(["git", "show", f"{base}:.hstack.yaml"], root) if run(
        ["git", "ls-tree", base, "--", ".hstack.yaml"], root) else None
    name = f"proven-gone-{base[:12]}"
    commit = commit_ledger(root, base, f"{ledger_dir(config, f'{base}:.hstack.yaml')}{name}.md",
                           (out / "ledger.md").read_text(encoding="utf-8"))
    # A name of its own per run: a refused run leaves its branch, and the next one may start from the same main commit.
    branch = f"{BRANCH_PREFIX}{base[:12]}-{uuid.uuid4().hex[:8]}"
    run(["git", "push", "origin", f"{commit}:refs/heads/{branch}"], root)
    url = open_pull(repo, base_branch, branch, int(counts["closing_sections"]), root, out)
    if not url:
        return
    print(f"tracker_proven_gone_open_pr: opened {url}", flush=True)
    if dispatch_ci:
        run(["gh", "workflow", "run", dispatch_ci, "--repo", repo, "--ref", branch, "-f",
             f"pr={url.rstrip('/').rsplit('/', 1)[-1]}"], root)


def _args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--base", default="main", help="the branch the pull request targets (default: main)")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="a full clone (default: the current directory)")
    parser.add_argument("--out-dir", type=Path, required=True, help="where the sweep writes its files")
    parser.add_argument("--max-sections", type=int, default=sweep.MAX_SECTIONS)
    parser.add_argument("--dispatch-ci", default="", help="the workflow file to start for the new pull request")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _args(argv)
    os.environ.update(git_token_env(os.environ))
    try:
        earlier = open_ledger_pull(args.repo, args.root)
        if earlier is not None:
            print(f"tracker_proven_gone_open_pr: #{earlier} is still open; nothing is swept until it is settled")
            return 0
        code = sweep.main(["--repo", args.repo, "--root", str(args.root), "--ref", f"origin/{args.base}",
                           "--out-dir", str(args.out_dir), "--max-sections", str(args.max_sections)])
        if code == 2:
            return 2
        if (args.out_dir / "ledger.md").is_file():
            publish(args.repo, args.base, args.root, args.out_dir, args.dispatch_ci)
        else:
            print("tracker_proven_gone_open_pr: no section closes; no pull request")
        return code
    except StepError as exc:
        print(f"tracker_proven_gone_open_pr: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
