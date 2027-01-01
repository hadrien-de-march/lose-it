| Row | Grades |
|---|---|
| `scheduled_job/<label>` | Last success of a scheduled LaunchAgent. FAIL when not loaded, `required` but not installed, no success for over twice its period (min. 2 h; a run at work gets it again), or its newest run failed and none was read. WARN if it failed inside that limit. UNMEASURED until one is dated. UNKNOWN: launchd or its log is unreadable. Else PASS. Detail: `scheduled_jobs.py`. |
| `scheduled_jobs`, `scheduled_jobs/state` | NA off macOS, with `--offline`, or when the repository has no scheduled job on this host. UNKNOWN naming a plist, the `scheduled_jobs` block or the LaunchAgents folder when it cannot be read; `/state` when the state file cannot, and then no success is dated. No such row otherwise. Detail: `scheduled_jobs.py`. |
