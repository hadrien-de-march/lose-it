| Row | Grades |
|---|---|
| `scheduled_job/<label>` | Last success of each scheduled LaunchAgent. FAIL when not loaded, `required` but not installed, without a success for over twice its period (at least 2 h), or when its newest run failed and none was ever read. WARN when it failed inside that limit. UNMEASURED until one is dated. UNKNOWN if launchd or its log is unreadable. Else PASS. Detail: `scheduled_jobs.py`. |
| `scheduled_jobs`, `scheduled_jobs/state` | NA off macOS, with `--offline`, or when the repository has no scheduled job on this host. UNKNOWN naming a plist, the `scheduled_jobs` block or the LaunchAgents folder when it cannot be read; `/state` when the state file cannot, and then no success is dated. No such row otherwise. Detail: `scheduled_jobs.py`. |
