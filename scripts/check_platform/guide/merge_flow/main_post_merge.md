| Row | Grades |
|---|---|
| `main_post_merge_shards` | The newest `post_merge.workflow` run whose `post_merge.job` gave a result. FAIL when it failed (an `UNREADABLE:` verdict: UNKNOWN). WARN on newer cancelled or skipped jobs, a success over `max_age_hours` old, or no result in 20 runs. UNKNOWN too: no verdict line, or an uncancelled run lacks the job. NA without `post_merge`. Else PASS. Detail: `main_post_merge.py`. |
