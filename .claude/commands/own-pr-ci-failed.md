# Own PR Through Merge — CI failure diagnosis path

Spawned by `claude-own-pr-daemon.sh` when a PR's CI graph has a failure UPSTREAM of `Agent PR Review` (lint, typecheck, drift, shellcheck, tests, alembic, docker integration). The generic `/own-pr` workflow assumes `Agent PR Review` has produced a verdict; this path explicitly handles the case where it hasn't.

<!-- BEGIN AGNOSTIC CORE: own-pr-ci-failed — body kept executor-agnostic so a future codex CI-failed counterpart can include this verbatim; rule preservation pinned by tests/test_own_pr_core_contract.py -->
## Goal

Take one PR from "CI red on a pre-review-gate failure" to one of three terminal states:

1. **CI green again** — push a fix or retrigger, the next CI cycle goes green, fall back to the regular `/own-pr` flow.
2. **`USER DECISION REQUIRED:` posted** — the failure isn't a flake, isn't a clean code-defect, and needs operator judgment.
3. **No-op + log** — the daemon's per-PR retry counter has hit `CLAUDE_DAEMON_CI_FAIL_MAX_RETRIES`; the daemon will classify this PR as USERBLOCKED on the next poll. Surface a one-line summary on the PR thread before exiting.

## Operating contract

This workflow is the SAME as `/own-pr`'s operating contract (work from a worktree, never push to main, fix valid review findings without asking, etc.) PLUS the diagnostic lens below. In synced consumer repos, read `.claude/commands/own-pr.md` for the shared baseline; in the hstack source checkout, the canonical template lives at `templates/claude/commands/own-pr.md`.

The daemon passes the PR number plus retry metadata in `$ARGUMENTS`, e.g. `535 retry-mode=under-cap-retry retry-count-before-spawn=1 retry-count-after-spawn=2 retry-cap=2` or `535 retry-mode=at-cap-final-summary retry-count-before-spawn=2 retry-count-after-spawn=3 retry-cap=2`. Treat `retry-mode=` as authoritative; do not guess from prose or re-open the retry loop when the mode says this is the final summary.

Before bucket classification, carve out the one narrow repo-approved merge exception: when the failure surface confirms GitHub Actions billing/spending-limit exhaustion (not code, not runner flakes, not cancellation, not unknown test failures), follow the consuming repo's documented billing-bypass path. In repos that expose the standard hstack hook, this means running `./scripts/run-local-quality-gate.sh --billing-bypass`, verifying the branch is conflict-free, and then following that repo's documented merge flow. Do NOT generalize this exception to any other CI failure mode, and do not mention a bypass unless the logs specifically prove billing/spending-limit exhaustion and the repo's required local bypass gate has passed.

## Step 1 — Fetch the failure surface

For the target PR:

