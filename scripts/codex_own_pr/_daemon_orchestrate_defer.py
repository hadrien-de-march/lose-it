"""Daemon-orchestrated PR deferral for the hstack own-PR daemon.

Mirrors the bash implementation in
``templates/scripts/claude-own-pr-daemon.sh`` (function
``_daemon_orchestrate_defer``). Both daemons MUST keep the same
canonical first-line shapes for the defer comment so
``pr-finish-deferred-merge.sh`` recognizes them:

* ``HIGHs deferred (ultramerge) to issue #N``      — high-ultramerge mode
  (HIGH≥1 + ultramerge label, no MEDIUM/LOW)
* ``MEDIUMs deferred to issue #N``                 — medium-only mode
  (HIGH=0 + MEDIUM/LOW≥1, regardless of label)
* ``findings deferred (ultramerge) to issue #N``   — mixed-ultramerge mode
  (HIGH≥1 + MEDIUM/LOW≥1 + ultramerge label — defers EVERY severity
  so the MEDIUMs aren't silently dropped at parent-merge time)

When a PR's latest agent-review verdict (matching the current head
SHA) qualifies for daemon-orchestrated deferral, the daemon itself
files a ``deferred-medium``-labeled tracking ISSUE capturing the deferred
findings, posts the deferral comment on the parent (with
``**Source SHA:** <sha>``), and merges the parent via the recovery
script. The LLM child is NOT spawned for the parent in this case —
closes the recurring failure mode where the LLM ignored the
ultramerge instruction in ``own-pr.md`` and pushed fix commits to
the parent branch instead of deferring.

Issue-based deferral (A1b) replaces the legacy
"open a stub follow-up PR carrying a ``.followups.d/`` marker"
producer path. A stub follow-up restated the deferred findings
instead of LANDING them; the merge gate already REFUSES a stub
follow-up whose diff is bookkeeping-only (``pr-merge-preflight.sh``
/ ``guarded-gh-pr-merge.sh`` exit 10, hstack#1073→#1074,
lose-it#2742). The producer now files a ``deferred-medium``
tracking issue instead. Medium-defer is codex-free (2026-07-21): there
is NO auto-fixer, so the OPEN ``deferred-medium`` issue is the WHOLE
durable artifact and the finding is resolved by a normal follow-up PR
at the owner's discretion. So the flow is:
defer → ``deferred-medium`` issue → (later) an owner-authored follow-up
PR that closes it.

Surfaced for codex daemon by QTP #2315 — ultramerge label +
HIGH=2 verdict + 4 LLM-driven commits iterating on the parent.
The bash daemon (PR #772) already had this; the codex daemon
didn't.

The function operates entirely via ``gh`` REST/CLI calls — no
local worktree, no git fetch, no race against the writer-lease
infrastructure. Idempotent: if an OPEN tracking issue with the
canonical title already exists, reuse it (rewriting its body to the
current findings); a CLOSED title match is a resolved tracker and
a fresh issue is filed instead.

ONE MODULE, SEVERAL FILES (hstack#1489 size cap). ``_exec_source_part``
executes the ``_daemon_defer_*.py`` parts beside this file into THIS module's
namespace, in the original definition order, so every function still reads
its globals here: a monkeypatch on this module reaches every caller, and a
by-path sideload needs no importable package. The ``TYPE_CHECKING`` imports
only tell a type checker which part writes each name.
"""

from __future__ import annotations

