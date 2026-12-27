| Row | Grades |
|---|---|
| `ci_pr_runs_pending` | Whether GitHub holds a pull request run behind another run of its concurrency group. FAIL when one is pending for over 15 min, naming the pull request. UNKNOWN when the listing is unreadable, or more runs are pending than its page of 100 holds and none on it is late. PASS otherwise. Detail: `pr_runs_pending.py`. |
