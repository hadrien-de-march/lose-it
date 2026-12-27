| Row | Grades |
|---|---|
| `archive_full_board_ran` | PASS while the newest completed full-board online archive of the measured repository is at most `weekly_max_age_days` old, FAIL past it, UNMEASURED with none. UNKNOWN when it is future-dated or damaged. The current run is never counted. Detail: `weekly_freshness.py`. |
