"""Excluded and unreachable PR rendering for daemon status (split out of _cli_status, which re-exports
these names; #1489).
"""

from __future__ import annotations

from collections.abc import Callable

from codex_own_pr._cli_status_checks import (
    _cli,
)


def _collect_excluded_pr_statuses(
    excluded_refs: list[int],
) -> tuple[list[tuple[int, object]], list[tuple[int, str]]]:
    """Fetch live status for excluded PR refs without changing daemon state."""
    open_entries: list[tuple[int, object]] = []
    unreachable_entries: list[tuple[int, str]] = []
    for pr_number in excluded_refs:
        try:
            snapshot = _cli().fetch_snapshot(pr_number)
        except Exception as exc:  # noqa: BLE001 - status must stay best-effort
            unreachable_entries.append((pr_number, str(exc)))
            continue
        if snapshot is None:
            unreachable_entries.append((pr_number, "snapshot unavailable"))
            continue
        if snapshot.state.upper() == "OPEN":
            open_entries.append((pr_number, snapshot))
    return open_entries, unreachable_entries


def _render_open_excluded_prs(
    excluded_open_entries: list[tuple[int, object]],
    *,
    daemon_agent: str = "",
    repo_root: str | None = None,
    override_refs: set[int] | None = None,
) -> None:
    """Render open excluded PRs so all-open status shows active non-coverage.

    When the excluded PR's head ref resolves to an agent identity that
    does NOT match this daemon's identity, the PR is reported as
    STRANDED with the resolved owner — operator-actionable signal that
    no worker in this daemon will ever cover it (hstack#442). The
    underlying root cause (auto-spawning a per-agent worker on
    ``--all-open`` mixed-owner sets) is the subject of #442 and not
    fully resolved by this rendering change; until that lands the
    operator still has to start a separate single-agent daemon for
    the foreign owner, but at least the status output now shows the
    stranded PR loudly instead of burying it in the excluded list.
    """
    if not excluded_open_entries:
        return
    print("\n--- open PRs excluded from daemon watch set ---")
    print("These PRs are still open on GitHub but explicitly excluded from active daemon coverage.")
    resolver, normalize, canonicalize = _owner_resolvers(repo_root)
    # Canonicalize the daemon's identity once so the same-owner
    # comparison below uses the same shape both sides
    # (``resolve_head_ref_owner_identity`` returns the normalized
    # form; ``resolve_daemon_agent`` returns the raw config slug).
    # Without this an ``OWN_PR_DAEMON_AGENT=aelita-2`` daemon would
    # see its OWN excluded PR (head ``aelita-2/fix``) flagged as
    # STRANDED because ``daemon_agent="aelita-2"`` !=
    # ``owner="aelita"`` (hstack#442 follow-up).
    daemon_agent_canonical = _canonical_daemon_agent(daemon_agent, repo_root, normalize, canonicalize)
    for pr_number, snapshot in excluded_open_entries:
        has_override = bool(override_refs and pr_number in override_refs)
        merge_state = getattr(snapshot, "merge_state_status", "") or "unknown"
        url = getattr(snapshot, "url", "") or "unknown"
        owner_label, stranded_label = _excluded_owner_labels(
            pr_number, getattr(snapshot, "head_ref", "") or "", resolver, repo_root,
            daemon_agent_canonical, has_override,
        )
        override_label = " OVERRIDE=YES" if has_override else ""
        print(
            f"PR #{pr_number}: live_state=OPEN "
            f"merge_state={merge_state}{owner_label}{stranded_label}{override_label} "
            f"reason=excluded_watch_refs url={url}"
        )


def _owner_resolvers(
    repo_root: str | None,
) -> tuple[Callable[..., str | None] | None, Callable[[str], str] | None, Callable[[str, str], str] | None]:
    """``(resolve_head_ref_owner_identity, normalize_agent_identity, canonical_agent_slug)``, or Nones (noted)."""
    try:
        from codex_own_pr.state import (
            canonical_agent_slug,
            normalize_agent_identity,
            resolve_head_ref_owner_identity,
        )
    except ImportError as exc:
        # Defensive: status must keep printing even if the resolver
        # module surface drifts. Owner-aware classification is a
        # best-effort enhancement; the original excluded line still
        # carries the PR number + URL. Surface the ImportError with
        # repo_root context so a template/package drift that leaves
        # _cli_status.py ahead of codex_own_pr.state is diagnosable
        # — silent fallback is the same hidden-failure class this
        # whole change is fixing (#449 review MEDIUM).
        print(
            f"NOTE: status owner-resolver import failed "
            f"(repo_root={repo_root!r}): {type(exc).__name__}: {exc}; "
            f"STRANDED/owner labels will be omitted from excluded PRs"
        )
        return None, None, None
    return resolve_head_ref_owner_identity, normalize_agent_identity, canonical_agent_slug


def _canonical_daemon_agent(
    daemon_agent: str,
    repo_root: str | None,
    normalize: Callable[[str], str] | None,
    canonicalize: Callable[[str, str], str] | None,
) -> str:
    if daemon_agent and normalize is not None and canonicalize is not None:
        try:
            return (
                normalize(canonicalize(repo_root or "", daemon_agent))
                or normalize(daemon_agent)
                or ""
            )
        except Exception as exc:  # noqa: BLE001 — keep status alive
            print(
                f"NOTE: status could not canonicalize daemon_agent "
                f"{daemon_agent!r} for stranded comparison "
                f"(repo_root={repo_root!r}): {type(exc).__name__}: {exc}"
            )
            return ""
    if daemon_agent and normalize is not None:
        return normalize(daemon_agent) or ""
    return ""


def _excluded_owner_labels(
    pr_number: int, head_ref: str, resolver: Callable[..., str | None] | None, repo_root: str | None,
    daemon_agent_canonical: str, has_override: bool,
) -> tuple[str, str]:
    """``(owner label, STRANDED label)`` for one excluded open PR; both empty when unresolvable."""
    if resolver is None or not head_ref:
        return "", ""
    try:
        owner = resolver(head_ref, repo_root=repo_root) or ""
    except Exception as exc:  # noqa: BLE001 — keep status alive
            # Surface the diagnostic so a permission/parse error
            # while reading repo identity does not silently
            # suppress STRANDED markers (#448 review MEDIUM).
        print(
            f"NOTE: status owner-resolve failed for PR #{pr_number} "
            f"head_ref={head_ref!r} repo_root={repo_root!r}: "
            f"{type(exc).__name__}: {exc}"
        )
        owner = ""
    if not owner:
        return f" head_ref={head_ref} owner=unresolved", ""
    stranded_label = ""
    if daemon_agent_canonical and owner != daemon_agent_canonical and not has_override:
        stranded_label = (
            f" STRANDED=YES (no worker in this daemon owns "
            f"prefix '{owner}'; daemon agent="
            f"'{daemon_agent_canonical}')"
        )
    return f" head_ref={head_ref} owner={owner}", stranded_label


def _render_unreachable_excluded_prs(
    excluded_unreachable_entries: list[tuple[int, str]],
) -> None:
    """Render excluded refs whose live state could not be verified."""
    if not excluded_unreachable_entries:
        return
    print("\n--- excluded PRs unreachable from GitHub (snapshot fetch failed) ---")
    for pr_number, error in excluded_unreachable_entries:
        print(f"PR #{pr_number}: snapshot_error={error}")
