"""Rule-keyword contracts the own-pr prompt bodies must keep satisfying.

Pure data, split out of ``_own_pr_prompt_core.py`` (hstack#1489) and
re-exported from it. :mod:`_own_pr_prompt_rules` evaluates these
contracts against the claude prompt marker regions.
"""

from __future__ import annotations

# Rule keywords that must appear in BOTH the claude agnostic core AND
# the codex heredoc body. Each entry is a (canonical_rule_name,
# regex) pair — the regex is searched against both prompt sources
# with ``re.IGNORECASE | re.DOTALL`` and must match at least once.
#
# Adding a rule to canonical: add it to this list at the same time
# you write it into both prompt sources. The contract test fires on
# any future drift.
RULE_CONTRACT: tuple[tuple[str, str], ...] = (
    (
        "architectural-fix-self-check",
        r"architectural fix.*escalation|prefer the architectural",
    ),
    (
        "architectural-fix-three-condition-check",
        (
            r"self-check.*refuse.*escalation|"
            r"all (three|3) (hold|are true)|"
            r"self-check that triggers refactor|"
            r"refuse to post the escalation"
        ),
    ),
    (
        "medium-deferral-workflow",
        r"MEDIUM-deferral workflow|MUST defer|MEDIUMs? deferred to",
    ),
    (
        "no-recursive-deferral",
        r"no recursive deferral|Rule 3 deferral is forbidden|FOLLOW-?UP MEDIUMs? from #",
    ),
    (
        "conflict-step-0",
        r"STEP 0|conflict.*stale.?base|mergeStateStatus.*DIRTY",
    ),
    (
        "live-base-ref-requery",
        r"baseRefName|actual base branch fresh|git fetch origin \"\$pr_base\"|git merge \"origin/\$pr_base\"",
    ),
    # Issue-based deferral (A1b): the daemon files a ``deferred-medium`` tracking
    # issue instead of opening a stub follow-up PR/branch. These two rules
    # replace the retired ``deferral-base-equals-main`` /
    # ``agent-prefix-on-followup-branches`` pins (which described the old
    # follow-up-branch mechanism that no longer exists) with the new
    # canonical deferral invariants.
    (
        "deferral-files-codex-fix-issue",
        r"deferred-medium.*tracking|tracking ISSUE|--label deferred-medium",
    ),
    (
        "deferral-comment-issue-form",
        r"deferred to issue #",
    ),
    (
        "user-decision-required-prefix",
        r"USER DECISION REQUIRED:",
    ),
    (
        "escalation-is-really-the-operators-choice",
        r"check that the choice is really the operator's",
    ),
    # The three questions of that check, one entry each: the opening sentence alone must not satisfy the contract.
    (
        "escalation-is-a-user-decision",
        r"genuinely a user decision, not a technical question the evidence settles",
    ),
    (
        "escalation-lists-no-applicable-code-fix",
        r"No listed option is a code-level fix \([^)]*\) you could apply yourself",
    ),
    (
        "escalation-framing-matches-the-reviewer",
        r"Your framing matches what the reviewer actually asked",
    ),
    # PR D additions — each entry pins a canonical safety rule that
    # was previously un-pinned. The marker region is the
    # source-of-truth for the codex agnostic body (PR C runtime
    # include), so accidental deletion would propagate to both
    # executors silently without these regression gates.
    #
    # Regex shape: each pattern is a SPECIFIC phrase that only appears
    # at the rule's canonical site. Avoid greedy ``.*`` with DOTALL
    # because IGNORECASE+DOTALL search would otherwise match across
    # unrelated rule sections that share common short phrases (e.g.
    # ``Agent PR Review`` appears 4× in the marker region; a regex
    # ``Agent PR Review.*drafts`` would still match after deleting
    # the no-draft rule because two unrelated occurrences span the
    # deletion site).
    (
        "two-terminal-states",
        r"one of two terminal states",
    ),
    (
        "dedicated-worktree-only",
        r"dedicated worktree, never from the repo's shared primary checkout",
    ),
    (
        "no-draft-pr",
        r"do not create a draft PR",
    ),
    (
        "fix-without-asking",
        r"Fix valid review findings and CI failures without asking",
    ),
    (
        "inherited-writer-lease-is-not-conflict",
        (
            r"inherited lease without reacquiring.*"
            r"without treating its Claude/Codex daemon holder as a conflict"
        ),
    ),
    (
        "dont-close-legacy-followup-placeholders",
        r"legacy empty drafts created under the old workflow MUST NOT be closed",
    ),
    (
        "flip-flop-detection",
        r"Watch for flip-flop patterns across review rounds\.",
    ),
    (
        "changelog-fragments-not-direct-edit",
        r"changelog\.d/<short-slug>",
    ),
    (
        "guarded-merge-wrapper",
        r"guarded-gh-pr-merge\.sh",
    ),
    (
        "ci-retry-preserves-pr-state",
        r"Never push an empty commit and never close/reopen the PR",
    ),
    (
        "genuinely-runless-head-fails-closed",
        r"genuinely runless head.*fails closed",
    ),
    (
        "wake-up-decision-tree-script",
        r"own_pr_review_state\.py",
    ),
    (
        "wake-up-decision-tree-section",
        r"Wake-up Decision Tree",
    ),
    # Anti-treadmill / merge-cadence doctrine (operator-directed
    # 2026-07: the QTP CI/agent-review management standards are the
    # hstack reference). Each entry pins one load-bearing cadence
    # rule in the marker region so a deletion propagates loudly.
    (
        "merge-at-first-full-green",
        r"Merge at FIRST full green",
    ),
    (
        "plain-behind-is-not-stale",
        r"BEHIND branch merges fine",
    ),
    (
        "one-batched-push-per-round",
        r"ONE push per round",
    ),
    (
        "pr-open-recheck-before-push",
        r"still OPEN before EVERY push",
    ),
    (
        "review-block-cancel-expectation",
        r"No workflow that hstack renders cancels them[^\n]*ci-review-block-cancel\.sh",
    ),
    (
        "exact-job-rerun-only",
        r"never `--failed`",
    ),
    (
        "no-auto-revert-of-merged-work",
        r"No auto-reverts of merged work",
    ),
)