```bash
PR=<number>
REPO=<owner/repo>
# 1. Bind to the exact failed Action check(s) in the CURRENT-head rollup.
# Branch-wide `gh run list --limit 1` is forbidden here: another workflow can
# run on the same branch/SHA and appear newer than the failing CI workflow.
PR_SNAPSHOT=$(gh pr view "$PR" --repo "$REPO" --json headRefOid,statusCheckRollup)
PR_HEAD=$(printf '%s' "$PR_SNAPSHOT" | jq -r .headRefOid)
FAILED_ACTIONS=$(printf '%s' "$PR_SNAPSHOT" | jq -r '
  [.statusCheckRollup[]
   | select((.conclusion // .state) as $c
       | ["FAILURE", "ERROR", "TIMED_OUT", "CANCELLED",
          "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"]
       | index($c))
   | select(((.name // .context // "")
       | test("agent[- ]?(pr[- ]?)?review|^ci gate$"; "i")) | not)
   | select(((.workflowName // "")
       | test("agent[- ]?(pr[- ]?)?review"; "i")) | not)
   | select((.detailsUrl // .targetUrl // "")
       | test("/actions/runs/[0-9]+/job/[0-9]+"))
   | (.detailsUrl // .targetUrl
       | capture("/actions/runs/(?<run>[0-9]+)/job/(?<job>[0-9]+)")) as $ids
   | [(.name // .context // "unknown"), (.workflowName // "unknown"),
      $ids.run, $ids.job, (.detailsUrl // .targetUrl)]
   | @tsv][]') || {
  echo "refusing rerun: failed to parse current-head check rollup" >&2
  exit 1
}
test -n "$FAILED_ACTIONS" || {
  echo "refusing rerun: current head has no extractable failed Actions check" >&2
  exit 1
}
printf '%s\n' "$FAILED_ACTIONS"
RUN_IDS=$(printf '%s\n' "$FAILED_ACTIONS" | cut -f3 | sort -u)
JOB_DATABASE_IDS=$(printf '%s\n' "$FAILED_ACTIONS" | cut -f4 | sort -u)
FAILED_JOB_COUNT=$(printf '%s\n' "$JOB_DATABASE_IDS" | sed '/^$/d' | wc -l | tr -d ' ')
RUN_ID=""
JOB_DATABASE_ID=""
if [ "$FAILED_JOB_COUNT" = 1 ]; then
  SELECTED_FAILURE=$(printf '%s\n' "$FAILED_ACTIONS" | sed -n '1p')
  RUN_ID=$(printf '%s\n' "$SELECTED_FAILURE" | cut -f3)
  JOB_DATABASE_ID=$(printf '%s\n' "$SELECTED_FAILURE" | cut -f4)
fi

# 2. Prove EVERY exact run still belongs to the current PR head BEFORE reading
# logs or selecting one of the exact run/job pairs above. Multiple workflows
# legitimately produce multiple run IDs for one head; that is not ambiguity
# because FAILED_ACTIONS binds every check to its exact run and job IDs.
while IFS= read -r EXACT_RUN_ID; do
  test -n "$EXACT_RUN_ID" || continue
  RUN_HEAD=$(gh run view "$EXACT_RUN_ID" --repo "$REPO" --json headSha --jq .headSha)
  test "$RUN_HEAD" = "$PR_HEAD" || {
    echo "refusing superseded run $EXACT_RUN_ID ($RUN_HEAD != $PR_HEAD)" >&2
    exit 1
  }

  # 3. Per-job conclusions + database IDs, then this workflow's failed logs.
  gh run view "$EXACT_RUN_ID" --repo "$REPO" --json jobs --jq '.jobs[] | "\(.databaseId)\t\(.name)=\(.conclusion // .status)"'
  gh run view "$EXACT_RUN_ID" --repo "$REPO" --log-failed | tail -200
done <<EOF
$RUN_IDS
EOF
```

## Step 2 — Classify the failure

Match the failure against the four canonical buckets BEFORE writing any code.

**Scope-overlap check (mandatory before Bucket A).** Most CI failures dispatched to this prompt should be classified by intersecting **every file path the failure references** with the **PR's changed-file set**. Run this once before deciding which bucket applies:

```bash
# What files did this PR touch?
gh pr view "$PR" --repo "$REPO" --json files --jq '.files[].path' > /tmp/pr-files.txt

# Which source/test paths does the failure reference?
# DO NOT use only the failing test's own filename: the canonical
# Bucket A case is a PR that edits ``src/foo.py`` and breaks
# ``tests/test_foo.py`` — the test file is NOT in the diff but
# ``src/foo.py`` (which the test exercises and which appears in
# the failure's stack trace, import errors, mock assertions, etc.)
# IS in the diff. Collect EVERY path the failure mentions:
#   - The test file itself (left of ``::`` for pytest,
#     left of ``>`` for vitest).
#   - Every source file in the stack trace / traceback.
#   - Every module path in import errors or NameError messages.
#   - Every file path in assertion failure messages.
# Put each candidate path on its own line in /tmp/fail-files.txt.
```

Then intersect:

```bash
grep -Fxf /tmp/fail-files.txt /tmp/pr-files.txt > /tmp/overlap.txt
```

If `/tmp/overlap.txt` is **non-empty** → at least one file the failure references is in the PR diff → this is **Bucket A** (your diff broke a test that exercises code you changed). If `/tmp/overlap.txt` is **empty** → no overlap → this is **Bucket B / C / D** — do NOT try to fix the failing test by editing files outside the PR's diff. Editing an out-of-scope file to make CI green is exactly the "Architectural Fix > Escalation" anti-pattern that CLAUDE.md warns against: it papers over an issue that belongs in a different PR, AND it expands the PR's scope past what its title/description promised (which Agent PR Review will FAIL with `DESIGN_CONFLICT`).

Origin: QTP PR #1973 (`alfred: data-scheduler OOM crash loop + silent SIGKILL swallow`) failed on `frontend/src/pages/allocator/AllocationManifestWorkflow.test.tsx` while the PR only touched `services/data-scheduler/*.sh` + `docker-compose.prod.yml`. The failure's stack trace also referenced `AllocationManifestWorkflow.tsx` (the source the test exercises) — still zero overlap with the PR diff. The correct classification was Bucket D (broken-on-main, out-of-scope); the wrong classification would have been Bucket A (try to fix the allocator file).

