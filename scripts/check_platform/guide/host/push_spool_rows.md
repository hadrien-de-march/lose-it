| Row | Grades |
|---|---|
| `push_spool_stale` | Whether each commit left to the push spool was pushed, or its refusal acted on. FAIL when a request has no end after `push_spool.stale_hours` (1), or a file is unreadable. WARN for 24 h on a refused or failed one whose branch was not submitted again. NA when the spool is off or never used here. UNKNOWN on unreadable settings. PASS otherwise. Detail: `push_spool_rows.py`. |
| `push_spool_queue_wait` | Minutes from a submission to its first worker, over 24 h; one not started counts at its age. WARN when the 90th percentile is over `push_spool.queue_p90_minutes` (15). NA without a request, or when the spool is off. UNKNOWN when its settings are unreadable. PASS otherwise. Detail: `push_spool_rows.py`. |