import collections
import importlib.machinery
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from codex_own_pr import _tracker_listing as tracker_listing

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_bodies import OrchestrateDeferError as OrchestrateDeferError
    from codex_own_pr._daemon_defer_bodies import _theme_policy_for_defer, _theme_section_resolver
    from codex_own_pr._daemon_defer_bodies import build_defer_comment_body as build_defer_comment_body
    from codex_own_pr._daemon_defer_bodies import build_tracking_issue_body as build_tracking_issue_body
    from codex_own_pr._daemon_defer_claims import ensure_single_tracking_issue
    from codex_own_pr._daemon_defer_issue_history import (
        _ISSUE_TEXT_CHAR_LIMIT,
        _bounded_for_issue_body,
        _missing_overflow_chunks,
        _posted_comment_bodies,
        _stamped_comment_chunks,
        _superseded_parts,
    )
    from codex_own_pr._daemon_defer_issue_rows import _TITLE_PASS_FIELDS as _TITLE_PASS_FIELDS
    from codex_own_pr._daemon_defer_issue_rows import _bounded_sha_matches as _bounded_sha_matches
    from codex_own_pr._daemon_defer_issue_rows import _refuse_saturated_page as _refuse_saturated_page
    from codex_own_pr._daemon_defer_issue_rows import _validate_issue_row as _validate_issue_row
    from codex_own_pr._daemon_defer_issue_rows import _validated_issue_number as _validated_issue_number
    from codex_own_pr._daemon_defer_issue_rows import _validated_issue_rows as _validated_issue_rows
    from codex_own_pr._daemon_defer_labels import (
        _create_tracking_issue,
        _ensure_deferred_medium_label,
        _migrate_reused_tracker_labels,
    )
    from codex_own_pr._daemon_defer_md_fences import _TRACKING_ISSUE_SOURCE_SHA_RE as _TRACKING_ISSUE_SOURCE_SHA_RE
    from codex_own_pr._daemon_defer_md_fences import _closes_fence as _closes_fence
    from codex_own_pr._daemon_defer_md_fences import _fence_opener as _fence_opener
    from codex_own_pr._daemon_defer_modes import (
        _CANONICAL_REVIEW_FOOTER_ALTERNATION as _CANONICAL_REVIEW_FOOTER_ALTERNATION,
    )
    from codex_own_pr._daemon_defer_modes import OrchestrationMode, _ModeSpec
    from codex_own_pr._daemon_defer_modes import _without_canonical_review_footer as _without_canonical_review_footer
    from codex_own_pr._daemon_defer_orchestrate import _tracking_issue_body_for
    from codex_own_pr._daemon_defer_orchestrate import detect_orchestration_mode as detect_orchestration_mode
    from codex_own_pr._daemon_defer_orchestrate import orchestrate_defer as orchestrate_defer
    from codex_own_pr._daemon_defer_review import _findings_blocks as _findings_blocks
    from codex_own_pr._daemon_defer_review import _run_gh
    from codex_own_pr._daemon_defer_tracker_identity import _row_tracker_label_names as _row_tracker_label_names
    from codex_own_pr._daemon_defer_tracker_identity import _validated_issue_state as _validated_issue_state
    from codex_own_pr._daemon_defer_tracker_search import (
        _current_issue_body,
        _title_match_live_status,
    )
    from codex_own_pr._daemon_defer_tracker_search import _exact_title_matches as _exact_title_matches

# Bound BEFORE the grammar import below, which warns on the incomplete-sync
# fallback: a logger assigned further down the module would not exist yet and
# the import crashed with NameError on exactly the path it exists to support
# (round-69 review of hstack#1566).
logger = logging.getLogger(__name__)


def _exec_source_part(*names: str) -> None:
    """Execute the sibling source parts ``<name>.py``, in order, in this module's namespace.

    Resolved beside THIS file (never through ``sys.path``) and compiled by the
    standard source loader, so tracebacks name the part and its bytecode is
    cached. A missing part is a broken install and fails the import loudly.
    """
    for name in names:
        path = Path(__file__).with_name(f"{name}.py")
        loader = importlib.machinery.SourceFileLoader(f"codex_own_pr.{name}", str(path))
        try:
            code = loader.get_code(loader.name)
        except OSError as exc:
            raise ImportError(
                f"{path} could not be read ({type(exc).__name__}: {exc}); _daemon_orchestrate_defer.py is assembled "
                "from the _daemon_defer_*.py parts beside it and they ship together in the scripts group -- re-run "
                "hstack sync so every part is present"
            ) from exc
        if code is None:
            raise ImportError(f"{path} produced no code object; _daemon_orchestrate_defer.py cannot be assembled")
        exec(code, globals())


_exec_source_part("_daemon_defer_signoff", "_daemon_defer_modes")

