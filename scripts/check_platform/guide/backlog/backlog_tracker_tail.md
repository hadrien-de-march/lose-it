| Row | Grades |
|---|---|
| `issues_tracker_tail/<N>` | FAIL for each open deferral tracker over 24 h old that no open or merged PR of this repository names in its title or body. A name is a whole word: `#N`, or this repository's `https://github.com/<owner>/<name>/issues/N`; a sidebar link or a comment names nothing. A theme tracker gets its own action. UNKNOWN on an incomplete answer. Detail: `backlog_tracker_tail.py`. |
