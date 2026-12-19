# Source part of ``_daemon_orchestrate_defer``: gh access, the parent's current-head verdict and its sections,
# follow-up naming.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import re
import subprocess
from typing import TYPE_CHECKING

from codex_own_pr._gh_backoff_sibling import run_gh
from codex_own_pr._gh_cli import gh_executable

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_bodies import OrchestrateDeferError
    from codex_own_pr._daemon_defer_modes import (
        _DO_NOT_MERGE_HELD_RC,
        _DO_NOT_MERGE_HELD_SIGNAL,
        FALLBACK_FINDINGS_TEXT,
        _without_canonical_review_footer,
    )
    _FOLLOWUP_SEVERITY_WORDS: tuple[str, ...]  # assigned in _daemon_orchestrate_defer.py before this part runs

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


def _finish_deferred_merge_held(result: subprocess.CompletedProcess[str]) -> bool:
    combined = "\n".join([result.stdout or "", result.stderr or ""])
    return result.returncode == _DO_NOT_MERGE_HELD_RC or _DO_NOT_MERGE_HELD_SIGNAL in combined


#: gh's rendering of "this issue does not exist", which is the one gh failure
#: that genuinely answers the re-read question: the tracker is gone, so file a
#: fresh one. Every OTHER failure is operational and is raised. A bare
#: ``HTTP 404`` is deliberately NOT in this set: an access-layer or proxy 404
#: follows the same path and would file a fresh tracker the moment the next
#: request succeeds -- the duplicate this whole module exists to prevent
#: (round-24 review HIGH on hstack#1566). Only gh's own "this issue is not
#: there" phrasings establish absence.
#: Issue-specific phrasings ONLY. ``GraphQL: Could not resolve`` on its own also
#: matches "Could not resolve to a Repository" -- an auth or slug failure that
#: the fresh-tracker fallback would turn into a duplicate (round-29 review
#: MEDIUM on hstack#1566) -- so it is not an absence signal.
_ISSUE_VIEW_ABSENT = re.compile(r"(?i)(could not resolve to an issue|no issue found)")


#: The longest one ``gh`` call may run: ``deferral_tracker_key.GH_CALL_TIMEOUT_SECONDS`` (hstack#6659), not imported
#: because that module loads this file while it imports (a test pins the two equal).
GH_CALL_TIMEOUT_SECONDS = 120


def _run_gh(
    args: list[str], *, capture_stderr: bool = True, cwd: str | None = None
) -> str:
    """Run gh and return stdout. Raises OrchestrateDeferError on non-zero, or past ``GH_CALL_TIMEOUT_SECONDS``; a
    transport failure is first retried, bounded, by the shared runner (hstack#6720), never a hung call."""
    cmd = [gh_executable(), *args]
    try:
        result = run_gh(cmd, timeout=GH_CALL_TIMEOUT_SECONDS, cwd=cwd)
    except subprocess.TimeoutExpired as exc:
        raise OrchestrateDeferError(f"gh failed: cmd={cmd!r} did not answer within {GH_CALL_TIMEOUT_SECONDS} s "
                                    "(hstack#6659)") from exc
    if result.returncode != 0:
        stderr = result.stderr if capture_stderr else ""
        raise OrchestrateDeferError(
            f"gh failed: cmd={cmd!r} rc={result.returncode} stderr={stderr!r}"
        )
    return result.stdout