_MODE_SPECS: dict[OrchestrationMode, _ModeSpec] = {
    "high-ultramerge": _ModeSpec(
        severity_lc="high",
        severity_uc="HIGH",
        defer_first_line_prefix="HIGHs deferred (ultramerge) to issue #",
        legacy_pr_defer_first_line_prefix="HIGHs deferred (ultramerge) to #",
        issue_title_prefix="Deferred HIGH findings from #",
        verdict_sections=("HIGH",),
    ),
    "medium-only": _ModeSpec(
        severity_lc="medium",
        severity_uc="MEDIUM",
        defer_first_line_prefix="MEDIUMs deferred to issue #",
        legacy_pr_defer_first_line_prefix="MEDIUMs deferred to #",
        issue_title_prefix="Deferred MEDIUM findings from #",
        verdict_sections=("MEDIUM", "LOW"),
    ),
    # Mixed-ultramerge: HIGH≥1 AND (MEDIUM+LOW)≥1 AND ultramerge label.
    # Without this mode the HIGH-ultramerge path silently dropped the
    # MEDIUMs at merge time — the parent merged, the tracking issue
    # captured only HIGH, and the MEDIUMs were lost. Recovery script
    # matches ``findings deferred (ultramerge) to issue #N`` as the
    # canonical mixed shape.
    # (Hstack #780 audit, 2026-05-20.)
    "mixed-ultramerge": _ModeSpec(
        severity_lc="findings",
        severity_uc="findings",
        defer_first_line_prefix="findings deferred (ultramerge) to issue #",
        legacy_pr_defer_first_line_prefix="findings deferred (ultramerge) to #",
        issue_title_prefix="Deferred findings from #",
        verdict_sections=("HIGH", "MEDIUM", "LOW"),
    ),
}

# The merge-gate tracking marker for a deferred MEDIUM. REQUIRED on every
# deferral issue (the gate refuses a cross-link to a tracker lacking it). There
# is no auto-fixer — the OPEN issue is the durable artifact.
DEFERRED_MEDIUM_LABEL = "deferred-medium"

#: Follow-up titles, with the severity word SINGULAR or PLURAL. A follow-up
#: carrying ONE finding is naturally written singular ("Follow-up MEDIUM from
#: #N"), which is what the prescribed "Follow-up <sev> from #<parent>"
#: convention produces and what authors overwhelmingly write — sampled
#: 2026-08-29 on a consumer repo, 8 of 9 recent follow-ups were singular.
#: Matching only the plural made those PRs read as non-follow-ups, which is not
#: a cosmetic miss: the classifier then returns ``medium_only_defer``, which
#: invites the recursive deferral the rules forbid AND makes the pre-push gate
#: REFUSE the correct in-parent fix. Measured live on consumer PR #7798.
#: One severity list feeding BOTH follow-up regexes (``_daemon_defer_review.py``), mirroring
#: ``own_pr_review_state._FOLLOWUP_SEVERITY_WORDS`` -- see that module for why
#: the hand-written form was wrong three times running. Over-inclusion is safe
#: (it only suppresses a recursive deferral); under-inclusion causes one.
_FOLLOWUP_SEVERITY_WORDS = ("medium", "high", "low", "finding", "design_conflict")

_exec_source_part(
    "_daemon_defer_bodies", "_daemon_defer_review", "_daemon_defer_labels",
    "_daemon_defer_md_fences", "_daemon_defer_md_html", "_daemon_defer_md_visible",
    "_daemon_defer_md_containers", "_daemon_defer_md_spans", "_daemon_defer_issue_rows",
    "_daemon_defer_tracker_identity", "_daemon_defer_tracker_search", "_daemon_defer_issue_history",
    "_daemon_defer_claims", "_daemon_defer_merge", "_daemon_defer_orchestrate",
)


def _first_open_title_match(*, repo: str, candidates: list[int], title: str) -> tuple[int | None, list[str]]:
    """The first candidate still OPEN under ``title`` on a live re-read, and why each earlier one was not."""
    reasons: list[str] = []
    for number in candidates:
        why = _title_match_live_status(repo=repo, number=number, title=title)
        if why is None:
            return number, reasons
        reasons.append(f"#{number}: {why}")
    return None, reasons


