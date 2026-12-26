# Source part of ``_daemon_orchestrate_defer``: the entry points: orchestrate_defer and
# detect_orchestration_mode.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_bodies import OrchestrateDeferError, build_tracking_issue_body
    from codex_own_pr._daemon_defer_labels import _gh_pr_field
    from codex_own_pr._daemon_defer_merge import _defer_and_merge_parent
    from codex_own_pr._daemon_defer_modes import OrchestrationMode, _ModeSpec
    from codex_own_pr._daemon_defer_review import (
        _findings_blocks,
        _gh_repo_slug,
        _is_followup_pr_head_ref,
        _is_followup_pr_title,
        _latest_review_body,
    )
    from codex_own_pr._daemon_orchestrate_defer import _MODE_SPECS, _ensure_tracking_issue_for_defer, logger

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


def orchestrate_defer(
    *, pr_number: int, mode: OrchestrationMode, repo_root: str, repo: str | None = None, agent_slug: str,
    dispatch_head_sha: str | None = None,
) -> bool:
    """Open follow-up + post defer comment + merge parent.

    Returns True on success, False on any step failure. The caller
    (``try_launch_pr``) falls through to the normal LLM-on-parent
    path on False so a transient gh failure doesn't permanently
    block the PR — the next poll cycle re-evaluates.

    Args:
        pr_number: parent PR number.
        mode: ``"high-ultramerge"``, ``"medium-only"``, or
            ``"mixed-ultramerge"``.
        repo_root: absolute path to the consumer repo (used for the
            finish-script lookup).
        repo: ``owner/repo`` slug. Resolved via gh if not given.
        agent_slug: the daemon's canonical agent identity
            (``resolve_daemon_agent`` upstream — e.g. ``"morpheus"`` for
            QTP, ``"codex"`` for hstack-self, ``"imu-nerona"`` for KLLM).
            Stamped into the tracking-issue body as ``Owner: <slug>`` so
            ``the deferral flow`` can resolve the owning daemon and open
            the real-fix PR (an ownerless ``deferred-medium`` issue is refused).
            MUST match the slug ``the deferral flow`` resolves the intake
            daemon to (its configured ``daemon``/``cto`` role or
            ``OWN_PR_DAEMON_AGENT``).
        dispatch_head_sha: head SHA the caller's
            ``detect_orchestration_mode`` classified against. If
            provided, the orchestrator re-fetches the live head SHA
            here and aborts when they no longer match — closes the
            race where the head advances between dispatch and this
            call and the stale mode gets applied to the new SHA
            (e.g. MEDIUM-only mode applied to a HIGH-no-ultramerge
            head). Hstack #780 round-2 agent-review HIGH.
    """
    spec = _MODE_SPECS[mode]
    if repo is None:
        repo = _gh_repo_slug(repo_root)

    # ``agent_slug`` no longer names a follow-up branch (issue-based deferral
    # creates no branch), but it is now the OWNER stamped into the tracking
    # issue body (``Owner: <slug>``). ``a follow-up PR`` → ``the deferral flow``
    # refuses an OWNERLESS ``deferred-medium`` issue (the #422 fail-closed: intake
    # exits before opening the real-fix PR unless the issue declares an owner
    # that resolves to the daemon identity). The caller passes
    # ``resolve_daemon_agent(...)`` here (``_daemon_try_launch.py``), i.e. the
    # SAME identity ``the deferral flow::issue_owner_slug`` resolves the intake
    # daemon to (its ``daemon``/``cto`` role or ``OWN_PR_DAEMON_AGENT``), so the
    # owner matches and intake proceeds (hstack#1104 agent-review HIGH).
    owner_slug = (agent_slug or "").strip()
    logger.info(
        "orchestrate-defer: PR #%d mode=%s — daemon orchestrating defer "
        "(filing deferred-medium tracking issue)",
        pr_number, mode,
    )

    try:
        return _orchestrate_defer_steps(
            spec=spec, pr_number=pr_number, mode=mode, repo=repo, repo_root=repo_root,
            owner_slug=owner_slug, dispatch_head_sha=dispatch_head_sha,
        )
    except OrchestrateDeferError as exc:
        logger.warning(
            "orchestrate-defer: PR #%d mode=%s FAILED: %s "
            "(falling through to LLM session)",
            pr_number, mode, exc,
        )
        return False