def _gh_repo_slug(repo_root: str) -> str:
    """Resolve ``owner/repo`` for the consumer repo via gh."""
    raw = _run_gh(
        ["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
        cwd=repo_root,
    ).strip()
    if not raw:
        raise OrchestrateDeferError(
            f"cannot resolve gh repo slug for repo_root={repo_root!r}"
        )
    return raw


def _latest_review_body(
    *, pr_number: int, repo: str, current_head: str
) -> str:
    """Return the most recent agent-review verdict body for the current head.

    Returns "" if no current-SHA verdict exists yet.
    """
    raw = _run_gh([
        "pr", "view", str(pr_number), "--repo", repo,
        "--json", "comments",
        "--jq",
        '[.comments[] '
        # Trust only the agent-review bot, mirroring the authoritative gate
        # guarded-gh-pr-merge.sh (AGENT_REVIEW_BOT_LOGINS); gh pr view exposes
        # the author as .author.login (hstack#1241).
        '| select(.author.login == "github-actions[bot]" or .author.login == "github-actions") '
        '| select(.body | startswith("## Agent Review")) | '
        f'select(.body | contains("{current_head}"))] '
        "| sort_by(.createdAt) | .[-1].body // \"\"",
    ])
    return raw.strip()


def _existing_defer_count(*, pr_number: int, repo: str, current_head: str) -> int:
    """Return number of canonical defer comments for the current head SHA.

    Matches all three severity shapes in BOTH the canonical issue form
    (``MEDIUMs deferred to issue #N``) and the legacy PR form
    (``MEDIUMs deferred to #N``) the recovery script still recognizes —
    the ``(issue )?`` group makes it additive/backward-compatible.
    """
    raw = _run_gh([
        "pr", "view", str(pr_number), "--repo", repo,
        "--json", "comments",
        "--jq",
        '[.comments[] | select(.body | test('
        '"^(MEDIUMs deferred to (issue )?#|'
        'HIGHs deferred \\\\(ultramerge\\\\) to (issue )?#|'
        'findings deferred \\\\(ultramerge\\\\) to (issue )?#)")) '
        f'| select(.body | contains("{current_head}"))] | length',
    ]).strip()
    try:
        return int(raw)
    except ValueError:
        return 0


def _section_block_or_none(verdict_body: str, section: str) -> str | None:
    """Extract the section block (e.g. ``### HIGH (N)``) from the verdict.

    Returns None when the section is missing OR contains only the
    canonical ``_None._`` empty-section placeholder. This is what lets
    mixed-mode ``_findings_blocks`` skip empty severities cleanly
    rather than emitting noise like ``### LOW\\n_None._``.
    """
    if not verdict_body:
        return None
    lines = verdict_body.splitlines()
    out: list[str] = []
    in_section = False
    header_re = re.compile(rf"^### {re.escape(section)} \(")
    for line in lines:
        if header_re.match(line):
            in_section = True
            continue
        if in_section and line.startswith("### "):
            break
        if in_section and line.strip():
            out.append(line)
    if not out:
        return None
    # Treat the canonical ``_None._`` placeholder as "no findings" so
    # mixed-mode callers can skip the empty section header.
    if all(line.strip() == "_None._" for line in out):
        return None
    return "\n".join(out)


def _section_block(verdict_body: str, section: str) -> str:
    """Extract a section block or return the canonical fallback text.

    Thin wrapper over ``_section_block_or_none`` for callers that want
    a never-empty string. Kept for backward compatibility with the
    pre-fix shape that always returned a fallback placeholder.
    """
    return _section_block_or_none(verdict_body, section) or FALLBACK_FINDINGS_TEXT


def _findings_blocks(verdict_body: str, sections: tuple[str, ...]) -> str:
    """Concatenate one or more verdict sections (HIGH/MEDIUM/LOW) into a single block.

    Mixed-mode orchestration needs the HIGH section block AND the MEDIUM
    section block AND the LOW section block in the follow-up's marker
    + defer comment, so the next own-pr session sees ALL deferred
    findings — not just one severity. Sections that resolve to None via
    ``_section_block_or_none`` (no findings or ``_None._`` placeholder)
    are skipped so the output stays compact.

    Single-section mode (e.g. HIGH-only): returns the raw block content
    without a ``### HIGH`` header — preserves byte-for-byte
    compatibility with the pre-mixed-mode shape so the follow-up's
    surrounding scaffolding (``## Source HIGH findings\\n${block}``)
    doesn't end up with a double-header.

    Multi-section mode (mixed-ultramerge): prefixes each non-empty
    section with ``### {section}`` so the reader can tell HIGH from
    MEDIUM from LOW at a glance.

    The publisher footer is stripped first: the last section has no ``### ``
    header after it, so ``_section_block_or_none`` would otherwise absorb a
    trailing footer into that section (leaving it non-empty even when it is
    really ``_None._``). Stripping here makes a daemon-filed tracker
    byte-identical to a watchdog-filed one for the same findings, so the
    watchdog recognizes it instead of filing a duplicate (hstack#1448 produced
    daemon tracker #1459 whose footer leaked and watchdog duplicate #1460).
    """
    verdict_body = _without_canonical_review_footer(verdict_body)
    extracted: list[tuple[str, str]] = []
    for section in sections:
        block = _section_block_or_none(verdict_body, section)
        if block is not None:
            extracted.append((section, block))
    if not extracted:
        return FALLBACK_FINDINGS_TEXT
    if len(sections) == 1:
        # Single-section call (HIGH-ultramerge or MEDIUM-only) — drop the
        # ``### {section}`` header so the surrounding scaffolding
        # (``## Source {SEVERITY} findings``) doesn't double up.
        return extracted[0][1]
    return "\n\n".join(f"### {section}\n{block}" for section, block in extracted)


# ``_findings_block`` (singular) is kept as an alias for any external
# callers that bound to f546dce1's name; the canonical name is
# ``_findings_blocks`` (plural) since the function joins multiple.
_findings_block = _findings_blocks


# ``_FOLLOWUP_SEVERITY_WORDS`` itself is assigned in ``_daemon_orchestrate_defer.py`` before this part
# runs; a linter cannot see that binding, hence the ``noqa``.
_FOLLOWUP_SEVERITY_ALT = "|".join(word + "s?" for word in _FOLLOWUP_SEVERITY_WORDS)  # noqa: F821
_FOLLOWUP_TITLE_RE = re.compile(
    r"^(?:Follow-up (?:" + _FOLLOWUP_SEVERITY_ALT + r") from #|Fix #\d+:)",
    re.IGNORECASE,
)


def _is_followup_pr_title(title: str) -> bool:
    """Match PR titles that must not recursively defer their own findings."""
    return _FOLLOWUP_TITLE_RE.match(title) is not None


#: Follow-up branch leaves, as a SEVERITY ALTERNATION rather than a list of
#: spelled-out prefixes. The list form carried one entry per
#: severity x number x word-order cell and had to be extended by hand for each
#: new cell; it reached this PR holding 10 of the 12, silently missing
#: ``high-followup-from-`` and ``finding-followup-from-`` — the two SINGULAR
#: spellings of the canonical word order, whose transposed twins were both
#: present. ``s?`` closes the number axis for every severity at once, so a
#: severity can no longer be half-added.
#: The branch alternation is deliberately IDENTICAL to
#: ``own_pr_review_state._CODEX_FIX_HEAD_RE``'s: the two modules answer the
#: same question about the same branch and had already drifted apart once
#: (that module's regex accepted all 12 cells while this list accepted 10).
#: ``tests/test_codex_daemon_orchestrate_defer.py`` pins them equal so the
#: next edit to either must be made to both.
#: The last alternative is the LEGACY ``<N>-medium-followup`` branch shape,
#: which used to be tested separately as ``leaf.endswith("-medium-followup")``.
#: That spelling was both too loose and unshared: too loose because it accepted
#: any leaf ending that way (``x-medium-followup``), where the documented shape
#: and ``codex_own_pr.state._LEGACY_FOLLOWUP_HEAD_RE`` both require the PARENT
#: NUMBER first; unshared because ``own_pr_review_state`` had no matching
#: alternative at all, so ``agent/123-medium-followup`` was a follow-up here
#: and a PARENT there -- routing a MEDIUM verdict to ``medium_only_defer`` and
#: forcing the recursive deferral this module exists to prevent (round-17
#: review of hstack#1770). Folding it into the alternation makes all three
#: modules agree on one spelling.
_FOLLOWUP_HEAD_REF_RE = re.compile(
    r"^(?:fix-issue-[0-9]+(?:-|$)"
    r"|(?:" + _FOLLOWUP_SEVERITY_ALT + r")-followup-from-[0-9]+"
    r"|followup-(?:" + _FOLLOWUP_SEVERITY_ALT + r")-from-[0-9]+"
    r"|[0-9]+-medium-followup(?:-|$))"
)


def _is_followup_pr_head_ref(head_ref: str) -> bool:
    """Match canonical and legacy follow-up head-branch shapes.

    Accepts BOTH word orders — ``mediums-followup-from-N``, which the daemon
    writes, and ``followup-mediums-from-N``, the transposition hand-created
    branches write — in BOTH numbers, for every severity. Both orders read
    identically to a human, which is why a missing cell is silent: consumer
    PR #7798's ``followup-mediums-from-7781`` matched nothing, so the head-ref
    fallback could not rescue its singular title either. Mixed-ultramerge mode
    relies on the ``findings-`` severity so a follow-up carrying HIGH+MEDIUM
    doesn't recurse through the orchestrator on its own findings.
    """
    leaf = head_ref.rsplit("/", 1)[-1]
    return _FOLLOWUP_HEAD_REF_RE.match(leaf) is not None
