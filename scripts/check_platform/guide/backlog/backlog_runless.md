| Row | Grades |
|---|---|
| `backlog_no_ci_run/<N>` | FAIL for each ready PR into the measured `branch` whose head has no run of `pr_ci_workflow` (queued counts; a run that ended without a job does not) from a PR event `pr_no_run_bound_minutes` after it appeared. Drafts, `do-not-merge` holds and stacked PRs are left out. The action follows the cause. UNKNOWN on an incomplete answer. Detail: `backlog_runless.py`. |