### Bucket A — Code defect introduced by THIS PR

The failure references a file or symbol the PR's diff touches (confirmed via the scope-overlap check above — `/tmp/overlap.txt` is non-empty). The canonical case is a PR that edits `src/foo.py` and breaks `tests/test_foo.py`: the test file is NOT in the diff but `src/foo.py` IS, and the scope-overlap check correctly identifies the source-file overlap so the failure classifies as in-scope.

**Action**: read the failure, read the diff, fix the code, push. This is the exact same path `/own-pr` would take with a `FAIL` verdict — call out to the regular flow once you've confirmed the failure is in the diff's scope.

### Bucket B — Stale base / missing upstream fix

The failure is in code the PR did NOT touch but was fixed on `main` after this branch forked. Example: a flaky test was deflaked on main two days ago; this branch is still running the flaky version.

**Action**: resolve the PR's actual base branch and merge that into the PR worktree. Do not assume `main` because stacked PRs can target another branch.

```bash
PR_BASE=$(gh pr view "$PR" --repo "$REPO" --json baseRefName --jq .baseRefName)
git fetch origin "$PR_BASE"
git merge "origin/$PR_BASE" --no-edit
```

Push. If CI then goes green, fall back to `/own-pr`. If the merge introduces conflicts, resolve preserving BOTH sides per the PR Iteration Discipline rule in `CLAUDE.md`.

