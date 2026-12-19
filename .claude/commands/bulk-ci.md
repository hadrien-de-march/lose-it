# Bulk CI — Temporarily Scale CI Runner Capacity

Use the repository's CI owner and a claimed worktree. `bulk ci N` requests a temporary target of N concurrent eligible CI jobs. Default to four. Require a positive integer. Follow the repository's runner rules and any scope or time limit in the operator's request.

## Measure the bottleneck

Read the repository's CI performance audit and runner runbook. Verify each current PR head run with `gh run view "$RUN_ID" --repo "$REPO" --json headSha,event`. Read the paginated job records and retain each job’s full requested label set:

```bash
gh api --paginate "repos/$REPO/actions/runs/$RUN_ID/jobs?per_page=100" --jq '.jobs[] | {id, status, labels, created_at}'
```

Count runnable queued jobs by their complete label set. Read the configured pool's online, idle, busy and booting supply for the same labels. Use the earliest runnable timestamp across all pages when available. When only job creation time is available, report the oldest job’s age since creation. Record current eligible capacity and the queue deficit. Surface failed reads with their object and diagnostic.

Subtract the eligible in-progress jobs from the requested concurrent-job target. Cap the remaining demand at the number of runnable queued jobs in scope. Match one idle or booting slot to at most one queued job using its full requested labels. Use the pool’s matching plan when labels overlap. The remaining unmatched demand, capped at the remaining target, is the temporary deficit. Five queued jobs with a target of five and two matching idle slots need three more slots. Three additional matching booting slots cover that deficit. At zero deficit, report that capacity needs no adjustment and continue to the guarded merge step for any owned PRs that are authorized and ready. Dependency waits and superseded cancellations are outside the runnable queue. If required labels have no eligible supply, identify the affected pool and its owner before any change.

## Apply a bounded capacity window

Use the pool's documented control and its read-only plan or dry run when available. For an enrolled Hetzner scaler, follow the consumer's scaler runbook and use `python3 scripts/hcloud_ci_scaler.py --dry-run` with that pool's existing configuration for the proposed plan. The runner's hard cap and cloud spend limits still apply. Keep the requested concurrent-job target distinct from a server count. Identify the pool, the current setting, the target, expected cost if the runbook requires it, and the restoration path before changing live capacity.

Use only adjustments authorized by the operator's requested scope and the repo's approval rules. Preserve the active scaler or controller's single-writer rules and use drain-first procedures for any runner maintenance. If the pool lacks a supported temporary control, report the missing control, affected jobs, current deficit and owner.

Do not edit workflow concurrency rules or push a temporary workflow branch to change other PRs' capacity. Do not create replacement events or rerun a job to test queue capacity. For PRs you own and are authorized to merge in this window, use the repository’s guarded merge procedure once the current head meets its merge gates. Merge sequentially. Report any refusal with its PR, SHA and blocking gate.

## Observe and restore

Track the original jobs as their eligible capacity and queue wait change. Restore any temporary setting when the agreed window ends or the target queue drains, whichever comes first. Confirm the original setting, report any refusal to restore it, and alert the pool owner. Report before and after queue sizes, oldest wait, capacity by label, window duration and any unresolved jobs. Report a planned change as a dry run if it was never applied.
