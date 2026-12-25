#!/usr/bin/env python3
"""Classify the latest Agent Review verdict for a PR into a deterministic state.

Consumed by the Wake-up Decision Tree in ``templates/claude/commands/own-pr.md``
to eliminate LLM interpretation of review verdicts. The own-pr loop calls this
at every wake-up; the emitted state maps mechanically to one action (fix HIGH,
defer MEDIUMs + merge, escalate DESIGN_CONFLICT, merge clean pass, or wait).

Output contract:

* On success: exits 0; writes a single state token (one of the values in
  :data:`ALL_STATES`) on stdout. ``--json`` widens stdout to a structured
  blob with ``state``, ``rationale``, the parsed finding counts, and
  (hstack#1141, ``--json`` only): ``prior_deferral_present`` / ``defer_round``
  / ``prior_deferral_issues`` (so a REPEAT ``medium_only_defer`` on the same
  parent is recognised as a RE-STAMP round rather than a clean first-round
  deferral, and the caller is handed the tracker to re-stamp — gate on round
  count, not the binary HIGH=0), ``deferral_names_current_head`` (hstack#5542 — the NEWEST eligible cross-link's
  Source SHA names the current head), ``deferral_stale`` (hstack#1573 — the newest one does not; both are false
  with no eligible cross-link. ``deferral_stale_blocks_merge`` says when ``guarded-gh-pr-merge.sh`` refuses it:
  re-stamp the tracker and cross-link at the current head first. The merge gate, not this reader, checks the
  tracker's open state and label) and ``medium_citations`` / ``low_citations`` (the cited
  ``file:line`` of each finding, so the caller can diff them against
  ``origin/main...HEAD`` to tell parent-own-code from main-resident findings).
  On ``medium_only_defer`` it also carries ``ci_tests_green`` /
  ``ci_failing_rows`` / ``ci_red_cause`` / ``ci_red_action`` /
  ``ci_focus_waiver`` (hstack#1683; the last names the focus waive-FAILED
  lanes applied under an ACTIVE window, hstack#1919, or why none were) and
  ``ci_advisory_rows`` (the non-green rows the base ``merge_gate`` declares
  ADVISORY, read through the gate's own ``merge_gate_knobs.py``: reported,
  never counted as red, never a reason to push; hstack#2126): when
  the tests-green gate refuses the head, "defer and merge" is unreachable and
  ``ci_red_action`` names the one push or rerun that repairs it, routed by the
  caller-supplied ``--ci-red-cause`` (``classify_ci_red_cause`` until supplied).
  The bare-token state set is unchanged for back-compat.
* On failure to query / parse: exits 2; writes a diagnostic on stderr.

The script is intentionally read-only and side-effect-free: it does not
post comments, push commits, or merge anything. Routing on the state is
the caller's responsibility.

States:

* ``no_review`` — no canonical comment or QTP automated PR review at the
  current HEAD SHA.
* ``high_findings`` — latest review at HEAD has HIGH >= 1.
* ``design_conflict`` — latest review at HEAD has DESIGN_CONFLICT >= 1
  (auto-escalates per CLAUDE.md Agent PR Review Rule 11).
* ``medium_only_defer`` — HIGH = 0, DESIGN_CONFLICT = 0, MEDIUM >= 1,
  and (for a deferral follow-up PR) no hstack#4702 safeguard refuses. A LOW-only verdict is ``clean_pass``
  (operator ruling 2026-09-18). Emitted under BOTH ``review.medium_blocks_merge`` policies: strict means
  "MEDIUM blocks UNLESS a VALIDATED medium-only deferral discharges it" (``guarded-gh-pr-merge.sh``), and the
  advisory opt-out makes the cross-link non-blocking bookkeeping. A REPEAT round (``defer_round >= 1``)
  stays in this state and RE-STAMPS the existing tracker to the current head —
  it never escalates (operator ruling 2026-09-08).
* ``test_only_high_defer`` — HIGH >= 1, every one only in files the base's ``review.test_only_high`` declares
  as tests, on a parent (never a follow-up) that may still defer: routed like ``medium_only_defer``.
* ``medium_only_fix_in_parent`` — the same shape as ``medium_only_defer`` but
  ``defer_round >= 3``: three deferral rounds on one parent stop deferring and
  fix the MEDIUMs in the parent in ONE batched push. No further deferral, and
  still no escalation (operator ruling 2026-09-08).
* ``medium_only_in_followup`` — RETIRED (hstack#4702, operator ruling
  2026-11-23): no longer emitted. A follow-up PR's MEDIUM-only verdict takes the
  SAME route as a parent's (``medium_only_defer`` at deferral rounds 1-2,
  ``medium_only_fix_in_parent`` from round 3), except that it may defer only
  when its verdict graded every original of each MANIFEST tracker, in the
  current inventory, with none UNRESOLVED, and only at a known deferral depth
  (``_own_pr_review_state_followup.py``); otherwise it is
  ``medium_only_fix_in_parent`` with ``followup_deferral_block`` naming the
  safeguard. A tracker with no originals manifest has nothing to grade: it
  refuses only at review rounds 1-2, and so does a depth of 2 or more
  (``_own_pr_review_state_bound.py``, hstack#4891 and operator 2026-11-26 on
  hstack#4959). The round bound never waives the grading of a manifest
  tracker. A trusted verdict that does not read makes the round unprovable
  (``review_round: null``, ``review_round_unprovable`` names it, as Agent
  Review's round ``unknown``): where the round decides, the follow-up fixes in
  place (``round_unknown``). An UNRESOLVED original is ``high_findings``.
* ``clean_pass`` — HIGH = 0 and MEDIUM = 0. LOW findings MAY be present:
  they are advisory under either ``review.medium_blocks_merge`` policy, are
  reported in ``low_citations``, and open no deferral (operator ruling
  2026-09-18), so this state does NOT assert the head is finding-free. Ready
  to merge once required checks are green and the branch is conflict-free
  (the script does not verify those — the caller does).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

#: The two module names that mean "the sibling package itself is absent".
#: Anything else propagates untouched, so a dependency that is genuinely broken
#: INSIDE the helper keeps its own traceback instead of being relabelled.
_ACCOUNT_PIN_MODULES = ("codex_own_pr", "codex_own_pr._gh_account")

try:
    from codex_own_pr._gh_account import (  # noqa: E402
        GhAccountPinError,
        pin_gh_token,
    )
except ModuleNotFoundError as _exc:  # noqa: E402
    if _exc.name not in _ACCOUNT_PIN_MODULES:
        raise
    _HERE = Path(__file__).resolve()
    _EXPECTED = _HERE.parent / "codex_own_pr" / "_gh_account.py"
    _SEARCHED = "\n                  ".join(sys.path)
    raise SystemExit(
        "own_pr_review_state: cannot import codex_own_pr._gh_account, the module that "
        "pins the gh ACCOUNT before any PR state is read. This run REFUSES rather than "
        "inheriting whichever account a peer project last made active in the shared "
        "~/.config/gh/hosts.yml: that identity answers 404 for a private repo, which "
        "reads as 'no open PR' instead of as a failure.\n"
        f"  missing module: {_exc.name}\n"
        f"  this script:    {_HERE}\n"
        f"  expected at:    {_EXPECTED}\n"
        f"  searched:       {_SEARCHED}\n"
        "  fix: stage codex_own_pr/ beside this script - the scripts template group "
        "ships the package and this file together - or re-run: hstack sync"
    ) from _exc
from _deferral_theme_sections import THEME_TITLE_RE as _THEME_TITLE_RE  # noqa: E402 -- after the guard: hstack#5500

# The severity word is SINGULAR when the follow-up carries ONE finding, and
# that is what humans and agents overwhelmingly write: sampled 2026-08-29 on a
# consumer repo, 8 of 9 recent follow-ups were "Follow-up MEDIUM from #N" and
# exactly one was the plural. The prescribed convention is
# "Follow-up <sev> from #<parent>", and <sev> for a single finding IS singular,
# so the convention and this pattern disagreed — with the convention winning in
# practice. An undetected follow-up is classified ``medium_only_defer``, which
# both invites the recursive deferral the rules forbid AND makes the pre-push
# gate REFUSE the correct in-parent fix ("Rule 2/3 deferral applies"), so the
# tooling actively pushed authors onto the forbidden path. Measured live on
# consumer PR #7798.
#: The severity words a follow-up can be NAMED for, as ONE list feeding BOTH
#: the title regex and the head-ref regex below.
#:
#: Written out severity-by-severity, this list was extended three times and was
#: wrong each time in between: it reached hstack#1770 without ``LOW``, so a
#: LOW-only review on a PR titled ``Follow-up LOWs from #500`` left the PR
#: classified as a PARENT and returned ``medium_only_defer`` -- the recursive
#: deferral this detector exists to prevent. One list, two consumers, and a
#: test binding it to ``_ANY_SEVERITY_HEADER_RE`` (the severities the reviewer
#: actually emits) is what stops a fourth omission.
#:
#: OVER-inclusion here is safe and UNDER-inclusion is the bug: classifying a PR
#: as a follow-up only suppresses a recursive deferral, while missing one
#: causes it. ``DESIGN_CONFLICT`` is included for that reason even though it
#: escalates rather than defers.
_FOLLOWUP_SEVERITY_WORDS = ("medium", "high", "low", "finding", "design_conflict")
_FOLLOWUP_SEVERITY_ALT = "|".join(word + "s?" for word in _FOLLOWUP_SEVERITY_WORDS)
#: Case-insensitive: titles spell severities upper-case (``Follow-up MEDIUMs``)
#: but ``findings`` lower-case, and authors mix both.
_FOLLOWUP_TITLE_RE = re.compile(
    r"^(?:Follow-up (?:" + _FOLLOWUP_SEVERITY_ALT + r") from #|Fix #\d+:)",
    re.IGNORECASE,
)
# Head-ref fallback. ``fix-issue-N`` is the codex shape; the follow-up branch
# shapes are accepted in BOTH word orders because both are produced in the
# wild — the daemon writes ``mediums-followup-from-N`` while hand-created
# branches write ``followup-mediums-from-N`` (the transposition is easy to make
# and impossible to notice, and it silently cost the head-ref fallback on
# #7798, whose branch was ``followup-mediums-from-7781``).
#: The trailing ``(?![^/]*/)`` is a LAST-SEGMENT guard: the shape must fall in
#: the branch's final path component, the same component
#: ``_daemon_orchestrate_defer._is_followup_pr_head_ref`` isolates with
#: ``rsplit("/", 1)[-1]``. Without it ``(?:^|/)`` accepts the shape in ANY
#: segment, so ``team/medium-followup-from-100/ordinary`` -- an ordinary parent
#: branch whose leaf is ``ordinary`` -- read as a follow-up here while the
#: orchestrator read it as a parent. That direction is the dangerous one: a
#: parent classified as a follow-up SKIPS the deferral it owes, silently. The
#: guard reads "no slash remains after the shape", i.e. we are in the last
#: segment (round-17 review of hstack#1770).
_CODEX_FIX_HEAD_RE = re.compile(
    r"(?:^|/)(?:fix-issue-\d+(?:-|$)"
    r"|(?:" + _FOLLOWUP_SEVERITY_ALT + r")-followup-from-\d+"
    r"|followup-(?:" + _FOLLOWUP_SEVERITY_ALT + r")-from-\d+"
    # The legacy ``<N>-medium-followup`` shape, which this regex lacked
    # entirely while the orchestrator accepted it -- see that module's note.
    r"|\d+-medium-followup(?:-|$))(?![^/]*/)"
)

#: STRUCTURAL follow-up identity (hstack#1764). Both readers above key on
#: author-typed prose -- a title prefix, a branch leaf -- and prose drifts: the
#: singular/plural miss (#1770) and the transposed branch leaf were each one
#: character away from the accepted shape, and each cost a live consumer PR
#: (#7635, #7798) a refused push. What a deferral real-fix PR reliably carries
#: is the tracker it closes: ``Fixes #<n>`` in its body, where issue ``<n>`` was
#: titled by the deferral producer from ``_MODE_SPECS.issue_title_prefix``
#: (``Deferred MEDIUM findings from #<parent>``, ``Deferred HIGH findings
#: from #<parent>``, ``Deferred findings from #<parent>``). ``gh pr view
#: --json closingIssuesReferences`` resolves that link to the issue TITLE, so
#: a follow-up is recognised from the tracker it closes with no dependence on
#: how its author spelled the PR title. The title and branch readers stay as
#: fallbacks for legacy follow-ups that predate tracker issues.
#:
#: Over-inclusion is safe here for the same reason as the title regex: reading
#: a PR as a follow-up only suppresses a recursive deferral. The severity word
#: is optional because the ``findings`` mode names none; a THEME tracker title matches case-sensitively, as written.
_TRACKER_TITLE_RE = re.compile(
    r"^(?:(?i:Deferred (?:(?:" + _FOLLOWUP_SEVERITY_ALT + r") )?findings from #\d+)"
    r"|" + _THEME_TITLE_RE.pattern.removeprefix("^") + r")"
)


#: The key :func:`_fetch_pr_data` writes the RESOLVED closing-issue titles
#: under. ``gh pr view --json closingIssuesReferences`` exports
#: ``id``/``number``/``repository``/``url`` and **no title** (verified on gh
#: 2.87.3 against this PR), so the title has to be fetched per issue with
#: ``gh issue view``. Reading a ``title`` key off the reference objects
#: themselves always yields ``None`` in production while every fabricated test
#: fixture passes -- the exact inert-fix shape round 1 of this PR shipped.
_CLOSING_ISSUE_TITLES_KEY = "closingIssueTitles"


def _closes_deferral_tracker(pr_data: JsonObject) -> bool:
    """True when the PR closes an issue titled as a deferral tracker.

    Reads the RESOLVED titles under :data:`_CLOSING_ISSUE_TITLES_KEY`, which
    :func:`_fetch_pr_data` populates from ``gh issue view``; the reference
    objects carry no title of their own. A missing or malformed list reads as
    "no tracker", handing the decision back to the title and branch readers.
    """
    raw = pr_data.get(_CLOSING_ISSUE_TITLES_KEY) or []
    if not isinstance(raw, list):
        return False
    return any(
        isinstance(entry, str) and _TRACKER_TITLE_RE.match(entry) is not None
        for entry in raw
    )


# The classifier ships as this entry point plus sibling ``_own_pr_review_state_*``
# modules (hstack#1489); each name a caller or test reads from this module is
# re-exported below.
try:
    from _own_pr_review_state_chain import annotate_followup, is_followup_by  # noqa: E402
    from _own_pr_review_state_ci_probe import CiProbes  # noqa: E402
    from _own_pr_review_state_ci_probe import (  # noqa: E402
        MergeGateKnobsUnreadable as MergeGateKnobsUnreadable,
    )
    from _own_pr_review_state_ci_probe import _base_merge_gate_config as _base_merge_gate_config  # noqa: E402
    from _own_pr_review_state_ci_probe import _load_sibling as _load_sibling  # noqa: E402
    from _own_pr_review_state_ci_route import CI_RED_CAUSES as CI_RED_CAUSES  # noqa: E402
    from _own_pr_review_state_ci_route import check_ci_red_cause  # noqa: E402
    from _own_pr_review_state_classify import ALL_STATES as ALL_STATES  # noqa: E402
    from _own_pr_review_state_classify import classify as _classify_core  # noqa: E402
    from _own_pr_review_state_cli import CI_UNKNOWN_EXIT as CI_UNKNOWN_EXIT  # noqa: E402
    from _own_pr_review_state_cli import run as _run_cli  # noqa: E402
    from _own_pr_review_state_deferral import _restamp_instruction as _restamp_instruction  # noqa: E402
    from _own_pr_review_state_fetch import (  # noqa: E402
        CLOSING_ISSUE_LOOKUP_TRANSIENT_TOLERANCE as CLOSING_ISSUE_LOOKUP_TRANSIENT_TOLERANCE,
    )
    from _own_pr_review_state_fetch import _closing_issue_targets as _closing_issue_targets  # noqa: E402
    from _own_pr_review_state_fetch import gh_pr_view  # noqa: E402
    from _own_pr_review_state_fingerprint import _finding_opener_count as _finding_opener_count  # noqa: E402
    from _own_pr_review_state_fingerprint import _is_record_shaped as _is_record_shaped  # noqa: E402
    from _own_pr_review_state_followup import followup_context  # noqa: E402
    from _own_pr_review_state_locate import _bounded_sha_matches as _bounded_sha_matches  # noqa: E402
    from _own_pr_review_state_locate import (  # noqa: E402
        _latest_review_and_anchor_at_head as _latest_review_and_anchor_at_head,
    )
    from _own_pr_review_state_locate import _latest_review_at_head as _latest_review_at_head  # noqa: E402
    from _own_pr_review_state_locate import automated_inline_findings as automated_inline_findings  # noqa: E402
    from _own_pr_review_state_locate import latest_review_at_head as latest_review_at_head  # noqa: E402
    from _own_pr_review_state_locate import trusted_publications as trusted_publications  # noqa: E402
    from _own_pr_review_state_medium import _MAX_DEFERRAL_ROUNDS as _MAX_DEFERRAL_ROUNDS  # noqa: E402
    from _own_pr_review_state_parse import _ANY_SEVERITY_HEADER_RE as _ANY_SEVERITY_HEADER_RE  # noqa: E402
    from _own_pr_review_state_parse import (  # noqa: E402
        _TRUSTED_AGENT_REVIEW_LOGINS as _TRUSTED_AGENT_REVIEW_LOGINS,
    )
    from _own_pr_review_state_parse import JsonObject  # noqa: E402
    from _own_pr_review_state_parse import (  # noqa: E402
        _automated_inline_findings as _automated_inline_findings,
    )
    from _own_pr_review_state_parse import _review_counts as _review_counts  # noqa: E402
    from _own_pr_review_state_parse import is_automated_review_body as is_automated_review_body  # noqa: E402
    from _own_pr_review_state_policy import ReviewKnobError as ReviewKnobError  # noqa: E402
    from _own_pr_review_state_policy import (  # noqa: E402
        _read_review_fix_mediums_with_high as _read_review_fix_mediums_with_high,
    )
    from _own_pr_review_state_policy import (  # noqa: E402
        _read_review_medium_blocks_merge as _read_review_medium_blocks_merge,
    )
    from _own_pr_review_state_round_cap import DEFAULT_ROUND_CAP  # noqa: E402
    from _own_pr_review_state_round_cap import read_review_round_cap as read_review_round_cap  # noqa: E402
    from _own_pr_review_state_round_cap import (  # noqa: E402
        read_round_cap_operator_logins as read_round_cap_operator_logins,
    )
    from _own_pr_review_state_test_high import read_test_only_high  # noqa: E402
except ModuleNotFoundError as _exc:  # noqa: E402
    if not (_exc.name or "").startswith("_own_pr_review_state_"):
        raise
    raise SystemExit(
        f"own_pr_review_state: cannot import its sibling module {_exc.name} "
        f"(expected beside {Path(__file__).resolve()}). The scripts template group "
        "ships the classifier and its _own_pr_review_state_*.py modules together - "
        "re-run: hstack sync"
    ) from _exc

#: The sibling scripts the classifier loads from ITS OWN directory, so its "is
#: this head red" answer cannot drift from the merge gate's (hstack#1651): the
#: shared tests-green predicate and the base-owned ``merge_gate:`` row knobs
#: reader (hstack#2126, see ``CiProbes.merge_gate_knobs_path``).
_SCRIPT_DIR = Path(__file__).resolve().parent
_TESTS_GREEN_PREDICATE_PATH = _SCRIPT_DIR / "tests_green_predicate.py"
_MERGE_GATE_KNOBS_PATH = _SCRIPT_DIR / "merge_gate_knobs.py"


def _ci_probes() -> CiProbes:
    """The CI inputs, read from THIS module's globals at call time so a patched one is honoured."""
    return CiProbes(
        predicate_path=_TESTS_GREEN_PREDICATE_PATH,
        merge_gate_knobs_path=_MERGE_GATE_KNOBS_PATH,
        base_merge_gate_config=_base_merge_gate_config,
    )


