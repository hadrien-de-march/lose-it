# Source part of ``_daemon_orchestrate_defer``: the deferred-medium label: provisioning, migration, and filing
# the tracker with it.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_bodies import _LEGACY_TRACKER_LABEL_FOLDED, OrchestrateDeferError
    from codex_own_pr._daemon_defer_review import _run_gh
    from codex_own_pr._daemon_orchestrate_defer import DEFERRED_MEDIUM_LABEL, tracker_listing

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


def _gh_pr_field(*, pr_number: int, repo: str, field: str) -> str:
    """Read a single PR field via gh, returning "" on empty."""
    raw = _run_gh([
        "pr", "view", str(pr_number), "--repo", repo,
        "--json", field, "--jq", f".{field}",
    ])
    return raw.strip()


def _ensure_deferred_medium_label(*, repo: str) -> None:
    """Idempotently provision the ``deferred-medium`` label in ``repo``.

    Label-migration safety (hstack#1480): repos provisioned under the old
    ``codex:fix`` contract lack ``deferred-medium``, so the first deferral would
    fail at issue creation. ``gh label create`` exits non-zero BOTH when the label
    already exists AND on an operational failure (auth/permission/network); only
    the former is benign. We inspect stderr: an "already exists" message is the
    normal repeat case (return quietly); anything else re-raises so the real cause
    surfaces instead of being masked by the downstream issue-create failure.
    """
    try:
        _run_gh([
            "label", "create", DEFERRED_MEDIUM_LABEL, "--repo", repo,
            "--color", "BFD4F2",
            "--description",
            "A MEDIUM agent-review finding deferred to a follow-up PR",
        ])
    except OrchestrateDeferError as exc:
        if "already exists" in str(exc).lower():
            return  # normal case on repeat deferrals
        raise


def _issue_label_names(*, repo: str, number: int) -> list[str]:
    """Return the tracking issue's current label names.

    FAIL CLOSED on a malformed/unreadable response — never silently return an
    empty list. A false "no labels" would drop ``codex:fix`` from the recomputed
    set silently (masking the migration) or, worse, leave it in place; either way
    the codex-free guarantee could break. ``_run_gh`` already raises on a non-zero
    ``gh`` exit; a non-list / unparseable payload raises here too, naming the issue.
    """
    out = _run_gh([
        "issue", "view", str(number), "--repo", repo,
        "--json", "labels", "--jq", "[.labels[].name]",
    ])
    try:
        names = json.loads(out.strip() or "[]")
    except json.JSONDecodeError as exc:
        raise OrchestrateDeferError(
            f"could not parse the labels of tracking issue #{number} in {repo!r} "
            f"to migrate them (gh output: {out[:200]!r}): {exc}"
        ) from exc
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise OrchestrateDeferError(
            f"unexpected labels payload for tracking issue #{number} in {repo!r} "
            f"(expected a JSON array of strings): {out[:200]!r}"
        )
    return names


def _migrate_reused_tracker_labels(*, repo: str, number: int) -> None:
    """ATOMICALLY set a reused tracker's labels to include ``deferred-medium`` and
    exclude the legacy ``codex:fix``, in ONE REST ``PATCH``.

    Why not ``gh issue edit --add-label X --remove-label Y``: gh performs the add
    and the remove as SEPARATE GraphQL mutations with no ordering guarantee, so an
    add-first execution emits the ``deferred-medium`` ``issues.labeled`` event
    while ``codex:fix`` is still attached — and a repo that still has a workflow
    gating on ``codex:fix`` in the event's label set (hstack retired its own on
    2026-12-10) re-launches the auto-fixer this decouple removes. A single
    ``PATCH /repos/{owner}/{repo}/issues/{n}`` that SETS the full ``labels`` array is atomic: GitHub
    applies the final set in one operation, so the ``labeled`` event's issue payload already reflects a
    ``codex:fix``-free set. No race, and no label-less window. Idempotent: a
    no-op when the set already matches.

    Every comparison FOLDS case (hstack#1566 review HIGH): a repo whose label
    reads ``Codex:Fix`` would otherwise keep it through the migration — the very
    label this decouple exists to strip, left attached to re-fire the auto-fixer
    — and one whose label reads ``Deferred-Medium`` would be PATCHed with a
    second, redundant spelling on every reuse. The labels written back keep the
    repo's OWN casing; only the membership tests are folded.
    """
    current = _issue_label_names(repo=repo, number=number)
    desired = [
        name for name in current if name.casefold() != _LEGACY_TRACKER_LABEL_FOLDED
    ]
    folded = {name.casefold() for name in desired}
    if DEFERRED_MEDIUM_LABEL.casefold() not in folded:
        desired.append(DEFERRED_MEDIUM_LABEL)
        folded.add(DEFERRED_MEDIUM_LABEL.casefold())
    if folded == {name.casefold() for name in current}:
        return
    args = ["api", "--method", "PATCH", f"repos/{repo}/issues/{number}"]
    for name in desired:
        args += ["-f", f"labels[]={name}"]
    _run_gh(args)


def _create_tracking_issue(
    *, repo: str, title: str, body: str,
) -> int:
    """Create a ``deferred-medium``-labeled tracking issue; return its number.

    The label is REQUIRED — the merge gate refuses a cross-link to a tracker
    that lacks it. Medium-defer is codex-free (2026-07-21): the
    ``deferred-medium`` label triggers NO auto-fixer (that is the separate,
    manually-labelled ``codex:fix`` feature); the OPEN issue is the durable
    artifact and the finding is resolved by a normal follow-up PR at the owner's
    discretion. Caller
    guarantees no OPEN issue with this exact title exists yet (checked under the
    parent writer lease via ``_existing_open_issue_by_title``); a CLOSED
    same-title issue may co-exist as audit history of a prior, already-resolved
    deferral.
    """
    # Ensure the label exists before creating the issue (label-migration safety,
    # hstack#1480): consumer repos provisioned under the old contract only have
    # ``codex:fix``, so a first ``deferred-medium`` deferral would fail at issue
    # creation. Distinguish "already exists" (the normal repeat case → proceed)
    # from an operational failure (auth/permission/network → surface it, don't let
    # the later issue-create obscure the real cause).
    _ensure_deferred_medium_label(repo=repo)
    output = _run_gh([
        "issue", "create", "--repo", repo,
        "--title", title, "--body", body,
        "--label", DEFERRED_MEDIUM_LABEL,
    ])
    tracker_listing.invalidate(repo)
    # ``gh issue create`` prints the issue URL (…/issues/N) on stdout.
    m = re.search(r"/issues/(\d+)\b", output.strip())
    if not m:
        raise OrchestrateDeferError(
            f"could not parse tracking-issue number from gh output: {output!r}"
        )
    return int(m.group(1))
