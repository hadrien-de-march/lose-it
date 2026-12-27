| Row | Grades |
|---|---|
| `ci_pr_lane_wall` | Merged PRs' (`--prs`) `quality` and `managed-drift-guard` jobs. FAIL if a wall, even cancelled, or own work (from the end of `Set up job` to the start of `Complete job`) reaches `pr_lane_bound_seconds`, runner overload aside. UNMEASURED without a verdict. UNKNOWN on unreadable checks or a malformed time. NA without merged PRs or `fast_platform`. Else PASS. Detail: `ci.py`. |
| `ci_agent_review_latency` | NA (informational): median and longest wall of the `review_check` job on the same merged PRs. Detail: `ci.py`. |