def _is_followup(pr_data: JsonObject) -> bool:
    """Is this PR itself a deferral real-fix / follow-up PR? ``is_followup_by`` decides (round 4 of #4704)."""
    return is_followup_by(
        pr_data,
        _FOLLOWUP_TITLE_RE.match(str(pr_data.get("title") or "")),
        _CODEX_FIX_HEAD_RE.search(str(pr_data.get("headRefName") or "")),
        closes=_closes_deferral_tracker(pr_data),
    )


def classify(
    pr_data: JsonObject,
    *,
    medium_blocks_merge: bool = True,
    fix_mediums_with_high: bool = True,
    ci_red_cause: str | None = None,
    round_cap: int = DEFAULT_ROUND_CAP,
    round_cap_operator_logins: frozenset[str] = frozenset(),
) -> JsonObject:
    """Pure classification on already-fetched PR data (``_own_pr_review_state_classify.classify``).

    An unknown ``ci_red_cause`` (see :data:`CI_RED_CAUSES`) raises
    ``ValueError`` naming the accepted ones, before anything else is read.
    """
    check_ci_red_cause(ci_red_cause)
    return _classify_core(
        pr_data,
        is_followup=_is_followup(pr_data),
        followup=followup_context(pr_data),
        medium_blocks_merge=medium_blocks_merge,
        fix_mediums_with_high=fix_mediums_with_high,
        ci_red_cause=ci_red_cause,
        probes=_ci_probes(),
        round_cap=round_cap,
        round_cap_operator_logins=round_cap_operator_logins,
    )


