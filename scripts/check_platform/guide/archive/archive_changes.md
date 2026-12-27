| Row | Grades |
|---|---|
| `archive_changes` | PASS when the comparison was made, whatever changed: each changed row has its own grade, and the proof lines name it. WARN when that reading is older than `weekly_max_age_days`, NA with no reading of this repository, UNKNOWN when the archive's index or that reading is damaged or future-dated, naming the file. Detail: `archive_changes.py`. |
