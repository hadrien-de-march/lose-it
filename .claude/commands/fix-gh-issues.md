# fix-gh-issues

Use this workflow when the user asks to address open GitHub issues, open PRs for them, summon the own-PR daemon, and propagate the merged HStack result to downstream repos.

## Before working an issue

- **Verify it is still real.** An OPEN issue is not evidence that the work is outstanding: fixes land under PR titles that never mention the issue, trackers get superseded, and nothing closes them. Search recent history for the subject (`history="$(git log --oneline -60 origin/main)" || exit 1`, then filter the CHECKED variable — piping `git log` straight into `grep` would report grep's status, so a failed read would look like "no match"), then re-run the issue's OWN measurement on current `main`. A commit title claiming a fix is not proof. If it no longer reproduces, record the resolution instead of redoing it: close it with the evidence in `--comment` (the merged PR, its SHA, and the re-measured numbers) when that is plain bookkeeping, or open an issue-disposition PR (`docs/engineering-standards.md` "Issue-disposition PRs") when the claim is contestable. Agents MAY close issues (hstack#1875); only reopen is refused.
- **Oldest first, triage before dispatch.** Order the set oldest-first and run a cheap read-only triage pass over the whole batch before spending an implementation run on any one issue — staleness concentrates at the old end of a backlog.
- **Declare FULL or PARTIAL resolution in the PR body, never both.** Every finding the issue records is fixed → `Fixes #<issue-number>`. Only some → `Partially addresses #<issue-number> (stays open: <what is left>)`. A falsely-closed issue is invisible debt; an open one is findable.
- **A superseded branch never closes the issue.** If two PRs claim one issue and one is absorbed into the other, the absorbed PR says `Superseded by #<other>` and carries no `Fixes`/`Closes` keyword — merging it would close the issue without landing the work.

## Future events: prove now, check the real event

A scheduled run, an expiry or an external deadline is not by itself a reason to stop working an issue. Apply this procedure automatically, and when resuming a goal; do not wait to be asked for a dry run or a simulation.

1. **State the acceptance condition.** Name the affected jobs or objects, the production code path, the expected outcome, and the future event with its time zone and completion deadline. Separate a code defect from a claim that the deployed system has recovered.
2. **Exercise the trigger now, safely.** Use a controlled clock, a recorded event replay, an isolated integration run or a side-effect-free dry run through the real logic, with representative inputs whose provenance you keep. Mock external effects at the boundary, not the behaviour under test. Prove isolation before executing: a command named `dry-run` is not proof of isolation, and no live side effect, production write or manual production fire is authorised by this procedure.
3. **Repair and reproduce the difference.** Add a focused regression that fails on the original defect and passes on the repair, and record the commands, the before/after revisions and the measured results. If the original environment cannot be recreated, say precisely what remains unproved; never replace missing proof with an assertion or a mocked success.
4. **Install the real-event check now, independent of the event.** Reuse an existing monitor when it covers the exact acceptance condition; otherwise add one. It identifies the expected event and the deployed revision, reads authoritative results, and checks correctness and completion. A wrong result fails. Missing, stale, partial or late evidence is pending until an explicit grace period ends and a failure after it, never a success. It runs on a real scheduler or watchdog, separately from the thing it checks, so an event that never starts is still detected. A test file, a proposed cron or a reminder is not an installed check: verify it is active.
5. **Test the alarm too.** In isolation, inject a wrong result, and advance the clock past the deadline with the event absent: both must produce a visible failure (a non-zero status plus the configured alert). Also test stale or partial evidence and a valid event as the control. Record the alert destination, where the evidence is kept and the owner.
6. **Decide from evidence, not the calendar.** A simulation does not prove a live cycle or a deployment. If those are part of the acceptance condition and remain unproved, keep the issue open, finish the repair, test and monitor work now, and name the remaining external fact. Never narrow the issue, or move unresolved debt into a new tracker, just to lower the open count.

**Required report before saying "waiting", "blocked" or "resolved"** (in the issue evidence, and in the PR body when there is a PR):

| Field | Required evidence |
|---|---|
| Acceptance and scope | Issue number, affected objects, code claim vs live claim, exact success criteria |
| Immediate proof | Harness or command, input provenance, isolated effects, measured before/after and SHAs |
| Regression | Test path or node ID, failing-original and passing-fix result |
| Real-event check | Executable path, active runner or schedule, event identity, deadline with time zone, grace period |
| Failure proof | Wrong, absent, stale and partial cases, the successful control, the visible failure destination and its owner |
| Disposition | Proven facts, unproved facts, next action; close only when every closure condition holds |

Use `N/A` only with a concrete reason (a static documentation defect has no future event). If blocked, list the approaches actually tried, what each showed, and the exact missing permission, input or decision. "The next run is Monday" alone is an incomplete answer, not a blocker.

## Workflow

1. Enumerate open issues with `gh issue list --state open --limit 1000 --json number,title,body,labels,url,updatedAt`. If the user named a repo, pass `--repo <owner/repo>`.
2. Pick the issue set requested by the user. If they said "all", handle every open issue that is actionable in the current repo. Leave issues open only when they are blocked by missing permissions, missing repro data, or an explicit product decision.
3. Resolve the owning agent before branch creation. Prefer the repo's CTO or coordinator role from `.hstack.yaml` / `AGENTS.md`; if neither exists, use the active daemon identity or invent a short coordinator slug and keep it consistent for the branch and daemon. Do not hard-code a donor agent name.
4. Create a branch owned by that agent, for example `<owner-slug>/fix-gh-issue-<issue-number>`, and implement the fix in the canonical source. For HStack-managed templates, update both `templates/...` and `src/hstack/resources/templates/...`.
5. Add focused tests and a changelog fragment when behavior changes. Run the repo's local quality gate before pushing.
6. Open a ready-for-review PR that declares its resolution of each issue: `Fixes #<issue-number>` when it proves every finding, `Partially addresses #<issue-number> (stays open: <what is left>)` when it proves only some. Do not open drafts.
7. Summon the own-PR daemon on the PR immediately:

```bash
OWN_PR_DAEMON_AGENT=<owner-slug> OWN_PR_DAEMON_AGENT_SCOPED=1 bash scripts/codex-own-pr-daemon.sh start <pr-number>
```

If the repo uses the Claude executor, use `bash scripts/claude-own-pr-daemon.sh start <pr-number>` with the same owner identity. Do not register the same PR with both daemons.

8. Let the daemon drive CI, review feedback, MEDIUM deferrals, follow-up PRs, and merge. HIGH and DESIGN_CONFLICT findings remain blocking.
9. After the HStack PR is merged, cut the required HStack release if downstream repos need a new version, then sync each consumer repo pinned to HStack. Open and merge downstream propagation PRs through their own daemon loops. If a propagation PR's Agent Review renders `REDIRECT_TO_HSTACK` entries for HStack-managed canonical content, file that feedback upstream with `python3 scripts/hstack-sync-review-feedback.py <consumer-pr-url>` after the current Agent Review comment is posted, let it post the `HStack sync Agent Review redirected to hstack#<N>` audit comment, and merge the propagation PR once non-review gates are green. Do not redirect regular HIGH/MEDIUM/DESIGN findings against drifted, non-managed, or consumer-owned paths; those still block the propagation PR.
10. Report the upstream PR, daemon status, propagation PRs, and any blocked repo with the concrete blocker.

## MEDIUM-Only Reviews

When the current-head Agent Review has HIGH=0, DESIGN_CONFLICT=0 and MEDIUM>=1, route by `python3 scripts/own_pr_review_state.py <pr> --json` (the own-PR daemon does this for you); the full procedure is the own-PR command's "MEDIUM-Deferral Workflow" (`.claude/commands/own-pr.md` wherever the `claude` template group is synced).

- `medium_only_defer`: defer through a tracking ISSUE, never a stub follow-up PR (A1b). Reuse an OPEN tracker for this parent if one exists (a repeat round RE-STAMPS it: move its `**Source SHA:**` to the current head and append the round's findings under a `## Round <k> — <head-sha>` heading); otherwise file one `deferred-medium`-labelled issue titled `Deferred MEDIUM findings from #<parent-pr>` whose body carries ``**Source SHA:** `<current-head-sha>` ``, every deferred finding with its `file:line` verbatim, and a link to the parent. Post a top-level parent comment whose first line is exactly `MEDIUMs deferred to issue #<N>`, carrying the same Source SHA line, then merge the parent with `bash scripts/guarded-gh-pr-merge.sh <parent-pr>` — under the strict `review.medium_blocks_merge` default that gate validates the tracker label and the current-head Source SHA before it merges. Where the base sets `review.medium_trackers.mode: theme`, the tracker is one per theme (`Deferred MEDIUM findings, theme <theme>`): post the parent's section with `PYTHONPATH=scripts python3 -m codex_own_pr.deferral_theme_tracker` (never by hand), seal it on pickup (`check_deferral_duplicate.py --resolving <tracker> --seal-pr <follow-up>`), name the sections a follow-up fixes on a `Sections: #<parent>, ...` line, and let the follow-up that closes the tracker end it once at merge (never reopened; the next deferral files a new tracker). The real fix lands afterwards as its own PR off post-merge `main`, titled `Fix #<N>: …` with `Fixes #<N>` in the body (or `Partially addresses #<N>` when it proves only some findings). On the follow-up PR, follow the classifier: `medium_only_defer` defers its NEW MEDIUMs (never the tracker's originals), `medium_only_fix_in_parent` fixes them in place, and an UNRESOLVED tracker original blocks the merge.
- `medium_only_fix_in_parent` (the parent has already deferred three rounds, or a follow-up whose deferral a safeguard refuses, named in `followup_deferral_block`): fix every MEDIUM in the parent in ONE batched push; no further deferral and no escalation.

The retired pre-A1b form — a follow-up PR with the fix committed before the parent merges, cross-linked as `MEDIUMs deferred to #<followup>` — is no longer produced; the merge gate still accepts it only for deferrals already in flight.

## Propagation Notes

- Discover consumers from known sibling checkouts and `.hstack.yaml` files.
- Respect dirty worktrees; do not revert unrelated user changes.
- If a consumer remote is inaccessible or local config points at a repo you cannot resolve, record that as blocked and continue with the other repos.
- Consumer sync PRs are delivery vehicles for byte-exact HStack canonical content. Do not patch managed content downstream to appease Agent Review. Redirect canonical feedback into HStack issues, keep the issue links on the consumer PR, and merge the propagation PR after the non-review gates pass.