**On a `medium_only_defer` head this push is the base merge and NOTHING else (hstack#1683).** Do not fold the deferred MEDIUM fix into it. `own_pr_review_state.py <pr> --json --ci-red-cause main_fixed` returns `ci_red_action=merge_base_only`; the other causes (`branch` for Bucket A, `flake` for Bucket C, `main_broken` for Bucket D Step D.0) each map to their own action. See `own-pr.md` "A RED deferral head".

### Bucket C — Runner-environmental flake

The failure is a known signature of CI infrastructure trouble, NOT code. Common signatures:

| Failure text | Cause |
|---|---|
| `worktree-claim: pool exhausted` / `assert == codex got codex-1` | Concurrent slot collision on `/tmp/loseit-worktree-<sha>-<slot>.lock`. |
| `all predefined address pools have been fully subnetted` | Docker bridge-network exhaustion on the runner. |
| `assert 127 == <expected>` (rc=127 from a subprocess) | Stripped PATH on the launchd-spawned runner; binary not findable. |
| `failed to record rollout items: thread X not found` | Codex CLI usage-limit side-effect (auto-recovers). |
| `gpt-5.5 model requires a newer version of Codex` | Old codex CLI on the runner, model pin needs to be `gpt-5.4-mini`. |
| `Not logged in · Please run /login` (claude) | Runner keychain inaccessibility. Fix is `claude setup-token`. |
| `Connection reset by peer` / `TLS handshake timeout` against `api.github.com` | Transient network. |
| `Errno 66: Directory not empty` during pytest tmpdir cleanup | macOS APFS-on-NFS race; harmless. |
| `<test_name>` matches the `flaky-tests-allowlist` (see below) | Pre-classified flake. |

**Action**:

1. Read `$ARGUMENTS` first. If it says `retry-mode=under-cap-retry`, rerun the failed GitHub Actions work **without changing the PR head SHA or PR state**. First prove the run still belongs to the current head, then rerun the narrowest failed unit:
   ```bash
   PR_HEAD=$(gh pr view "$PR" --repo "$REPO" --json headRefOid --jq .headRefOid)
   RUN_HEAD=$(gh run view "$RUN_ID" --repo "$REPO" --json headSha --jq .headSha)
   test "$RUN_HEAD" = "$PR_HEAD" || { echo "refusing to rerun superseded run $RUN_ID ($RUN_HEAD != $PR_HEAD)" >&2; exit 1; }

   # One failed job: discovery sets its exact RUN_ID/JOB_DATABASE_ID pair.
   # Multiple failed jobs/workflows: diagnose one FAILED_ACTIONS row, then set
   # BOTH values from that same TSV row. Never combine a run ID from one row
   # with a job ID from another.
   test -n "$RUN_ID" && test -n "$JOB_DATABASE_ID" || {
     echo "refusing rerun: choose one exact run/job pair from FAILED_ACTIONS" >&2
     exit 1
   }
   gh run rerun --job "$JOB_DATABASE_ID" --repo "$REPO"

   # Multiple failed jobs with the same repaired cause: rerun failed jobs only.
   gh run rerun "$RUN_ID" --failed --repo "$REPO"

   # Cancelled run with no failed job to target: rerun the whole run.
   gh run rerun "$RUN_ID" --repo "$REPO"
   ```
   Execute exactly one of those three rerun commands. A single-job flake gets `--job`; do not rerun the entire workflow merely because that is easier. Never push an empty commit and never close/reopen the PR to manufacture a new event.
2. If `$ARGUMENTS` says `retry-mode=at-cap-final-summary`, **escalate** with `USER DECISION REQUIRED:` naming the specific signature, the runner-pool fix path (link `docs/self_hosted_runner_setup.md` for Docker pool issues; reference `claude setup-token` for keychain issues; etc.), and the reason the failed CI remains blocked. Do **not** push another empty retry from this mode. Do **not** rerun again from this mode. Do not recommend merging past failed CI for runner, lint, typecheck, test, cancellation, or unknown failures. A bypass option may be mentioned only when the consuming repo's own documented policy explicitly allows that exact failure class, such as a billing/spending-limit outage after that repo's required local bypass gate; quote the policy and command in the comment.
3. **Never auto-skip / auto-xfail / auto-rewrite the test** to "make CI green". That's the lazy heuristic CLAUDE.md's "Architectural Fix > Escalation" rule warns against — covering up a flake masks the real defect (runner pool needs config; some test needs proper isolation).

### Bucket D — Genuine flake without a clear cause, OR out-of-scope main-broken test

The failure isn't in the diff (scope-overlap check from Step 2 returned NO overlap), isn't fixable by merging the PR's base (Bucket B already tried), and doesn't match any infrastructure signature in Bucket C. Two sub-shapes both land here:

1. **Random-looking flake**: pytest crash, intermittent test failure with no pattern.
2. **Broken-on-main, out-of-scope for this PR**: the failing test is in a file the PR does not touch, AND the same test is failing on `origin/main`'s most recent CI run. Verify with `gh run list --branch main --workflow CI --limit 3` and compare the failure signature. This shape means a sibling PR (or a recent merge) broke the test on main; the right fix lives in a separate PR, not here.

**Action**:

**Step D.0 (precondition — check this BEFORE any other action below).** Is this the **broken-on-main + out-of-scope** sub-shape? That is: (a) the scope-overlap check from Step 2 returned no overlap (`/tmp/overlap.txt` is empty), AND (b) `gh run list --branch main --workflow CI --limit 3` shows the SAME failure signature on `origin/main`'s most recent CI run. If yes → execute Action 3 (immediate `USER DECISION REQUIRED:`) and **skip** Actions 1, 2, and 4. Rerunning a test that is deterministically broken on main fails the same way and burns the retry budget on a fix this PR cannot deliver. Only after ruling Step D.0 out should you read the numbered actions below in order.

1. If `$ARGUMENTS` says `retry-mode=under-cap-retry`, use the same current-head check and narrow `gh run rerun` selection from Bucket C: `--job <job-database-id>` for one flaky job, `--failed` for multiple failed jobs, or the whole run only when a cancelled run has no failed job to target. If the retry passes, fall back to `/own-pr`.
2. If `$ARGUMENTS` says `retry-mode=at-cap-final-summary`, post `USER DECISION REQUIRED:` instead of pushing another retry. Name the unknown flake signature, note that the retry cap is exhausted, and ask the operator whether to investigate the runner / flaky test further. Do not recommend merging past failed CI for an unknown flake; failed CI remains blocked unless the consuming repo's documented policy explicitly allows a narrow bypass for the exact failure class (for example, billing/spending-limit after the repo's local bypass gate).
3. **If the failure is broken-on-main + out-of-scope** (sub-shape 2 above; the Step D.0 precondition matched), post `USER DECISION REQUIRED:` immediately on the first invocation — do NOT wait for the at-cap retry to fire. Cite the scope-overlap check from Step 2, link the failing main CI run, and recommend the operator either (a) leave this PR blocked until the parallel "fix the broken test" PR lands, or (b) rerun the specific failed job if evidence shows it is flaky. Do NOT manufacture a PR event when the failing test is known-broken on main — it will just re-fail the same way and burn the retry budget on a fix this PR cannot deliver.
4. If an under-cap retry fails again with the SAME error AND the scope-overlap check from Step 2 found overlap (`/tmp/overlap.txt` non-empty), treat it as Bucket A (real defect surfaced by environmental sensitivity) — investigate the diff's scope.