def _open_issues_by_title(*, repo: str, title: str) -> list[int]:
    """Every OPEN tracking issue with the exact title, oldest first.

    This is the primary duplicate guard, keyed on parent+title (never on
    branch or head SHA) — exactly like the legacy follow-up-PR title
    idempotency that motivated hstack#894.

    Only OPEN matches are reused. A CLOSED tracking issue is a RESOLVED
    tracker: the real-fix PR auto-produced by ``a follow-up PR`` (or by the
    next own-pr session) already landed and closed it. Re-pointing a
    resolved tracker at NEW (different-SHA) findings would silently attach
    current-head findings to an issue whose body + auto-fix context still
    describe the OLD, already-fixed findings — and the closed issue would
    no longer re-trigger ``a follow-up PR``. So a CLOSED-only title match is
    treated as "no reusable issue": the caller files a FRESH issue for the
    new findings and the closed one stays as audit history (hstack#1104
    agent-review HIGH). When OPEN matches exist the oldest number wins
    (deterministic if a race left duplicates).

    Read LIVE from the REST listing of the open ``deferred-medium`` trackers
    (``_tracker_listing``, ``fresh=True``: this runs under the filing claim, so
    a tracker filed seconds ago is seen), never from GitHub's issue search,
    whose 30-a-minute limit starved every deferral of a consumer on 2026-12-19
    and whose lagging index hid a just-filed tracker (hstack#5721). The live
    listing refreshes the shared cache for the readers. A per-parent title also
    reads its parent's timeline, so an OPEN exact-title tracker without the
    label (legacy ``codex:fix``, mislabelled) is still reused and re-labelled
    (hstack#1691), as the title search did.
    """
    with tracker_listing.refusals_as(OrchestrateDeferError):
        return tracker_listing.filing_title_numbers(lambda args: _run_gh(list(args)), repo=repo, title=title)


def _create_or_reuse_after_failure(
    *, parent_pr: int, mode: OrchestrationMode, repo: str, title: str, issue_body: str,
    create_issue: Callable[[], int],
) -> int:
    """File the tracker; if the create fails, reuse an OPEN title match that appeared meanwhile."""
    try:
        return create_issue()
    except OrchestrateDeferError:
        # Backstop for any path that still races outside the shared
        # claim (for example an older LLM prompt in a consumer): if an
        # OPEN title match appeared after our pre-create search, reuse
        # it (and refresh its body) instead of surfacing a
        # duplicate-create failure.
        existing_after_failure, not_reusable = _first_open_title_match(
            repo=repo, candidates=_open_issues_by_title(repo=repo, title=title), title=title
        )
        if not_reusable:
            # Fail-visible, as on the primary path (round-56 review of
            # hstack#1566): each candidate that appeared and then stopped
            # being an OPEN tracker under this title is named with why.
            logger.warning(
                "orchestrate-defer: PR #%d mode=%s — after the create failure, title-matched issue(s) "
                "were not reusable on the live re-read (%s); expected exact title %r",
                parent_pr, mode, "; ".join(not_reusable), title,
            )
        # A match that appeared and then stopped being an OPEN tracker under
        # this title before we could reuse it is skipped: there is nothing
        # safe to write to, and if none is left the create failure is the
        # real error.
        if existing_after_failure is not None:
            logger.info(
                "orchestrate-defer: PR #%d mode=%s — create failed "
                "after OPEN title-matched tracking issue #%d appeared; "
                "reusing it and refreshing its body",
                parent_pr, mode, existing_after_failure,
            )
            _refresh_tracking_issue(repo=repo, number=existing_after_failure, body=issue_body)
            return existing_after_failure
        raise


