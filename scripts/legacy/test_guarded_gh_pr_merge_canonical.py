"""Canonical reusable fixture + scenario library for ``guarded-gh-pr-merge.sh``.

**For consumers** (QTP, KLLM, DS): instead of copy-pasting test
scenarios that get inverted every time hstack tightens the deferral
anchor policy, import the canonical scenarios here. Your local test
file shrinks to a thin wrapper that imports
:class:`GuardedMergeContractScenarios` and parametrizes any consumer-
specific extensions on top.

When canonical's policy changes (a new tightening, a carve-out, a new
attack-scenario block), the fixture changes here and ships via
``hstack sync`` together with the script change. Consumers no longer
have to manually invert scenarios — sync the new pinned hstack version,
your tests pick up the new shape automatically.

Usage in a consumer test file
=============================

.. code-block:: python

    # backend/tests/test_scripts/test_guarded_gh_pr_merge.py

    import importlib.util
    import sys
    from pathlib import Path

    _SPEC = importlib.util.spec_from_file_location(
        "_guarded_canonical",
        Path(__file__).resolve().parents[2] / "scripts" / "legacy"
            / "test_guarded_gh_pr_merge_canonical.py",
    )
    _CANONICAL = importlib.util.module_from_spec(_SPEC)
    # Register BEFORE ``exec_module`` so the @dataclass decorator's
    # internal ``_is_type`` check can find the module via
    # ``sys.modules``. Without this line, the import fails with
    # ``AttributeError: 'NoneType' object has no attribute '__dict__'``
    # on Python 3.13+ during the dataclass declarations below.
    sys.modules["_guarded_canonical"] = _CANONICAL
    _SPEC.loader.exec_module(_CANONICAL)

    # Inherit every canonical scenario as parametrized tests.
    TestGuardedMergeCanonical = _CANONICAL.GuardedMergeContractScenarios.bind(
        env_var_prefix="QTP",
        script_path=Path(__file__).resolve().parents[2] / "scripts"
            / "guarded-gh-pr-merge.sh",
    )

    # Add consumer-specific scenarios as additional test methods on the
    # consumer's own test class. They run alongside the canonical set.

This file deliberately lives under ``templates/scripts/legacy/`` so
consumers can sync it like any other canonical file: it appears in
their ``scripts/legacy/test_guarded_gh_pr_merge_canonical.py`` after
``hstack sync``. No special build step is needed.

Why ``legacy/`` rather than e.g. ``tests/``? Consumers that don't
adopt the fixture can simply not import it; the file is dormant.
Putting it under ``tests/`` would force every consumer's pytest to
discover and run it, breaking consumers that haven't adopted yet.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

_CANONICAL_SHELL_TIMEOUT_SECONDS = float(
    os.environ.get("HSTACK_TEST_SHELL_TIMEOUT_SECONDS", "120")
)


@dataclass(frozen=True)
class GuardedMergeFixture:
    """Per-consumer parameters for the canonical fixture.

    Attributes:
        env_var_prefix: The consumer's ``repo.env_var_prefix`` from
            ``.hstack.yaml``. Used to derive the
            ``<PREFIX>_GUARDED_PR_MERGE`` env var the script sets and
            the ``<PREFIX>_REQUIRED_PR_CHECKS`` env var the gate
            reads. Tests use ``DEMO`` here when run from canonical;
            consumers override.
        script_path: Path to the consumer's
            ``scripts/guarded-gh-pr-merge.sh``. Defaults to the
            canonical ``templates/scripts/...`` copy when run from
            inside the hstack repo; consumers override to their own
            synced copy.
    """

    env_var_prefix: str
    script_path: Path


def _seed_advisory_base_ref(repo: Path, branch: str = "main") -> None:
    """Give ``repo`` an ``origin/<branch>`` ref whose ``.hstack.yaml`` marks
    MEDIUM findings advisory (``review.medium_blocks_merge: false``), matching
    real CI where the base branch is fetched.

    ``guarded-gh-pr-merge.sh``'s ``resolve_medium_blocks_merge`` reads the base
    branch config via ``git show origin/<branch>:.hstack.yaml`` — never the PR
    working tree (hstack#1331) — and, hardened in #1351/#1357, refuses LOUD when
    an existing base ref is unreadable rather than silently disabling an
    opted-in gate. A fixture repo with only a working-tree ``.hstack.yaml`` and
    no ``origin/<branch>`` therefore trips that ``base-ref-unreadable`` refusal
    before the scenario behaviour runs; this ref supplies the base config.

    The base commit is built with git plumbing so the caller's working tree and
    index are never touched — the gate reads the committed blob, independent of
    whatever ``.hstack.yaml`` the fixture wrote for ``resolve_env_var_prefix``.
    """

    def _git(*args: str, stdin: str | None = None) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
            input=stdin,
        ).stdout

    if not (repo / ".git").exists():
        _git("init", "-q")
    blob = _git(
        "hash-object", "-w", "--stdin",
        # #4230 defaults the rule on; these scenarios exercise the legacy gate.
        stdin="fast_platform: false\nreview:\n  medium_blocks_merge: false\n",
    ).strip()
    tree = _git("mktree", stdin=f"100644 blob {blob}\t.hstack.yaml\n").strip()
    commit = _git(
        "-c", "user.name=hstack-tests",
        "-c", "user.email=hstack-tests@example.com",
        "commit-tree", tree,
        "-m", "test base ref: advisory review.medium_blocks_merge",
    ).strip()
    _git("update-ref", f"refs/remotes/origin/{branch}", commit)


def seed_finding_aware_merge_guard_repo(
    tmp_path: Path,
    fixture: GuardedMergeFixture,
    *,
    comments_json: str,
    comments_pages_json: str | None = None,
    head_oid: str = "abc123",
    labels: tuple[str, ...] = (),
) -> tuple[Path, dict[str, str]]:
    """Provision a fake repo + ``gh`` stub for guarded-merge tests.

    The PR's check rollup says everything passes — so the only
    blocking signal is what the agent-review comment in
    ``comments_json`` says.

    ``labels`` sets the PR's labels in the ``gh pr view`` JSON. The gate's
    HIGH-ultramerge deferral path (hstack#1301: the only surviving
    finding-deferral path — MEDIUM is advisory) is gated on the PR carrying
    the ``ultramerge`` label, so HIGH-deferral scenarios pass
    ``labels=("ultramerge",)``.
    """
    repo = tmp_path / "repo"
    stub_dir = tmp_path / "bin"
    log_path = tmp_path / "gh.log"
    repo.mkdir()
    stub_dir.mkdir()
    (repo / ".hstack.yaml").write_text(
        f"repo:\n  slug: demo\n  env_var_prefix: {fixture.env_var_prefix}\n",
        encoding="utf-8",
    )
    # origin/main base ref carrying advisory review.medium_blocks_merge so the
    # gate reaches the scenario behaviour instead of refusing at the #1351
    # base-ref-unreadable check (real CI fetches the base branch). The
    # working-tree .hstack.yaml above is left untouched.
    _seed_advisory_base_ref(repo)
    (stub_dir / "gh").write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "printf '%s\\n' \"$*\" >> \"$FAKE_GH_LOG\"\n"
        "if [[ \"$1 $2\" == 'repo view' ]]; then\n"
        "  printf '%s\\n' 'consumer/repo'\n"
        # Post-merge re-read (hstack#3119): the branch head is still the merged head, so nothing was lost.
        "elif [[ \"$1\" == 'api' && \"$2\" == *'/git/ref/heads/'* ]]; then\n"
        f"  printf '%s\\n' '{head_oid}'\n"
        # hstack#1766 merged-state read-back. Reached ONLY after the script
        # called ``gh pr merge``; every refusing gate returns before it.
        "elif [[ \"$1 $2\" == 'pr view' && \" $* \" == *' --json state,mergedAt '* ]]; then\n"
        "  printf '%s\\n' '{\"state\":\"MERGED\",\"mergedAt\":\"2026-09-16T12:00:00Z\"}'\n"
        "elif [[ \"$1 $2\" == 'pr view' ]]; then\n"
        "  if [[ \" $* \" == *' --repo '* && \" $* \" == *' --json state,isDraft,baseRefName '* ]]; then\n"
        "    if [[ -n \"${FAKE_GH_DEFERRAL_STDERR:-}\" ]]; then\n"
        "      printf '%s\\n' \"$FAKE_GH_DEFERRAL_STDERR\" >&2\n"
        "    fi\n"
        "    if [[ \"${FAKE_GH_DEFERRAL_RC:-0}\" != '0' ]]; then\n"
        "      exit \"$FAKE_GH_DEFERRAL_RC\"\n"
        "    fi\n"
        "    printf '{\"state\":\"%s\",\"isDraft\":%s,\"baseRefName\":\"%s\"}\\n' "
        "\"${FAKE_GH_DEFERRAL_STATE:-OPEN}\" "
        "\"${FAKE_GH_DEFERRAL_IS_DRAFT:-false}\" "
        "\"${FAKE_GH_DEFERRAL_BASE:-main}\"\n"
        "  elif [[ \" $* \" == *' --repo '* && \" $* \" == *' --json state,isDraft '* ]]; then\n"
        "    if [[ -n \"${FAKE_GH_DEFERRAL_STDERR:-}\" ]]; then\n"
        "      printf '%s\\n' \"$FAKE_GH_DEFERRAL_STDERR\" >&2\n"
        "    fi\n"
        "    if [[ \"${FAKE_GH_DEFERRAL_RC:-0}\" != '0' ]]; then\n"
        "      exit \"$FAKE_GH_DEFERRAL_RC\"\n"
        "    fi\n"
        "    printf '{\"state\":\"%s\",\"isDraft\":%s}\\n' "
        "\"${FAKE_GH_DEFERRAL_STATE:-OPEN}\" "
        "\"${FAKE_GH_DEFERRAL_IS_DRAFT:-false}\"\n"
        "  elif [[ \" $* \" == *' --repo '* && \" $* \" == *' --json state '* ]]; then\n"
        "    if [[ -n \"${FAKE_GH_DEFERRAL_STDERR:-}\" ]]; then\n"
        "      printf '%s\\n' \"$FAKE_GH_DEFERRAL_STDERR\" >&2\n"
        "    fi\n"
        "    if [[ \"${FAKE_GH_DEFERRAL_RC:-0}\" != '0' ]]; then\n"
        "      exit \"$FAKE_GH_DEFERRAL_RC\"\n"
        "    fi\n"
        "    printf '%s\\n' \"${FAKE_GH_DEFERRAL_STATE:-OPEN}\"\n"
        "  else\n"
        "    printf '%s\\n' \"$FAKE_GH_PR_JSON\"\n"
        "  fi\n"
        # The disposition-clearance gate decides whether a PR is an
        # issue-disposition PR from its CHANGED FILES, and refuses when that list
        # is undecidable (hstack#1533). It reads the list from the ``files`` field
        # of the gate's own ``gh pr view --json ...`` payload and pages this REST
        # endpoint only when that field is absent, empty, or capped at the
        # 100-entry ``gh pr view`` limit -- which is the case for a fixture PR
        # payload that carries no ``files``. Answering with an ordinary source
        # path keeps these scenarios ordinary (non-disposition) PRs; a consumer
        # exercising a disposition scenario sets FAKE_GH_PR_FILES.
        "elif [[ \"$1 $2\" == 'api --paginate' && \"${3:-}\" == repos/*/pulls/*/files ]]; then\n"
        "  printf '%s\\n' ${FAKE_GH_PR_FILES:-src/example.py}\n"
        "elif [[ \"$1 $2 $3\" == 'api --paginate --slurp' && \"${4:-}\" == repos/*/issues/*/comments* ]]; then\n"
        "  if [[ -n \"${FAKE_GH_COMMENTS_STDERR:-}\" ]]; then\n"
        "    printf '%s\\n' \"$FAKE_GH_COMMENTS_STDERR\" >&2\n"
        "  fi\n"
        "  if [[ \"${FAKE_GH_COMMENTS_RC:-0}\" != '0' ]]; then\n"
        "    exit \"$FAKE_GH_COMMENTS_RC\"\n"
        "  fi\n"
        "  printf '%s\\n' \"${FAKE_GH_COMMENTS_PAGES_JSON:-[[]]}\"\n"
        "elif [[ \"$1 $2 $3\" == 'api --paginate --slurp' && \"${4:-}\" == repos/*/pulls/*/comments* ]]; then\n"
        "  printf '%s\\n' '[[]]'\n"
        "elif [[ \"$1 $2 $3\" == 'api --paginate --slurp' && \"${4:-}\" == repos/*/pulls/*/reviews* ]]; then\n"
        "  if [[ -n \"${FAKE_GH_REVIEWS_STDERR:-}\" ]]; then\n"
        "    printf '%s\\n' \"$FAKE_GH_REVIEWS_STDERR\" >&2\n"
        "  fi\n"
        "  if [[ \"${FAKE_GH_REVIEWS_RC:-0}\" != '0' ]]; then\n"
        "    exit \"$FAKE_GH_REVIEWS_RC\"\n"
        "  fi\n"
        "  printf '%s\\n' \"${FAKE_GH_REVIEWS_PAGES_JSON:-[[]]}\"\n"
        "elif [[ \"$1 $2\" == 'api graphql' ]]; then\n"
        "  printf '%s\\n' \"$FAKE_GH_THREADS_JSON\"\n"
        "elif [[ \"$1 $2\" == 'pr merge' ]]; then\n"
        "  printf 'merge env=%s args=%s\\n' "
        f"\"${{{fixture.env_var_prefix}_GUARDED_PR_MERGE:-}}\" \"$*\" >> \"$FAKE_GH_LOG\"\n"
        # operator-signoff option-A backstop renders any construct-bearing surface
        # (e.g. an agent-review comment's backticks); echo the payload so the
        # scanner sees the real text and never masks a claim (hstack#1483).
        "elif [[ \"$1 $2\" == 'api /markdown' ]]; then\n"
        "  printf '<p>%s</p>' \"$(cat)\"\n"
        "else\n"
        "  echo \"unexpected gh invocation: $*\" >&2\n"
        "  exit 1\n"
        "fi\n",
        encoding="utf-8",
    )
    (stub_dir / "gh").chmod(0o755)

    def add_agent_review_user(comments_payload: object) -> object:
        if not isinstance(comments_payload, list):
            return comments_payload
        for comment in comments_payload:
            if isinstance(comment, list):
                add_agent_review_user(comment)
                continue
            if not isinstance(comment, dict):
                continue
            if str(comment.get("body") or "").lstrip().startswith("## Agent Review"):
                comment.setdefault("user", {"login": "github-actions[bot]"})
        return comments_payload

    comments_payload = add_agent_review_user(json.loads(comments_json))
    comments_json = json.dumps(comments_payload)
    if comments_pages_json is None:
        comments_pages_json = f"[{comments_json}]"
    else:
        try:
            comments_pages_json = json.dumps(
                add_agent_review_user(json.loads(comments_pages_json))
            )
        except json.JSONDecodeError:
            pass

    pr_json = json.dumps(
        {
            "number": 12,
            "state": "OPEN",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviewDecision": "",
            "headRefOid": head_oid,
            "headRefName": "feature/canonical",
            "headRepository": {"name": "repo"},
            "headRepositoryOwner": {"login": "consumer"},
            "baseRefName": "main",
            "closingIssuesReferences": [],
            "title": "feat: a stub PR",
            "baseRefOid": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "labels": [{"name": name} for name in labels],
            "url": "https://github.com/consumer/repo/pull/12",
            "statusCheckRollup": [
                {
                    "__typename": "CheckRun",
                    "name": "lint + typecheck + tests",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                },
                {
                    # Test-aggregate row required by the hstack#1182
                    # tests-green gate (default presence names are
                    # "ci" / "CI gate"): the canonical scenarios gate on
                    # review-comment CONTENT, so the rollup must say the
                    # test lanes genuinely ran and passed.
                    "__typename": "CheckRun",
                    "name": "ci",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                },
                {
                    "__typename": "CheckRun",
                    "name": "Agent PR Review",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    # Real GitHub CheckRuns always carry attempt timestamps. The
                    # lone-attempt comment-binding gate (hstack#1395/#1391) needs
                    # the selected review row's ``startedAt`` to prove a same-SHA
                    # verdict comment belongs to this attempt; every scenario's
                    # comments are created from 10:00 onward, after this start,
                    # so they bind.
                    "startedAt": "2026-04-26T09:00:00Z",
                    "completedAt": "2026-04-26T09:30:00Z",
                },
            ],
        }
    )
    threads_json = json.dumps(
        [
            {
                "data": {
                    "repository": {
                        "pullRequest": {"reviewThreads": {"nodes": []}}
                    }
                }
            }
        ]
    )
    env = {
        **os.environ,
        "PATH": f"{stub_dir}:/usr/bin:/bin",
        "FAKE_GH_LOG": str(log_path),
        "FAKE_GH_PR_JSON": pr_json,
        "FAKE_GH_THREADS_JSON": threads_json,
        "FAKE_GH_COMMENTS_JSON": comments_json,
        "FAKE_GH_COMMENTS_PAGES_JSON": comments_pages_json,
        f"{fixture.env_var_prefix}_REQUIRED_PR_CHECKS": "lint + typecheck + tests,Agent PR Review",
    }
    return fixture.script_path, env


# ---------------------------------------------------------------------------
# Canonical scenario library
#
# Each scenario is a (name, comments-json, expected-rc, deferral-state)
# tuple. ``expected_rc`` of 0 means "merge proceeds"; non-zero means
# "merge gate refuses". Consumers parametrize once via
# ``GuardedMergeContractScenarios.bind(...)``; new policy changes in
# canonical update this list and consumers pick them up at sync time.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Scenario:
    name: str
    comments_json: str
    expected_rc: int
    deferral_state: str = "OPEN"
    description: str = ""
    # PR labels for the ``gh pr view`` JSON. HIGH-ultramerge deferral
    # scenarios need ``("ultramerge",)`` — that label gates the only
    # surviving finding-deferral path (hstack#1301: MEDIUM is advisory).
    labels: tuple[str, ...] = ()


def _scenario_pass_with_deferral_crosslink() -> _Scenario:
    body = (
        "## Agent Review — FAIL\n"
        "**SHA:** `abc123`\n"
        "**Verdict:** FAIL — findings=1\n\n"
        "### DESIGN_CONFLICT (0)\n_None._\n\n"
        "### HIGH (0)\n_None._\n\n"
        "### MEDIUM (1)\n- [docs/foo.md] cosmetic.\n"
    )
    comments = json.dumps(
        [
            {"body": body, "created_at": "2026-04-26T11:58:00Z"},
            {"body": "MEDIUMs deferred to #77\nfollow-up.\n",
             "created_at": "2026-04-26T11:59:00Z"},
        ]
    )
    return _Scenario(
        name="medium_with_deferral_crosslink_passes",
        comments_json=comments,
        expected_rc=0,
        deferral_state="OPEN",
        description="hstack#282 base case: MEDIUM-only verdict + valid Rule 3 cross-link merges.",
    )


def _scenario_unedited_duplicate_rerun_passes() -> _Scenario:
    """hstack#461 carve-out (re-asserted by hstack#513).

    Two identical agent-review comments at different ``created_at``
    (no edits anywhere). A deferral posted between them must still
    satisfy the gate — anchor at ``min(created_at)``.
    """
    body = (
        "## Agent Review — FAIL\n"
        "**SHA:** `abc123`\n"
        "**Verdict:** FAIL — findings=1\n\n"
        "### DESIGN_CONFLICT (0)\n_None._\n\n"
        "### HIGH (0)\n_None._\n\n"
        "### MEDIUM (1)\n- [docs/foo.md] X.\n"
    )
    comments = json.dumps(
        [
            {"body": body, "created_at": "2026-04-26T10:00:00Z"},
            {"body": "MEDIUMs deferred to #77\nfollow-up.\n",
             "created_at": "2026-04-26T10:30:00Z"},
            {"body": body, "created_at": "2026-04-26T11:00:00Z"},
        ]
    )
    return _Scenario(
        name="unedited_duplicate_rerun_carveout_passes",
        comments_json=comments,
        expected_rc=0,
        deferral_state="OPEN",
        description=(
            "hstack#461 carve-out: identical reviews at different "
            "timestamps with no edits — anchor at min(created_at) so "
            "the 10:30 deferral still satisfies the 11:00 rerun."
        ),
    )


def _scenario_post_deferral_edit_rejects() -> _Scenario:
    """hstack#481 attack scenario, repointed to the surviving
    HIGH-ultramerge deferral path (hstack#1301 removed the MEDIUM
    deferral path — MEDIUM is advisory and never gates, so this anchor
    mechanic now only matters for HIGH ultramerge deferrals).

    Review A at 10:00 (HIGH set X), ultramerge deferral at 10:30, review
    B at 11:00 (same HIGH), review A is EDITED at 12:00. Anchor must be
    ``max(effective_at)`` = 12:00 across all matching reviews; the 10:30
    deferral predates it and is rejected, so the HIGH still blocks.
    """
    body = (
        "## Agent Review — FAIL\n"
        "**SHA:** `abc123`\n"
        "**Verdict:** FAIL — findings=1\n\n"
        "### DESIGN_CONFLICT (0)\n_None._\n\n"
        "### HIGH (1)\n- [src/foo.py] deferrable high finding.\n\n"
        "### MEDIUM (0)\n_None._\n\n"
        "### LOW (0)\n_None._\n"
    )
    comments = json.dumps(
        [
            {
                "body": body,
                "created_at": "2026-04-26T10:00:00Z",
                "updated_at": "2026-04-26T12:00:00Z",
            },
            {
                "body": (
                    "HIGHs deferred (ultramerge) to #77\n\n"
                    "Deferred finding for `abc123`.\n"
                ),
                "created_at": "2026-04-26T10:30:00Z",
            },
            {
                "body": body,
                "created_at": "2026-04-26T11:00:00Z",
            },
        ]
    )
    return _Scenario(
        name="post_deferral_edit_rejects",
        comments_json=comments,
        expected_rc=1,
        deferral_state="OPEN",
        labels=("ultramerge",),
        description=(
            "hstack#481 (HIGH-ultramerge path): a post-deferral edit on a "
            "matching review must force a fresh deferral. Anchor at "
            "max(effective_at) rejects the stale 10:30 cross-link, so the "
            "HIGH blocks."
        ),
    )


def _scenario_closed_deferral_target_rejects() -> _Scenario:
    """A CLOSED (abandoned) deferral target no longer satisfies the gate,
    repointed to the surviving HIGH-ultramerge deferral path (hstack#1301
    removed the MEDIUM deferral path). Only OPEN or MERGED counts; a CLOSED
    follow-up means the deferred HIGH never landed, so the gate refuses.
    """
    body = (
        "## Agent Review — FAIL\n"
        "**SHA:** `abc123`\n"
        "**Verdict:** FAIL — findings=1\n\n"
        "### DESIGN_CONFLICT (0)\n_None._\n\n"
        "### HIGH (1)\n- [src/foo.py] deferrable high finding.\n\n"
        "### MEDIUM (0)\n_None._\n\n"
        "### LOW (0)\n_None._\n"
    )
    comments = json.dumps(
        [
            {"body": body, "created_at": "2026-04-26T11:58:00Z"},
            {"body": ("HIGHs deferred (ultramerge) to #77\n\n"
                      "Deferred finding for `abc123`.\n"),
             "created_at": "2026-04-26T11:59:00Z"},
        ]
    )
    return _Scenario(
        name="closed_deferral_target_rejects",
        comments_json=comments,
        expected_rc=1,
        deferral_state="CLOSED",
        labels=("ultramerge",),
        description="Cross-link to a closed/merged follow-up no longer satisfies the gate.",
    )


def _scenario_high_finding_rejects() -> _Scenario:
    body = (
        "## Agent Review — FAIL\n"
        "**SHA:** `abc123`\n"
        "**Verdict:** FAIL — findings=1\n\n"
        "### DESIGN_CONFLICT (0)\n_None._\n\n"
        "### HIGH (1)\n- [src/foo.py:42] real bug.\n\n"
        "### MEDIUM (0)\n_None._\n"
    )
    comments = json.dumps(
        [{"body": body, "created_at": "2026-04-26T12:00:00Z"}]
    )
    return _Scenario(
        name="high_finding_rejects",
        comments_json=comments,
        expected_rc=1,
        description="HIGH > 0 always rejects — no Rule 3 deferral path for HIGHs.",
    )


def _scenario_design_conflict_rejects() -> _Scenario:
    body = (
        "## Agent Review — FAIL (DESIGN_CONFLICT)\n"
        "**SHA:** `abc123`\n"
        "**Verdict:** FAIL — findings=1\n\n"
        "### DESIGN_CONFLICT (1)\n- [src/foo.py] description "
        "vs implementation contradiction.\n\n"
        "### HIGH (0)\n_None._\n\n"
        "### MEDIUM (0)\n_None._\n"
    )
    comments = json.dumps(
        [{"body": body, "created_at": "2026-04-26T12:00:00Z"}]
    )
    return _Scenario(
        name="design_conflict_rejects",
        comments_json=comments,
        expected_rc=1,
        description="DESIGN_CONFLICT auto-escalates per CLAUDE.md; gate refuses.",
    )


def _scenario_green_review_row_without_verdict_rejects() -> _Scenario:
    # hstack#4158 (QuantTradingPoule#18925): the rollup's Agent PR Review row
    # is COMPLETED/SUCCESS, but no PASS or FAIL verdict comment exists for the
    # head. A green row alone is not a review, so the gate refuses (hstack#4173:
    # every other scenario ships a parsed verdict, so none of them covers this).
    comments = json.dumps(
        [{"body": "A comment that is not a review.", "created_at": "2026-04-26T12:00:00Z"}]
    )
    return _Scenario(
        name="green_review_row_without_verdict_rejects",
        comments_json=comments,
        expected_rc=1,
        description="A green review row with no PASS/FAIL verdict comment for the head never merges (hstack#4158).",
    )


def _scenario_infrastructure_verdict_rejects() -> _Scenario:
    # hstack#4158: the only review comment for the head says the review did
    # not run (the reviewer cost gate refused every reviewer). That is no
    # verdict, even beside a green review row, so the gate refuses it.
    body = (
        "## Agent Review — INFRASTRUCTURE\n"
        "**SHA:** `abc123`\n"
        "**Run:** https://github.com/consumer/repo/actions/runs/1/job/2 (attempt 1)\n\n"
        "The review cost gate refused every reviewer.\n"
    )
    comments = json.dumps(
        [{"body": body, "created_at": "2026-04-26T12:00:00Z"}]
    )
    return _Scenario(
        name="infrastructure_verdict_rejects",
        comments_json=comments,
        expected_rc=1,
        description="An INFRASTRUCTURE review comment is no verdict; the gate refuses (hstack#4158).",
    )


CANONICAL_SCENARIOS: tuple[_Scenario, ...] = (
    _scenario_pass_with_deferral_crosslink(),
    _scenario_unedited_duplicate_rerun_passes(),
    _scenario_post_deferral_edit_rejects(),
    _scenario_closed_deferral_target_rejects(),
    _scenario_high_finding_rejects(),
    _scenario_design_conflict_rejects(),
    _scenario_green_review_row_without_verdict_rejects(),
    _scenario_infrastructure_verdict_rejects(),
)


class GuardedMergeContractScenarios:
    """Class factory for parametrized canonical scenarios.

    Consumer test files call ``GuardedMergeContractScenarios.bind(...)``
    and assign the resulting class to a ``Test*`` name; pytest discovers
    each canonical scenario as ``Test*::test_canonical_scenario[<name>]``.
    """

    @staticmethod
    def bind(
        *,
        env_var_prefix: str,
        script_path: Path,
    ) -> type:
        """Return a pytest test class bound to this consumer's prefix
        and script path.
        """
        fixture = GuardedMergeFixture(
            env_var_prefix=env_var_prefix,
            script_path=script_path,
        )

        @pytest.mark.parametrize(
            "scenario",
            CANONICAL_SCENARIOS,
            ids=[s.name for s in CANONICAL_SCENARIOS],
        )
        def test_canonical_scenario(self, tmp_path: Path, scenario: _Scenario) -> None:  # noqa: ARG001
            script_path, env = seed_finding_aware_merge_guard_repo(
                tmp_path,
                fixture,
                comments_json=scenario.comments_json,
                labels=scenario.labels,
            )
            env["FAKE_GH_DEFERRAL_STATE"] = scenario.deferral_state
            result = subprocess.run(
                ["bash", str(script_path), "12", "--squash"],
                cwd=Path(env["FAKE_GH_LOG"]).parent / "repo",
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=_CANONICAL_SHELL_TIMEOUT_SECONDS,
            )
            assert result.returncode == scenario.expected_rc, (
                f"scenario {scenario.name!r} expected rc={scenario.expected_rc}, "
                f"got {result.returncode}: {scenario.description}\n"
                f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
            )
            log_content = Path(env["FAKE_GH_LOG"]).read_text(encoding="utf-8")
            if scenario.expected_rc == 0:
                assert "merge env=" in log_content, (
                    f"scenario {scenario.name!r}: merge guard must invoke "
                    f"'gh pr merge' for pass scenarios; gh log={log_content!r}"
                )
            else:
                assert "merge env=" not in log_content, (
                    f"scenario {scenario.name!r}: merge guard must NOT invoke "
                    f"'gh pr merge' for reject scenarios; gh log={log_content!r}"
                )

        return type(
            f"_GuardedMergeCanonical_{env_var_prefix}",
            (),
            {"test_canonical_scenario": test_canonical_scenario},
        )


# ---------------------------------------------------------------------------
# Canonical .safety-hooks/bin/gh mutation WRAPPER contract (hstack#1059)
#
# The wrapper (rendered from templates/safety-hooks/bin/gh.j2 per consumer
# prefix) blocks direct PR merges and PR close/reopen mutations regardless of
# how the shell reached them. Its
# exact block-message TEXT is canonical and changes over time, so consumers
# that hand-rolled local copies asserting the literal text kept breaking on
# every canonical tweak (hstack 0.11.15 / 0.11.16 / 0.11.33). Bind these
# canonical scenarios instead: they assert BEHAVIOUR (the merge is blocked
# rc!=0 with the real gh never reached; un-arm / guarded / escape-hatch /
# non-merge invocations pass through), never the message — so a wording change
# upstream never breaks a downstream test, and consumers stop maintaining a
# local copy.
# ---------------------------------------------------------------------------


def seed_gh_wrapper_stub(
    tmp_path: Path, *, alias_list: str = "", alias_list_fails: bool = False
) -> tuple[Path, dict[str, str]]:
    """Provision a fake real-``gh`` on PATH for ``.safety-hooks/bin/gh`` tests.

    Returns ``(real_gh_log, env)``. The fake logs every NON-``alias list``
    invocation to ``real_gh_log`` and exits 0, so a test detects PASS-THROUGH
    (log non-empty = the wrapper reached the real gh) vs BLOCK (log absent/empty
    = the wrapper refused before exec). ``alias list`` is served (configurable)
    WITHOUT logging — the wrapper calls it to resolve aliases and that is not a
    pass-through.

    ``alias_list_fails`` makes the fake exit NON-ZERO on ``gh alias list`` so a
    test can exercise the wrapper's fail-closed branch: a failed enumeration
    means the wrapper cannot prove the invocation is not a merge alias, so it
    must BLOCK rather than fall through (hstack#1062 review MEDIUM — the prior
    cases all used safe-listed ``pr``, never reaching alias enumeration).

    The generic guarded/escape env vars are cleared so the base case is a real
    block; ``bind`` clears the per-prefix ones too.
    """
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    log_path = tmp_path / "real-gh.log"
    alias_file = tmp_path / "aliases.txt"
    alias_file.write_text(alias_list, encoding="utf-8")
    if alias_list_fails:
        alias_branch = (
            '  echo "fake real-gh: simulated gh-alias-list enumeration failure" >&2\n'
            "  exit 7\n"
        )
    else:
        # #1061 review MEDIUM: fail loud on an unreadable alias fixture instead
        # of swallowing the error into an empty alias list (which would mask a
        # broken stub as "no aliases configured").
        alias_branch = (
            f'  cat {alias_file} || {{ echo "fake real-gh: cannot read alias fixture {alias_file}" >&2; exit 90; }}\n'
            "  exit 0\n"
        )
    fake_gh = stub_dir / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "alias" ] && [ "${2:-}" = "list" ]; then\n'
        + alias_branch
        + "fi\n"
        f"printf '%s\\n' \"$*\" >> {log_path}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{stub_dir}:/usr/bin:/bin"}
    for var in ("HSTACK_ALLOW_DANGEROUS", "HSTACK_GUARDED_PR_MERGE", "GUARDED_PR_MERGE"):
        env.pop(var, None)
    return log_path, env


@dataclass
class _WrapperCase:
    name: str
    args: tuple[str, ...]
    blocked: bool
    extra_env: dict[str, str]
    description: str = ""
    # Seed the fake real-gh's ``gh alias list`` output (``<name>: <expansion>``
    # lines, gh's format) to exercise the wrapper's alias-enumeration path.
    alias_list: str = ""
    # Make the fake's ``gh alias list`` exit non-zero, to exercise fail-closed.
    alias_list_fails: bool = False


def gh_wrapper_cases(env_var_prefix: str) -> tuple[_WrapperCase, ...]:
    """Canonical wrapper-contract cases, parametrized by the consumer prefix."""
    guarded = f"{env_var_prefix}_GUARDED_PR_MERGE"
    dangerous = f"{env_var_prefix}_ALLOW_DANGEROUS"
    return (
        _WrapperCase("blocks_bare_merge", ("pr", "merge"), True, {},
                     "bare direct merge (current branch's PR)"),
        _WrapperCase("blocks_merge_pr", ("pr", "merge", "13"), True, {},
                     "direct merge of a numbered PR"),
        _WrapperCase("blocks_admin_merge", ("pr", "merge", "13", "--admin"), True, {},
                     "--admin bypass attempt"),
        _WrapperCase("blocks_squash_merge", ("pr", "merge", "13", "--squash", "--delete-branch"),
                     True, {}, "--squash"),
        _WrapperCase("blocks_arming_auto", ("pr", "merge", "13", "--auto"), True, {},
                     "arming server-side auto-merge"),
        # OPERATOR RULING 2026-09-11: closing is ALLOWED; only reopen is
        # refused. A close manufactures no CI event -- the close -> REOPEN
        # cycle is what does, and that is still blocked below.
        _WrapperCase("allows_pr_close", ("pr", "close", "13"), False, {},
                     "closing a PR is allowed; it manufactures no CI event"),
        _WrapperCase("blocks_pr_reopen", ("pr", "reopen", "13"), True, {},
                     "reopening a PR to manufacture a CI event"),
        _WrapperCase("allows_issue_close", ("issue", "close", "13"), False, {},
                     "closing an issue is allowed (ruling 2026-09-11)"),
        _WrapperCase(
            "allows_rest_state_patch",
            ("api", "--method", "PATCH", "repos/o/r/pulls/13", "-f", "state=closed"),
            False,
            {},
            "REST state=closed is equivalent to the now-allowed gh pr close",
        ),
        _WrapperCase(
            "blocks_rest_issue_state_patch",
            ("api", "--method=PATCH", "/repos/o/r/issues/13", "-F", "state=open"),
            True,
            {},
            "REST issues endpoint can reopen a PR number",
        ),
        _WrapperCase(
            "blocks_rest_equals_method_glued_field",
            ("api", "-X=PATCH", "repos/o/r/pulls/13", "-fstate=open"),
            True,
            {},
            "valid equals-method and glued-field spellings cannot bypass the guard",
        ),
        _WrapperCase(
            "blocks_root_hostname_state_patch",
            (
                "--hostname", "github.com", "api", "repos/o/r/pulls/13",
                "-X", "PATCH", "-f", "state=open",
            ),
            True,
            {},
            "separate gh-global values cannot shift the command classifier",
        ),
        _WrapperCase(
            "blocks_typed_state_from_stdin",
            ("api", "repos/o/r/pulls/13", "-X", "PATCH", "-F", "state=@-"),
            True,
            {},
            "typed state fields loaded from stdin fail closed",
        ),
        _WrapperCase(
            "allows_raw_state_at_literal",
            ("api", "repos/o/r/pulls/13", "-X", "PATCH", "-f", "state=@-"),
            False,
            {},
            "raw fields keep @- literal and do not inherit typed-field opacity",
        ),
        _WrapperCase(
            "blocks_opaque_graphql_input",
            ("api", "/graphql", "--input", "payload.json"),
            True,
            {},
            "an opaque GraphQL payload cannot be proven free of PR-state mutation",
        ),
        _WrapperCase(
            "blocks_opaque_full_url_graphql_input",
            ("api", "https://api.github.com/graphql?operation=retry", "--input", "payload.json"),
            True,
            {},
            "full-URL GraphQL endpoints cannot bypass opaque-input protection",
        ),
        _WrapperCase(
            "blocks_opaque_graphql_field_file",
            ("api", "graphql", "-F", "query=@payload.graphql"),
            True,
            {},
            "file-backed GraphQL query fields fail closed",
        ),
        _WrapperCase("allows_disable_auto", ("pr", "merge", "13", "--disable-auto"), False, {},
                     "un-arm auto-merge passes through"),
        _WrapperCase("allows_non_merge_subcommand", ("pr", "view", "13"), False, {},
                     "non-merge gh subcommand passes through"),
        _WrapperCase("allows_guarded_path", ("pr", "merge", "13", "--squash"), False, {guarded: "1"},
                     "guarded-gh-pr-merge.sh path passes through"),
        _WrapperCase("guarded_path_still_blocks_reopen", ("pr", "reopen", "13"), True, {guarded: "1"},
                     "the merge-only marker never exempts PR-state mutation"),
        _WrapperCase("allows_operator_escape", ("pr", "merge", "13"), False, {dangerous: "1"},
                     "operator escape hatch passes through"),
        # hstack#1062 review MEDIUM: the cases above all use safe-listed ``pr``,
        # so the wrapper never reaches alias enumeration. These three exercise
        # it — an UNKNOWN first token (``co``/``m``/``st``) is the only path
        # that triggers ``gh alias list``.
        _WrapperCase(
            "blocks_when_alias_enum_fails", ("co", "13"), True, {},
            "fail closed: 'gh alias list' errored, so the wrapper cannot prove "
            "the invocation is not a merge alias",
            alias_list_fails=True,
        ),
        _WrapperCase(
            "blocks_alias_expanding_to_merge", ("m", "13"), True, {},
            "an alias that expands to 'pr merge' is blocked like a direct merge",
            alias_list="m: pr merge\n",
        ),
        _WrapperCase(
            "blocks_parameterized_alias_reopen", ("pc", "reopen"), True, {},
            "regular alias placeholders are substituted before classification",
            alias_list="pc: pr $1 13\n",
        ),
        _WrapperCase(
            "blocks_multiword_alias_reopen", ("pr", "again", "13"), True, {},
            "a custom alias nested below the pr command group is still vetted",
            alias_list="pr again: pr reopen\n",
        ),
        _WrapperCase(
            "blocks_deep_alias_reopen",
            ("repo", "autolink", "again", "13"),
            True,
            {},
            "alias lookup uses the longest command prefix without a depth cap",
            alias_list="repo autolink again: pr reopen\n",
        ),
        _WrapperCase(
            "blocks_yaml_value_google_shlex_reopen", ("pc", "reopen"), True, {},
            "YAML decoding and gh-compatible comment lexing preserve the guard",
            alias_list="pc: 'pr # comment'\n",
        ),
        _WrapperCase(
            "blocks_recursive_alias_reopen", ("x", "13"), True, {},
            "regular alias chains are resolved before lifecycle classification",
            alias_list="pc: pr reopen\nx: pc\n",
        ),
        _WrapperCase(
            "allows_benign_alias", ("st",), False, {},
            "an alias that expands to a non-merge command passes through",
            alias_list="st: status\n",
        ),
        _WrapperCase(
            "allows_benign_parameterized_alias", ("pv", "view"), False, {},
            "parameterized aliases remain usable when their expansion is safe",
            alias_list="pv: pr $1 13\n",
        ),
    )


class GhWrapperContractScenarios:
    """Class factory for the canonical ``.safety-hooks/bin/gh`` wrapper contract.

    Consumers bind it in a thin local test file (the wrapper is a managed,
    drift-guarded byte; this only validates the consumer's RENDERED copy behaves
    canonically). Usage::

        TestGhWrapper = _CANONICAL.GhWrapperContractScenarios.bind(
            env_var_prefix="QTP",
            wrapper_path=Path(__file__).resolve().parents[2]
                / ".safety-hooks" / "bin" / "gh",
        )
    """

    @staticmethod
    def bind(*, env_var_prefix: str, wrapper_path: Path) -> type:
        """Return a pytest test class bound to this consumer's prefix + wrapper."""
        cases = gh_wrapper_cases(env_var_prefix)

        @pytest.mark.parametrize("case", cases, ids=[c.name for c in cases])
        def test_gh_wrapper_contract(self, tmp_path: Path, case: _WrapperCase) -> None:  # noqa: ARG001
            log_path, env = seed_gh_wrapper_stub(
                tmp_path,
                alias_list=case.alias_list,
                alias_list_fails=case.alias_list_fails,
            )
            env.pop(f"{env_var_prefix}_ALLOW_DANGEROUS", None)
            env.pop(f"{env_var_prefix}_GUARDED_PR_MERGE", None)
            env.update(case.extra_env)
            result = subprocess.run(
                ["bash", str(wrapper_path), *case.args],
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=_CANONICAL_SHELL_TIMEOUT_SECONDS,
            )
            reached = log_path.exists() and log_path.read_text(encoding="utf-8").strip() != ""
            if case.blocked:
                assert result.returncode != 0, (
                    f"{case.name!r}: wrapper must BLOCK ({case.description}); "
                    f"got rc={result.returncode}; stderr={result.stderr!r}"
                )
                assert not reached, (
                    f"{case.name!r}: a blocked merge must NOT reach the real gh; "
                    f"real-gh log={log_path.read_text(encoding='utf-8') if log_path.exists() else ''!r}"
                )
            else:
                assert reached, (
                    f"{case.name!r}: wrapper must PASS THROUGH to the real gh "
                    f"({case.description}); rc={result.returncode}; stderr={result.stderr!r}"
                )
                # #1061 review MEDIUM: a pass-through must also propagate the
                # real gh's exit status. Asserting only "reached" would let a
                # wrapper that reaches gh but then returns failure satisfy the
                # allows_* contract even though the user's command failed.
                assert result.returncode == 0, (
                    f"{case.name!r}: pass-through must propagate the real gh's "
                    f"exit status (stub exits 0); got rc={result.returncode}; "
                    f"stderr={result.stderr!r}"
                )

        return type(
            f"_GhWrapperCanonical_{env_var_prefix}",
            (),
            {"test_gh_wrapper_contract": test_gh_wrapper_contract},
        )
