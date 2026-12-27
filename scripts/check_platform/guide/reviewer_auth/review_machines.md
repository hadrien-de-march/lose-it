| Row | Grades |
|---|---|
| `reviewer_machine_logins` | Each configured reviewer on each declared review machine. FAIL when one is signed out, with its sign-in command. UNMEASURED without a young result, or when it does not prove a reviewer. UNKNOWN when a result, the alerts or the order is unreadable. PASS when all are signed in. NA without a review machine. Detail: `review_machines.py`. |
| `reviewer_codex_weekly_headroom` | What is left of the weekly allowance of each review machine's Codex account. WARN at or under its floor. UNMEASURED without young figures. UNKNOWN when a result is unreadable. PASS above the floor. NA without a review machine or without codex. Detail: `review_machines.py`. |
