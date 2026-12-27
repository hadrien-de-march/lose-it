| Row | Grades |
|---|---|
| `ci_runner_version` | Whether GitHub will soon refuse the version of a self-hosted runner that took a job in the last 24 h, from a sample of job logs. FAIL when a version is refused already or within 7 days, else PASS, naming each date. UNMEASURED when none took a job. UNKNOWN when a call fails (the dates need admin access) or a log names no version. Detail: `runner_version.py`. |
