| Row | Grades |
|---|---|
| `hygiene_worktrees_stale` | Claimed worktrees nobody uses, as `worktree-claim.sh clean --dry-run` says: no lease, session, process, keep marker or change in 24 h. WARN when there is one and under 30 GiB is free. Else UNMEASURED when a slot gave no answer in 120 s or its marker is not valid, else PASS. UNKNOWN on unreadable claims. NA on CI or without the script. Detail: `hygiene_worktrees.py`. |