def _orchestrate_defer_steps(
    *, spec: _ModeSpec, pr_number: int, mode: OrchestrationMode, repo: str, repo_root: str, owner_slug: str,
    dispatch_head_sha: str | None,
) -> bool:
    """``orchestrate_defer``'s steps; an ``OrchestrateDeferError`` from any of them is the caller's to report."""
    current_head = _verified_current_head(
        pr_number=pr_number, repo=repo, mode=mode, dispatch_head_sha=dispatch_head_sha
    )
    # ONE verdict read feeds both the tracker (or theme section) and the parent's cross-link (hstack#5481).
    verdict_body = _current_head_verdict(pr_number=pr_number, repo=repo, current_head=current_head)
    findings_block = _findings_blocks(verdict_body, spec.verdict_sections)

    # Medium-defer is codex-free (2026-07-21): a plain ownerless
    # ``deferred-medium`` tracking issue is accepted by the merge gate (no
    # owner/auto-fixer required), so an unresolved owner is NOT a reason to
    # refuse the tracker and fall through to an LLM session (which would spend
    # the exact credit this change removes). ``owner_slug`` is recorded on the
    # issue body when available as a courtesy pointer, but is not required.

    issue_number = _ensure_tracking_issue_for_defer(
        spec=spec, pr_number=pr_number, mode=mode, repo=repo, repo_root=repo_root,
        current_head=current_head, owner_slug=owner_slug, findings_block=findings_block, verdict_body=verdict_body,
    )
    if issue_number is None:
        logger.info(
            "orchestrate-defer: PR #%d mode=%s — another handler "
            "owns tracking-issue creation; not spawning parent fallback",
            pr_number, mode,
        )
        return True
    logger.info("orchestrate-defer: PR #%d — tracking issue #%d", pr_number, issue_number)
    return _defer_and_merge_parent(
        spec=spec, pr_number=pr_number, mode=mode, repo=repo, repo_root=repo_root,
        current_head=current_head, issue_number=issue_number, findings_block=findings_block,
    )


def _verified_current_head(
    *, pr_number: int, repo: str, mode: OrchestrationMode, dispatch_head_sha: str | None
) -> str:
    """The PR's live head SHA, refused when unresolvable or no longer the head the caller classified."""
    current_head = _gh_pr_field(
        pr_number=pr_number, repo=repo, field="headRefOid"
    )
    if not current_head:
        raise OrchestrateDeferError(
            f"cannot resolve current head SHA for PR #{pr_number}"
        )
    # Head-stability guard: when the caller supplied the SHA it
    # classified against, refuse to proceed if the live head has
    # advanced — orchestrating with a stale ``mode`` against the
    # new head would apply (for example) a MEDIUM-only defer to a
    # HIGH-no-ultramerge SHA. The caller (``try_launch_pr``) gets
    # False back and falls through to the LLM session, which will
    # re-classify on the next snapshot.
    # Hstack #780 round-2 agent-review HIGH.
    if dispatch_head_sha and dispatch_head_sha != current_head:
        raise OrchestrateDeferError(
            f"head advanced between dispatch ({dispatch_head_sha[:8]}) "
            f"and orchestrate ({current_head[:8]}) for PR #{pr_number}; "
            f"refusing to apply mode={mode!r} to the new head"
        )
    return current_head


def _current_head_verdict(*, pr_number: int, repo: str, current_head: str) -> str:
    """The verdict for ``current_head``; refused when no such verdict exists."""
    verdict_body = _latest_review_body(
        pr_number=pr_number, repo=repo, current_head=current_head
    )
    # Re-verify the verdict actually matches the current head SHA
    # — if the head advanced between dispatch and this lookup, the
    # orchestrator MUST abort. Without this guard the daemon could
    # defer on the wrong head. Hstack #780 round-1 agent-review HIGH.
    if not verdict_body:
        raise OrchestrateDeferError(
            "latest agent-review verdict does not match the current "
            f"head SHA for PR #{pr_number} ({current_head})"
        )
    return verdict_body


def _tracking_issue_body_for(
    *, spec: _ModeSpec, pr_number: int, repo: str, current_head: str, owner_slug: str, findings_block: str
) -> str:
    """The tracking-issue body for this deferral, linking the parent by URL when gh resolves one."""
    pr_url = _gh_pr_field(
        pr_number=pr_number, repo=repo, field="url"
    )
    parent_ref = pr_url or f"#{pr_number}"
    # ``Owner: <slug>`` is REQUIRED — it is what ``the deferral flow``
    # parses (``^owner\s*:\s*<slug>``, case-insensitive) to resolve the
    # owning daemon before opening the real-fix PR. ``owner_slug`` is the
    # daemon's canonical identity (``resolve_daemon_agent``), so it
    # canonicalizes to the same slug intake resolves itself to. Body shape
    # is shared with the post-merge watchdog via ``build_tracking_issue_body``.
    return build_tracking_issue_body(
        spec=spec,
        pr_number=pr_number,
        current_head=current_head,
        owner_slug=owner_slug,
        findings_block=findings_block,
        parent_ref=parent_ref,
    )


