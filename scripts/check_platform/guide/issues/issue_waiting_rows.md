| Row | Grades |
|---|---|
| `issues_dated_due` | Each open issue past the date its own title or text states (`due`, `by`, `deadline` and a whole date; never one in code, a quote or a comment). WARN when past. UNMEASURED for a date without its year. PASS otherwise, naming those due in 48 h. NA with no such issue. UNKNOWN on a bad listing. `issue_waiting_rows.py`. |
| `issues_rolling_monitors` | Each open issue its producer rewrites on every run: WARN when the text is older than the source's `max_silence_hours`. By default the freshness watchdog's issue, where its workflow is. PASS otherwise. NA when none is known. UNKNOWN on a bad listing. `issue_waiting_rows.py`. |
