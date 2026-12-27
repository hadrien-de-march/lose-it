| Row | Grades |
|---|---|
| `daemon/<label>` (`kind: merge-janitor`) | The newest finished tick in its log. FAIL when it failed, naming its error and the streak, or when it started over 3 x `interval_seconds` ago. WARN when a spent GitHub quota deferred it. PASS otherwise. UNKNOWN when the log is unreadable or holds no finished tick. A tick without an outcome is not graded. Detail: `daemons.py`, `daemon_logs.py`. |
| `daemon/<label>` (`kind: unit`) | FAIL on a nonzero `last exit code` (not SIGTERM on a running unit), or when the log's newest line matching `result_pattern` names FAILED or FATAL, naming both, led by the `detail_pattern` line when one is declared and found since the last success; PASS otherwise (`never exited` passes). Detail: `daemons.py`. |
| `daemons` | NA when no unit is declared. Detail: `daemons.py`. |