def _refresh_tracking_issue(*, repo: str, number: int, body: str) -> None:
    """Rewrite a reused OPEN tracking issue's body + re-assert the label.

    A reused OPEN issue may have been created by an EARLIER, different-SHA
    deferral attempt (e.g. one that aborted before the parent merged). Its
    body — including the ``**Source SHA:**`` and the captured findings —
    would otherwise still describe the OLD findings while the parent's defer
    comment cross-links the CURRENT head. Rewriting the body on every reuse
    keeps the issue an accurate snapshot of the deferral it's actually attached
    to (hstack#1104 agent-review HIGH). ``--add-label`` re-asserts
    ``deferred-medium`` (idempotent) so a reused issue that somehow lost the
    label still carries it.

    Medium-defer is codex-free (2026-07-21): there is no auto-fixer workflow to
    re-fire, so NO retrigger comment is posted — the refreshed OPEN issue is the
    durable artifact on its own.
    """
    # Provision the label first (label-migration safety, hstack#1480): a consumer
    # that never created ``deferred-medium`` would otherwise fail the migration.
    _ensure_deferred_medium_label(repo=repo)
    # Refresh the BODY (no ``--add-label``/``--remove-label`` here, so this edit
    # emits NO label event). APPEND-ONLY in effect: whatever the issue says at
    # this instant is kept VERBATIM under a superseded heading, inside a fence
    # longer than any backtick run it contains, so the identity predicate never
    # reads a stale ``**Source SHA:**`` out of it and a human can still read it.
    # The re-read and the write are still two calls with a gap -- GitHub offers
    # no conditional update on an issue body -- but what a wrong match now costs
    # is a demoted section, never lost writing (hstack#1566 DECIDED 2026-08-21,
    # option 1 of the round-11 escalation). The body is BOUNDED to the limit
    # GitHub enforces: what no longer fits is moved, oldest first, into
    # comments on the same issue, and moved BEFORE the body is rewritten --
    # if a comment cannot be posted the body is left as it was and nothing is
    # lost (round-28 review of hstack#1566). A retry after a partial move
    # reads the comments already on the issue first and reposts none of
    # them (round-29 review MEDIUM).
    previous = _current_issue_body(repo=repo, number=number)
    live, sections = _superseded_parts(body, previous)
    kept, moved = _bounded_for_issue_body(live, sections)
    chunks = _stamped_comment_chunks(moved, previous=previous)
    if chunks:
        logger.warning(
            "orchestrate-defer: issue #%d in %s: the refreshed body would exceed GitHub's %d-character "
            "limit; %d superseded section(s) moved into %d comment(s) on the issue BEFORE the body is "
            "rewritten (nothing dropped; the body keeps the live findings and the newest history)",
            number, repo, _ISSUE_TEXT_CHAR_LIMIT, len(moved), len(chunks),
        )
    posted = _posted_comment_bodies(repo=repo, number=number) if chunks else collections.Counter()
    missing = _missing_overflow_chunks(chunks, posted)
    if len(missing) < len(chunks):
        logger.info(
            "orchestrate-defer: %d of %d overflow history comment(s) already on issue #%d; posting the rest",
            len(chunks) - len(missing), len(chunks), number,
        )
    for chunk in missing:
        _run_gh(["issue", "comment", str(number), "--repo", repo, "--body", chunk])
    _run_gh(["issue", "edit", str(number), "--repo", repo, "--body", kept])
    # Then migrate the LABELS atomically via a single REST PATCH — see
    # ``_migrate_reused_tracker_labels`` for why gh's ``--add-label`` +
    # ``--remove-label`` (two unordered GraphQL mutations) is unsafe here.
    _migrate_reused_tracker_labels(repo=repo, number=number)


def _ensure_tracking_issue_for_defer(
    *, spec: _ModeSpec, pr_number: int, mode: OrchestrationMode, repo: str, repo_root: str, current_head: str,
    owner_slug: str, findings_block: str, verdict_body: str,
) -> int | None:
    """The single tracking issue for this deferral (reused or filed), or None when another handler owns it."""
    issue_title = f"{spec.issue_title_prefix}{pr_number}"
    issue_body = _tracking_issue_body_for(
        spec=spec, pr_number=pr_number, repo=repo, current_head=current_head,
        owner_slug=owner_slug, findings_block=findings_block,
    )

    def _create_issue_under_claim() -> int:
        return _create_tracking_issue(
            repo=repo, title=issue_title, body=issue_body,
        )

    # Theme mode (theme-medium-trackers PR 4): the section append replaces the per-parent filing.
    policy = _theme_policy_for_defer(mode=mode, pr_number=pr_number, repo=repo, repo_root=repo_root)
    resolve = None if policy is None else _theme_section_resolver(
        policy=policy, pr_number=pr_number, repo=repo, current_head=current_head, owner_slug=owner_slug,
        verdict=verdict_body,
    )
    return ensure_single_tracking_issue(
        parent_pr=pr_number, mode=mode, repo=repo, repo_root=repo_root, title=issue_title, issue_body=issue_body,
        current_head=current_head, create_issue=_create_issue_under_claim, resolve=resolve,
    )