def detect_orchestration_mode(
    *,
    snapshot_comments: list[dict[str, str]],
    snapshot_title: str,
    snapshot_head_ref: str = "",
    current_head: str,
    has_ultramerge_label: bool,
) -> OrchestrationMode | None:
    """Decide if a PR qualifies for daemon-orchestrated deferral.

    Returns the mode to use, or ``None`` if the dispatch should fall
    through to the LLM-driven path.

    Decision rules (mirror the bash claude-daemon dispatch):

    * ``Follow-up`` PRs NEVER get orchestrated defer (no recursive
      deferral, Agent PR Review Rule 3.5). Guard by title and head ref
      so the daemon stays fail-closed when a title lookup fails.
    * ``DESIGN_CONFLICT≥1`` blocks orchestration entirely.
    * ``HIGH≥1 + ultramerge label + DESIGN_CONFLICT=0`` →
      ``"high-ultramerge"``.
    * ``HIGH=0 + MEDIUM≥1 + DESIGN_CONFLICT=0`` →
      ``"medium-only"`` regardless of label (Rule 2/3 always-defer).
      LOW alone does NOT reach this state: a LOW-only verdict opens no
      deferral (operator ruling 2026-09-18) and returns ``None``, which
      ``own_pr_review_state.classify`` reports as ``clean_pass``.
    * Already has a current-SHA defer comment → ``None`` (let the
      recovery hook complete the merge if needed).
    """
    if (
        _is_followup_pr_title(snapshot_title)
        or _is_followup_pr_head_ref(snapshot_head_ref)
    ):
        return None

    verdict_body = _latest_current_head_verdict(snapshot_comments, current_head)
    if verdict_body is None:
        return None
    if _has_current_head_defer_comment(snapshot_comments, current_head):
        return None
    return _mode_for_verdict_counts(verdict_body, has_ultramerge_label=has_ultramerge_label)


def _latest_current_head_verdict(snapshot_comments: list[dict[str, str]], current_head: str) -> str | None:
    """The body of the latest agent-review verdict naming ``current_head``, or None."""
    # Find the latest agent-review verdict matching the current head SHA.
    matching: list[dict[str, str]] = []
    for c in snapshot_comments:
        body = c.get("body", "")
        if body.startswith("## Agent Review") and current_head in body:
            matching.append(c)
    if not matching:
        return None
    return matching[-1]["body"]


def _has_current_head_defer_comment(snapshot_comments: list[dict[str, str]], current_head: str) -> bool:
    """Whether a canonical defer comment for ``current_head`` is already posted."""
    # Existing-defer guard. Match BOTH the canonical issue form
    # (``MEDIUMs deferred to issue #N``) and the legacy PR form
    # (``MEDIUMs deferred to #N``): both share the
    # ``<SEV> deferred [(ultramerge) ]to `` prefix, so checking that
    # prefix is additive/backward-compatible.
    for c in snapshot_comments:
        body = c.get("body", "")
        if current_head not in body:
            continue
        if (
            body.startswith("MEDIUMs deferred to ")
            or body.startswith("HIGHs deferred (ultramerge) to ")
            or body.startswith("findings deferred (ultramerge) to ")
        ):
            return True
    return False


def _verdict_section_count(verdict_body: str, section: str) -> int:
    """The finding count a ``### <SECTION> (N)`` heading declares, 0 when absent."""
    m = re.search(rf"^### {section} \((\d+)\)", verdict_body, re.MULTILINE)
    return int(m.group(1)) if m else 0


def _mode_for_verdict_counts(verdict_body: str, *, has_ultramerge_label: bool) -> OrchestrationMode | None:
    """The orchestration mode the verdict's severity counts call for (rules in ``detect_orchestration_mode``)."""
    high = _verdict_section_count(verdict_body, "HIGH")
    medium = _verdict_section_count(verdict_body, "MEDIUM")
    low = _verdict_section_count(verdict_body, "LOW")
    design_conflict = _verdict_section_count(verdict_body, "DESIGN_CONFLICT")

    if design_conflict > 0:
        return None
    if high > 0 and has_ultramerge_label:
        # MIXED case (HIGH + MEDIUM/LOW + ultramerge) gets its own
        # mode so the MEDIUMs aren't silently dropped at parent-merge
        # time. Recovery script matches ``findings deferred
        # (ultramerge) to issue #N`` as the canonical mixed shape; we
        # produce it. Hstack #780 audit, 2026-05-20.
        if medium > 0 or low > 0:
            return "mixed-ultramerge"
        return "high-ultramerge"
    # LOW alone is NOT deferrable (operator ruling 2026-09-18) — see the
    # matching guard in _daemon_try_launch._classify_current_sha_verdict_mode
    # and own_pr_review_state.classify, which must agree about a given head.
    if high == 0 and medium > 0:
        return "medium-only"
    return None