## Step 3 — Don't iterate forever

The daemon caps per-PR retries at `CLAUDE_DAEMON_CI_FAIL_MAX_RETRIES` (default 2). After that the daemon classifies the PR as USERBLOCKED. Your job is to either:

- Get CI green within 2 retries, OR
- Post a `USER DECISION REQUIRED:` comment with a clear classification + recommended operator action before the third retry would have fired.

Do not silently keep tweaking the diff hoping CI flips. If the third spawn would happen, the shared retry counter prevents it; but a Claude session that exits 0 without progress wastes a slot.

## Step 4 — Post-fix handoff

When CI is green and `Agent PR Review` runs and produces a verdict, the next daemon poll sees the PR transition from `CI_FAILED` to `PASS` or `FAIL` and dispatches `/own-pr` automatically. You don't need to drive the verdict-handling here; just hand off cleanly by leaving the PR in a state where the next poll can act.

## Pattern: known-flaky test allowlist

The hstack canonical test suite has a small set of tests that flake on the self-hosted runner pool due to known runner-state issues (pool exhaustion, slot collision, PATH stripping). These should NOT be treated as code defects when they fail. Maintained at `scripts/legacy/known_flaky_tests.txt` (canonical path inside the hstack source tree at `templates/scripts/legacy/known_flaky_tests.txt`; `hstack sync` installs it at `scripts/legacy/known_flaky_tests.txt` in consumer repos) (one test name per line; matches against the `FAILED tests/<file>::<test_name>` line in the run log).

When a Bucket C / Bucket D failure matches an entry in the allowlist, the recommended action is **always retrigger first**; if it persists across the retry cap, escalate per Bucket C path 2 — never auto-skip.

## Concrete example: PR that just hit `pool exhausted for codex`

```
1. Fetch failure: gh run view ... → "AssertionError: pool exhausted for codex"
2. Classify: Bucket C, signature matches "worktree-claim: pool exhausted" / "codex / codex-1".
3. Retry counter: 0/2 (first time). Confirm the run is on the current PR head, then rerun the failed job by database ID with `gh run rerun --job "$JOB_DATABASE_ID" --repo "$REPO"`.
4. If the retry passes → CI green → daemon's next poll sees PASS/FAIL → /own-pr.
5. If the retry fails with the SAME signature → counter is 1/2 → rerun that job once more, without changing the PR SHA or state.
6. If THIRD time same signature while already at `CLAUDE_DAEMON_CI_FAIL_MAX_RETRIES` → the at-cap `CI_FAILED` session posts:
   USER DECISION REQUIRED: PR #<N> persistent worktree-claim slot collision after 2 retries
   The runner pool's `/tmp/loseit-worktree-*-codex.lock` is contended.
   Recommended operator action: the canonical fix is in hstack#519 (per-test lockdir override) + hstack#518 (runner pool config). Either:
     A) Apply hstack#518's daemon.json bump on the runner host + restart Docker Desktop.
     B) Leave this PR blocked while the runner pool is repaired; do not merge it past failed lint/test CI.
   Awaiting decision.
   The daemon then bumps the retry counter to `MAX+1`; on the NEXT poll
   `is_actionable` returns `USERBLOCKED` and the loop stops driving the PR
   until the user replies.
```

## What this prompt does NOT do

- It does NOT mass-rewrite test code to make CI green. The diff under review is the diff under review.
- It does NOT mark tests as `@pytest.mark.skip` or `@pytest.mark.xfail`. CLAUDE.md forbids this on hstack-canonical tests; it would also defeat the entire reason the test exists.
- It does NOT push an empty commit, close/reopen the PR, or otherwise change PR state to retrigger CI. CI retries preserve the exact head and use `gh run rerun` on the failed run/job.
- It does NOT merge past the gate without explicit user direction (per CLAUDE.md "Agent PR Review (CRITICAL — hard merge gate)" Rule 8: only the user merges past a failed agent-review).

<!-- END AGNOSTIC CORE -->

## See also

- `templates/claude/commands/own-pr.md` — the regular flow (PASS/FAIL/STALE).
- `docs/self_hosted_runner_setup.md` — canonical runner config (Docker pools, keychain bypass, model pins).
- CLAUDE.md "Step-Back Discipline — Flip-Flop Detection" — same principle applies here: don't keep tweaking on the same lever round-after-round; escalate with evidence when the retry counter saturates.
