| Row | Grades |
|---|---|
| `ci_schedule_results` | Whether the newest finished run of each active scheduled workflow is green, by its cron or dispatched. WARN when one failed, FAIL when one failed 3 times in a row; a green run by hand after it clears it. A watchdog whose red run is a report another row grades stays at WARN and names that row. NA without a finished scheduled run. Detail: `schedule_results.py`. |
