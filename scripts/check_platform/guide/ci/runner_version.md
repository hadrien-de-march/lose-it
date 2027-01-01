| Row | Grades |
|---|---|
| `ci_runner_version`, `ci_runner_version/<name>` | Whether GitHub soon refuses the version of a self-hosted runner that took a job in the last 24 h (`/<name>`: a consumer with machines of its own, 7 days), from a sample of job logs. FAIL: refused already or within 7 days, else PASS. No job: UNMEASURED, a consumer NA. UNKNOWN: a call fails or a log names no version. Detail: `runner_version.py`. |
