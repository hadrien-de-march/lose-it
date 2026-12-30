| Row | Grades |
|---|---|
| `host_launchd_background` | Whether loaded jobs of hstack or this repository run in launchd's `Background` class, which macOS starves on a busy host. FAIL when such a job's last run failed. UNKNOWN when one could not be read. WARN for any other `Background` job, or a failed one without a `ProcessType`. NA off macOS or without jobs. PASS otherwise. Detail: `launchd_background.py`. |
