"""The ``dirty_no_runs`` state of ``own_pr_review_state.py``: a head GitHub runs nothing on.

A PR whose head conflicts with its base (``mergeable=CONFLICTING``, ``mergeStateStatus=DIRTY``) gets no
``pull_request`` workflow run at all: no CI and no Agent Review ever start. Classified on its verdicts, such
a head read ``no_review`` ("waiting on review"), and owners waited hours on a review that could never come
(three lose-it PRs sat 2-3 hours on 2026-12-07; operator order relayed by QTP Platform:
*"better handle conflicts ... make it more visible so that it stops blocking everything"*). So the classifier
checks mergeability FIRST, before any verdict or run is read, and names the cause and the one action.

``mergeable=UNKNOWN`` (GitHub still computing) is NOT dirty: the verdict route runs as before and the
rationale names the unknown mergeability.

The conflicting files are listed only from a LOCAL ``git merge-tree`` of the base and head commits already in
the checkout (:func:`annotate_conflicting_files`): never a fetch, never an extra API call. When they cannot be
listed, ``conflicting_files`` is absent and ``conflicting_files_unavailable`` says why.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable

from _own_pr_review_state_parse import JsonObject

DIRTY_STATE = "dirty_no_runs"

#: The action every consumer maps ``dirty_no_runs`` to (CLAUDE.md, "Conflict & Stale-Base Discipline").
DIRTY_ACTION = (
    "resolve the conflict: merge origin/{base} into the branch, keep both sides, rerun the local gate, "
    "then push once (Conflict & Stale-Base Discipline); do NOT wait for a review"
)

#: ``(argv, cwd) -> (returncode, stdout, stderr)``: the git runner, a fake in tests.
GitRunner = Callable[[list[str], str], tuple[int, str, str]]


def is_dirty(pr_data: JsonObject) -> bool:
    """True when GitHub reports the head as conflicting with its base."""
    return str(pr_data.get("mergeable") or "") == "CONFLICTING" or str(pr_data.get("mergeStateStatus") or "") == "DIRTY"


def dirty_result(pr_data: JsonObject, *, is_followup: bool) -> JsonObject | None:
    """The ``dirty_no_runs`` classification of *pr_data*, or ``None`` when its head does not conflict."""
    if not is_dirty(pr_data):
        return None
    base = str(pr_data.get("baseRefName") or "main")
    head = str(pr_data.get("headRefOid") or "")
    return {
        "state": "dirty_no_runs",  # == DIRTY_STATE, a literal: the reachability test reads literals
        "rationale": (
            f"CONFLICTING with {base}: GitHub runs no pull_request workflows, so no CI or Agent Review "
            f"until it is resolved (head {head[:12] or '<unknown>'}, "
            f"mergeable={pr_data.get('mergeable') or '<unread>'}, "
            f"mergeStateStatus={pr_data.get('mergeStateStatus') or '<unread>'}) -- {DIRTY_ACTION.format(base=base)}"
        ),
        "is_followup": is_followup,
        "base_ref": base,
        "head_sha": head,
        "mergeable": pr_data.get("mergeable"),
        "merge_state_status": pr_data.get("mergeStateStatus"),
        "action": DIRTY_ACTION.format(base=base),
    }


def name_unknown_mergeability(result: JsonObject, pr_data: JsonObject) -> JsonObject:
    """*result*, its rationale naming a mergeability GitHub has not computed yet (``UNKNOWN``)."""
    if str(pr_data.get("mergeable") or "") != "UNKNOWN":
        return result
    note = "Mergeability UNKNOWN: GitHub is still computing it, so a conflict is neither shown nor ruled out"
    return {**result, "rationale": f"{str(result['rationale']).rstrip('.')}. {note}", "mergeable": "UNKNOWN"}


def _run_git(argv: list[str], cwd: str) -> tuple[int, str, str]:
    """``(returncode, stdout, stderr)`` of *argv*; a git that cannot run reads as a failed call, named."""
    try:
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", f"{argv[:2]} could not run in {cwd}: {exc}"
    return proc.returncode, proc.stdout, proc.stderr


def list_conflicting_files(base: str, head: str, cwd: str, run: GitRunner = _run_git) -> tuple[list[str] | None, str]:
    """``(files, "")`` from a local ``git merge-tree`` of ``origin/<base>`` and *head*, or ``(None, why)``."""
    base_ref = f"origin/{base}"
    for ref in (base_ref, head):
        rc, _out, err = run(["git", "cat-file", "-e", f"{ref}^{{commit}}"], cwd)
        if rc != 0:
            return None, (f"{ref or '<no head>'} is not in the local checkout {cwd} (no fetch is made to list the "
                          f"files): {err.strip() or f'git cat-file exited {rc}'}")
    rc, out, err = run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", base_ref, head], cwd)
    if rc == 1:
        return [line for line in out.splitlines()[1:] if line.strip()], ""
    if rc == 0:
        return None, f"the local {base_ref} merges cleanly with {head[:12]}: it is older than the base GitHub read"
    return None, f"git merge-tree exited {rc}: {err.strip() or '<no stderr>'}"


def annotate_conflicting_files(result: JsonObject, cwd: str, run: GitRunner = _run_git) -> JsonObject:
    """*result* with ``conflicting_files``, or ``conflicting_files_unavailable`` naming why there are none."""
    if result.get("state") != DIRTY_STATE:
        return result
    files, why = list_conflicting_files(str(result.get("base_ref") or "main"), str(result.get("head_sha") or ""),
                                        cwd, run)
    if files is None:
        return {**result, "conflicting_files_unavailable": why}
    return {**result, "conflicting_files": files}
