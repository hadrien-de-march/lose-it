#!/usr/bin/env python3
"""Does a pull request bring a file or a function over its size limit? Then it does not merge.

    python3 scripts/size_merge_gate.py --pr <n> --head <sha> --base-branch <branch> --repo-root <path> < pr.json

Founders' decision, 24 December 2026: this refuses under every ``merge.gate``, while the CI ``quality`` job, which runs
the same check, may be red at a merge. A change that says ``Size deferred: <why now>`` in a commit message or in its
text passes (founders' decision, 25 December 2026): the check reads that line (``size_deferral.py``) and its refusal
names it. ``pr-merge-preflight.sh`` and ``guarded-gh-pr-merge.sh`` call it.

THE CHECK DECIDES. This runs ``check_function_size_cap.py`` from beside itself, by name, and obeys its exit status:
0 merges, 1 refuses, anything else means the check gave no answer. A repository that keeps its own version of that file
is judged by its own version, its own way out for an urgent repair included: the commits are given as ``--base`` and
``--head``, the pull request's text (the ``body`` of the JSON on stdin) as ``PR_BODY``.

NOTHING OF THE PULL REQUEST RUNS OR IS CHECKED OUT. The check reads git objects, from the merge base with a freshly
fetched base branch to the head. No answer (no check beside this script, no ``origin`` to read the base from, a failed
fetch, a crash, a timeout) refuses this attempt and says so. Two cases have nothing to judge and pass with a NOTE: a
preflight run outside any git checkout (the guarded merge needs one, and judges), and a base branch whose
``.hstack.yaml`` says ``quality.size_merge_gate: false``. When the check itself is missing or broken on the base, its
repair merges from the repair's own checkout, whose check works.

ONE RUN PER HEAD. ``size_check_answer.py`` keeps the answer, so the guarded merge after a preflight, and each later
attempt, does not measure again.

Exit: 0 the size limits let it merge; 17 they refuse it, or gave no answer. Everything is said on stderr.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

#: Not resolved through a symlink: the scripts beside THIS path are the checkout's own.
HERE = Path(os.path.abspath(__file__)).parent
sys.path.insert(0, str(HERE))

from git_fetch_locked import fetch_private_base  # noqa: E402
from size_check_answer import CHECK, Answer, NoAnswer, answer_for  # noqa: E402
from size_check_answer import git as _git  # noqa: E402

PASSES, REFUSED = 0, 17
CHECK_SECONDS = 300
FETCH_SECONDS = 120
CONFIG, KNOB = ".hstack.yaml", "size_merge_gate"


class NothingToJudge(Exception):
    """The size limits do not apply to this merge; the message says why."""


class Request(NamedTuple):
    pr: str
    head: str
    base_branch: str
    root: Path
    body: str


def _checkout(path: Path) -> Path:
    """The top of the checkout holding ``path``. Only "no repository here" is nothing to judge."""
    try:
        done = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                              check=False, timeout=FETCH_SECONDS, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as error:
        raise NoAnswer(f"the checkout at {path} could not be read: {error}") from error
    if done.returncode == 0:
        return Path(done.stdout.strip())
    if "not a git repository (or any" in done.stderr:
        raise NothingToJudge(f"{path} is no git checkout")
    raise NoAnswer(f"the checkout at {path} could not be read (exit {done.returncode}): {done.stderr.strip()}")


def _refuse_nothing_when_switched_off(root: Path, ref: str) -> None:
    """``quality.size_merge_gate`` as the BASE holds it: a pull request cannot switch off its own limits."""
    if not _git(root, "ls-tree", "--name-only", ref, "--", CONFIG):
        return
    text = _git(root, "show", f"{ref}:{CONFIG}")
    if KNOB not in text:
        return
    import yaml

    try:
        quality = (yaml.load(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)) or {}).get("quality") or {}
        value = quality.get(KNOB, True)
    except (yaml.YAMLError, AttributeError) as error:
        raise NoAnswer(f"{CONFIG} of the base cannot be read: {error}") from error
    if not isinstance(value, bool):
        raise NoAnswer(f"{CONFIG} of the base: quality.{KNOB} must be true or false, not {value!r}")
    if not value:
        raise NothingToJudge(f"the base says quality.{KNOB}: false")


def _fetch_head(request: Request) -> None:
    """The head's objects, fetched into no ref when this clone lacks them."""
    if _git(request.root, "cat-file", "--batch-check", given=f"{request.head}\n").endswith(" missing"):
        _git(request.root, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin",
             f"refs/pull/{request.pr}/head")
    _git(request.root, "cat-file", "-e", f"{request.head}^{{commit}}")


@contextlib.contextmanager
def _fresh_base(request: Request) -> Iterator[str]:
    """The base branch as origin holds it now, in a ref of this run: an older local copy would count what other pull
    requests brought as this one's."""
    tool = f"hstack-size-gate-{os.getpid()}"
    try:
        ref = fetch_private_base(request.root, request.base_branch, tool, timeout=FETCH_SECONDS)
    except subprocess.CalledProcessError as error:
        raise NoAnswer(f"origin/{request.base_branch} could not be fetched: {error.stderr.strip()}") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise NoAnswer(f"origin/{request.base_branch} could not be fetched: {error}") from error
    try:
        yield ref
    finally:
        _git(request.root, "update-ref", "-d", ref)


def judge(request: Request) -> Answer:
    request = request._replace(root=_checkout(request.root))
    if "origin" not in _git(request.root, "remote").split():
        raise NoAnswer(f"the checkout at {request.root} has no origin to read {request.base_branch} from")
    with _fresh_base(request) as ref:
        _refuse_nothing_when_switched_off(request.root, ref)
        if not CHECK.is_file():
            raise NoAnswer(f"{CHECK} is missing; `hstack sync` writes it")
        _fetch_head(request)
        base = _git(request.root, "merge-base", ref, request.head)
    return answer_for(request.root, base, request.head, request.body, seconds=CHECK_SECONDS)


def _verdict(request: Request) -> int:
    named = f"PR #{request.pr} head {request.head[:12]}"
    try:
        answer = judge(request)
    except NothingToJudge as why:
        print(f"size-gate: NOTE {why}; {named} is not judged by the size limits", file=sys.stderr)
        return PASSES
    except NoAnswer as error:
        print(f"REFUSED: {named}: its size limits could not be checked, so it does not merge yet. Run the merge again; "
              f"if this stays, repair the check first. {error}", file=sys.stderr)
        return REFUSED
    if not answer.refuses:
        print(f"size-gate: {named} passes. {answer.text}", file=sys.stderr)  # the check may have warned
        return PASSES
    print(f"REFUSED: {named} brings code over the size limits. Split it, push, and let the review run again, "
          f"or defer it where the check below says how; no merge.gate setting waives this.\n{answer.text}",
          file=sys.stderr)
    return REFUSED


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("--pr", "--head", "--base-branch", "--repo-root"):
        parser.add_argument(name, required=True)
    args = parser.parse_args(argv)
    try:
        body = str(json.load(sys.stdin).get("body") or "")
    except (ValueError, AttributeError) as error:
        parser.error(f"stdin is not the pull request's JSON object: {error}")
    return _verdict(Request(args.pr, args.head, args.base_branch, Path(args.repo_root).resolve(), body))


if __name__ == "__main__":
    raise SystemExit(main())
