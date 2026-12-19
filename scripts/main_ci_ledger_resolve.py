#!/usr/bin/env python3
"""Can a ledger SHA ever be PROVEN covered? Shape and existence, kept apart.

Split out of ``main_ci_ledger.py`` on the 400-line cap. Two things can go wrong
with a value the ledger is asked to carry, and they are DIFFERENT:

  1. it is not a commit at all — not even a well-shaped SHA, or a well-shaped
     one that no fetch will ever resolve. Coverage is proven with ``git
     merge-base --is-ancestor``, which cannot answer for it, so the entry can
     NEVER be discharged: a loop that only reports it grinds to its deadline
     forever on a commit that does not exist, burying the genuinely-pending
     SHAs in the report. This is :attr:`Resolvability.unresolvable`.
  2. it is well-shaped and ABSENT locally, but the fetch that would settle it
     FAILED (network, auth, a lock race). An absence is evidence that a SHA is
     not a commit ONLY once a fetch has SUCCEEDED — reading a transient fetch
     failure as "permanently unresolvable" retires a perfectly real SHA into
     an operator-only refusal. This is :attr:`Resolvability.undetermined`: KEPT
     and retried, never refused as poison.

An ABBREVIATED but real SHA is refused as unresolvable too, deliberately: git
resolves it happily today, which is exactly why expansion is not attempted
here — an abbreviation can become ambiguous as the repository grows, and
``covers`` short-circuits on ``sha == run_head``, a comparison an abbreviation
silently loses. The ledger's contract is the full 40-hex SHA.
"""

from __future__ import annotations

import dataclasses
import re
import sys
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from main_ci_slot import log, object_exists  # noqa: E402
from main_ci_slot_git import fetch_locked  # noqa: E402

#: The ledger's declared shape: ONE 40-hex SHA per line.
FULL_SHA = re.compile(r"\A[0-9a-f]{40}\Z")


@dataclasses.dataclass(frozen=True)
class FetchOutcome:
    """What :func:`fetch_for_ancestry` did — returned, never only logged."""

    #: ``True`` when some SHA was missing locally and a fetch was attempted.
    attempted: bool
    #: The fetch's own error text when it was attempted and FAILED, else ``None``.
    failure: str | None

    @property
    def failed(self) -> bool:
        return self.failure is not None


@dataclasses.dataclass(frozen=True)
class Resolvability:
    """The three-way answer to "can these SHAs ever be PROVEN covered?"."""

    unresolvable: tuple[str, ...]
    undetermined: tuple[str, ...]
    #: The failed fetch's error text when ``undetermined`` is non-empty because
    #: of it; ``None`` when no fetch failed.
    fetch_failure: str | None


def fetch_for_ancestry(repo_root: Path, shas: Sequence[str]) -> FetchOutcome:
    """Fetch ``origin/main`` when some SHA is not in the local object store.

    Ledger SHAs are main tips written by whatever process merged, so a
    checkout that has not fetched since cannot resolve them. Skipped when
    everything already resolves; a fetch FAILURE is named and returned, never
    swallowed — the caller keeps an unprovable SHA either way, but must never
    read an absence behind a failed fetch as "this SHA is not a commit".
    """
    missing = [sha for sha in shas if sha and not object_exists(repo_root, sha)]
    if not missing:
        return FetchOutcome(attempted=False, failure=None)
    log(f"  {len(missing)} SHA(s) are not in {repo_root}'s object store; fetching origin/main.")
    fetch = fetch_locked(repo_root, ["origin", "main"])
    if fetch.returncode != 0:
        failure = f"rc={fetch.returncode}: {fetch.stderr.strip() or '<no stderr>'}"
        log(f"  WARNING — `git fetch origin main` in {repo_root} failed: {failure}")
        log("    Coverage that stays UNPROVABLE is KEPT in the ledger, never discharged.")
        return FetchOutcome(attempted=True, failure=failure)
    return FetchOutcome(attempted=True, failure=None)


def _malformed_reason(sha: str) -> str:
    return (
        f"{sha!r} is not a 40-character lowercase hex SHA (it is {len(sha)} character(s)) — the "
        "ledger's contract is the FULL SHA, and an abbreviation is never expanded because "
        "expansion is a guess about which commit was meant"
    )


def _absent_after_successful_fetch_reason(sha: str, repo_root: Path) -> str:
    return (
        f"{sha} does not resolve to a commit in {repo_root}, even after a SUCCESSFUL fetch of "
        "origin/main — `git merge-base --is-ancestor` cannot answer for it, so nothing can ever "
        "prove it covered"
    )


def _classify_one(sha: str, repo_root: Path, fetch: FetchOutcome) -> tuple[bool, str | None]:
    """``(resolvable, reason)``: ``(True, None)``; ``(False, <reason>)`` PROVEN
    unresolvable; ``(False, None)`` UNDETERMINED (absent, no successful fetch)."""
    if not FULL_SHA.fullmatch(sha):
        return False, _malformed_reason(sha)
    if object_exists(repo_root, sha):
        return True, None
    if fetch.attempted and not fetch.failed:
        return False, _absent_after_successful_fetch_reason(sha, repo_root)
    return False, None


def _log_unresolvable(unresolvable: Sequence[tuple[str, str]], source: str) -> None:
    log(f"ERROR — {len(unresolvable)} entr(y/ies) from {source} can NEVER be discharged:")
    for sha, why in unresolvable:
        log(f"  {sha!r} — {why}")
    log("  Coverage is PROVEN by `git merge-base --is-ancestor`, which cannot resolve these, so no")
    log("  run will ever clear them. Nothing was discharged and NOTHING was dispatched. Remove or")
    log("  correct the offending line(s) by hand.")


def _log_undetermined(undetermined: Sequence[str], repo_root: Path, source: str, fetch: FetchOutcome) -> None:
    cause = (
        f"`git fetch origin main` in {repo_root} FAILED: {fetch.failure}"
        if fetch.failed
        else f"no fetch backed the absence (the object vanished from {repo_root} between the "
        "existence probe and the classification)"
    )
    log(f"ERROR — could NOT DETERMINE whether {len(undetermined)} SHA(s) from {source} are commits:")
    for sha in undetermined:
        log(f"  {sha} — absent from {repo_root}'s object store, and {cause}")
    log("  An absence is evidence that a SHA is not a commit ONLY after a fetch SUCCEEDS, so these")
    log("  are KEPT (never refused as poison) and the decision is retried later.")


def classify_resolvability(shas: Sequence[str], repo_root: Path, source: str) -> Resolvability:
    """Classify every value in ``shas``, having SAID so for anything unresolvable.

    ``object_exists`` raises :class:`main_ci_slot_git.GitProbeError` — never
    returns ``False`` — for a git failure that is not a provable "object
    missing", and this function deliberately does not catch it.
    """
    fetch = fetch_for_ancestry(repo_root, [sha for sha in shas if FULL_SHA.fullmatch(sha)])
    unresolvable: list[tuple[str, str]] = []
    undetermined: list[str] = []
    for sha in shas:
        resolvable, reason = _classify_one(sha, repo_root, fetch)
        if resolvable:
            continue
        (unresolvable.append((sha, reason)) if reason is not None else undetermined.append(sha))
    if unresolvable:
        _log_unresolvable(unresolvable, source)
    if undetermined:
        _log_undetermined(undetermined, repo_root, source, fetch)
    return Resolvability(
        unresolvable=tuple(sha for sha, _why in unresolvable),
        undetermined=tuple(undetermined),
        fetch_failure=fetch.failure if undetermined else None,
    )