# Rule keywords that must appear in the own-pr-ci-failed.md agnostic
# core. This is a SINGLE-SOURCE contract today (no codex CI-failed
# counterpart yet); the assertion catches accidental rule deletions
# inside the file. When a codex CI-failed counterpart lands, switch
# to the cross-executor parity shape used by RULE_CONTRACT above.
RULE_CONTRACT_CI_FAILED: tuple[tuple[str, str], ...] = (
    (
        "bucket-a-code-defect-section",
        r"###\s+Bucket A\s+[—-]\s+Code defect",
    ),
    (
        "bucket-b-stale-base-section",
        r"###\s+Bucket B\s+[—-]\s+Stale base",
    ),
    (
        "bucket-c-runner-flake-section",
        r"###\s+Bucket C\s+[—-]\s+Runner-?environmental flake",
    ),
    (
        "bucket-d-genuine-flake-section",
        r"###\s+Bucket D\s+[—-]\s+Genuine flake",
    ),
    (
        "direct-job-rerun",
        r"gh run rerun.*--job.*JOB_DATABASE_ID",
    ),
    (
        "direct-failed-jobs-rerun",
        r"gh run rerun.*--failed",
    ),
    (
        "retry-counter-cap",
        r"CLAUDE_DAEMON_CI_FAIL_MAX_RETRIES",
    ),
    (
        "user-decision-required-prefix",
        r"USER DECISION REQUIRED:",
    ),
    (
        "no-auto-skip-or-xfail",
        r"Never auto-skip\s*/\s*auto-xfail|does NOT mark tests as.*skip.*xfail",
    ),
    (
        "no-pr-event-manufacturing",
        r"Never push an empty commit and never close/reopen the PR",
    ),
    (
        "architectural-fix-reference",
        r"Architectural Fix\s*>\s*Escalation",
    ),
    (
        "known-flaky-allowlist-reference",
        r"known_flaky_tests\.txt|known-flaky test allowlist",
    ),
    (
        "billing-bypass-carve-out",
        r"Before bucket classification.*billing/spending-limit.*"
        r"run-local-quality-gate\.sh --billing-bypass.*"
        r"conflict-free.*Do NOT generalize",
    ),
)
