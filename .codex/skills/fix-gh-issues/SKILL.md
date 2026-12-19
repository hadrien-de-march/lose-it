---
name: fix-gh-issues
description: Use when the user asks Codex to address open GitHub issues or PRs, start own-PR daemon loops, and propagate merged HStack changes to consumer repos.
---

# fix-gh-issues

Use when the user asks Codex to address open GitHub issues, open PRs, summon an own-PR daemon, and propagate a merged HStack result to consumer repos.

## Before working an issue

- **Verify it is still real.** An OPEN issue is not evidence that the work is outstanding: fixes land under PR titles that never mention the issue, trackers get superseded, and nothing closes them. Search recent history for the subject (`history="$(git log --oneline -60 origin/main)" || exit 1`, then filter the CHECKED variable — piping `git log` straight into `grep` would report grep's status, so a failed read would look like "no match"), then re-run the issue's OWN measurement on current `main`. A commit title claiming a fix is not proof. If it no longer reproduces, record the resolution instead of redoing it: close it with the evidence in `--comment` (the merged PR, its SHA, and the re-measured numbers) when that is plain bookkeeping, or open an issue-disposition PR (`docs/engineering-standards.md` "Issue-disposition PRs") when the claim is contestable. Agents MAY close issues (hstack#1875); only reopen is refused.
- **Oldest first, triage before dispatch.** Order the set oldest-first and run a cheap read-only triage pass over the whole batch before spending an implementation run on any one issue — staleness concentrates at the old end of a backlog.
- **Declare FULL or PARTIAL resolution in the PR body, never both.** Every finding the issue records is fixed → `Fixes #<issue-number>`. Only some → `Partially addresses #<issue-number> (stays open: <what is left>)`. A falsely-closed issue is invisible debt; an open one is findable.
- **A superseded branch never closes the issue.** If two PRs claim one issue and one is absorbed into the other, the absorbed PR says `Superseded by #<other>` and carries no `Fixes`/`Closes` keyword — merging it would close the issue without landing the work.

## Steps

1. List open issues with `gh issue list --state open --limit 1000 --json number,title,body,labels,url,updatedAt`; add `--repo <owner/repo>` when operating outside the current repo.
2. Select the requested issue set. Treat "all open issues" as every actionable open issue in the repo; leave an issue open only when blocked by permissions, missing repro data, or a product decision.
3. Resolve the owner before branch creation. Prefer the repo CTO or coordinator role from `.hstack.yaml` / `AGENTS.md`; if absent, use the active daemon identity or a short invented coordinator slug. Do not hard-code a donor agent name.
4. Create an owner-prefixed branch such as `<owner-slug>/fix-gh-issue-<issue-number>`.
5. Implement the fix in canonical sources. For HStack templates, mirror changes between `templates/...` and `src/hstack/resources/templates/...`.
6. Add focused tests and a changelog fragment for behavior changes. Run the local quality gate.
7. Open a ready PR that declares its resolution of each issue: `Fixes #<issue-number>` when it proves every finding, `Partially addresses #<issue-number> (stays open: <what is left>)` when it proves only some.
8. Start the own-PR daemon on that PR:

```bash
OWN_PR_DAEMON_AGENT=<owner-slug> OWN_PR_DAEMON_AGENT_SCOPED=1 bash scripts/codex-own-pr-daemon.sh start <pr-number>
```

Use the Claude daemon only when the repo is explicitly using the Claude executor, and never register one PR with both daemon engines.
The daemon acquires the shared PR writer lease before spawning a child. If a lease is already held, do not race it; inspect status with `python3 scripts/pr-writer-lease.py status <pr-number>` and switch to read-only monitoring or explicit handoff.

9. Let the daemon drive CI, review, MEDIUM deferrals, follow-up PRs, and merge. HIGH and DESIGN_CONFLICT findings remain blocking.
10. After an upstream HStack merge, cut the needed HStack release and sync every reachable consumer repo pinned to HStack. Open and merge propagation PRs through their own daemon loops. If a propagation PR's Agent Review renders `REDIRECT_TO_HSTACK` entries for HStack-managed canonical content, run `python3 scripts/hstack-sync-review-feedback.py <consumer-pr-url>` after the current Agent Review comment is posted to file the feedback upstream in HStack and post the `HStack sync Agent Review redirected to hstack#<N>` audit comment; then merge the propagation PR once non-review gates are green. Do not redirect regular HIGH/MEDIUM/DESIGN findings against drifted, non-managed, or consumer-owned paths; those still block the propagation PR.
11. Report upstream PRs, daemon status, propagation PRs, and concrete blockers for any repo that could not be reached.

## MEDIUM Deferrals

When the current-head Agent Review has HIGH=0, DESIGN_CONFLICT=0 and MEDIUM>=1, route by `python3 scripts/own_pr_review_state.py <pr> --json` (the own-PR daemon does this for you); the full procedure is the own-PR command's "MEDIUM-Deferral Workflow" (`.claude/commands/own-pr.md` wherever the `claude` template group is synced).

- `medium_only_defer`: defer through a tracking ISSUE, never a stub follow-up PR (A1b). Reuse an OPEN tracker for this parent if one exists (a repeat round RE-STAMPS it: move its `**Source SHA:**` to the current head and append the round's findings under a `## Round <k> — <head-sha>` heading); otherwise file one `deferred-medium`-labelled issue titled `Deferred MEDIUM findings from #<parent-pr>` whose body carries ``**Source SHA:** `<current-head-sha>` ``, every deferred finding with its `file:line` verbatim, and a link to the parent. Post a top-level parent comment whose first line is exactly `MEDIUMs deferred to issue #<N>`, carrying the same Source SHA line, then merge the parent with `bash scripts/guarded-gh-pr-merge.sh <parent-pr>` — under the strict `review.medium_blocks_merge` default that gate validates the tracker label and the current-head Source SHA before it merges. Where the base sets `review.medium_trackers.mode: theme`, the tracker is one per theme (`Deferred MEDIUM findings, theme <theme>`): post the parent's section with `PYTHONPATH=scripts python3 -m codex_own_pr.deferral_theme_tracker` (never by hand), seal it on pickup (`check_deferral_duplicate.py --resolving <tracker> --seal-pr <follow-up>`), name the sections a follow-up fixes on a `Sections: #<parent>, ...` line, and let the follow-up that closes the tracker end it once at merge (never reopened; the next deferral files a new tracker). The real fix lands afterwards as its own PR off post-merge `main`, titled `Fix #<N>: …` with `Fixes #<N>` in the body (or `Partially addresses #<N>` when it proves only some findings). On the follow-up PR, follow the classifier: `medium_only_defer` defers its NEW MEDIUMs (never the tracker's originals), `medium_only_fix_in_parent` fixes them in place, and an UNRESOLVED tracker original blocks the merge.
- `medium_only_fix_in_parent` (the parent has already deferred three rounds, or a follow-up whose deferral a safeguard refuses, named in `followup_deferral_block`): fix every MEDIUM in the parent in ONE batched push; no further deferral and no escalation.

The retired pre-A1b form — a follow-up PR with the fix committed before the parent merges, cross-linked as `MEDIUMs deferred to #<followup>` — is no longer produced; the merge gate still accepts it only for deferrals already in flight.

## Propagation Redirects

Consumer sync PRs are delivery vehicles for byte-exact HStack canonical content. Do not patch managed content downstream to appease Agent Review. Redirect canonical feedback into HStack issues, keep the issue links on the consumer PR, and merge the propagation PR after the non-review gates pass.
