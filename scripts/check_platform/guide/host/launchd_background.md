| Row | Grades |
|---|---|
| `host_launchd_background` | Whether loaded `com.hstack.*` jobs run in the `Background` class, which macOS starves on a busy host. FAIL when such a job's last run failed. UNKNOWN when a job could not be read. WARN for any other `Background` job, or a failed job without a `ProcessType`. NA off macOS or without such jobs. PASS otherwise. Detail: `launchd_background.py`. |