def _pin_identity(repo: str | None) -> None:
    """Freeze ``GH_TOKEN`` so a peer's ``gh auth switch`` cannot re-point us.

    ``~/.config/gh/hosts.yml`` is shared by every project on the host, so an
    un-pinned ``gh pr view`` runs as whichever account is active at that
    instant and answers ``Could not resolve to a Repository`` when that
    account cannot see this private repo. See :mod:`codex_own_pr._gh_account`.
    """
    owner = repo.split("/", 1)[0] if repo and "/" in repo else None
    try:
        pin_gh_token("read PR review state", owner=owner)
    except GhAccountPinError as exc:
        raise SystemExit(f"own_pr_review_state: {exc}") from exc


def _fetch_pr_data(pr: int, repo: str | None) -> JsonObject:
    """The PR payload, identity pinned first, with the closing-issue titles resolved."""
    _pin_identity(repo)
    parsed = gh_pr_view(pr, repo)
    annotate_followup(
        parsed, repo, titles_key=_CLOSING_ISSUE_TITLES_KEY, is_followup=_is_followup,
        is_tracker=lambda title: _TRACKER_TITLE_RE.match(title) is not None,
    )
    return parsed


def main(argv: list[str] | None = None) -> int:
    return _run_cli(
        argv,
        fetch_pr_data=_fetch_pr_data,
        read_medium_blocks_merge=_read_review_medium_blocks_merge,
        read_fix_mediums_with_high=_read_review_fix_mediums_with_high,
        classify=classify,
        read_round_cap=read_review_round_cap,
        read_round_cap_operator_logins=read_round_cap_operator_logins,
        read_test_only_high=read_test_only_high,
    )


if __name__ == "__main__":
    raise SystemExit(main())
