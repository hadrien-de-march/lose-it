| Row | Grades |
|---|---|
| `session_review_repeats` | Session reviews that a server reviewer repeated. FAIL when surely over 5 % of them missed a HIGH, one or more. WARN when a drawn one waits over 48 h for its comparison. UNKNOWN when the audit's numbers are missing, unreadable or 2 h old. PASS otherwise. NA under 20 compared, where no audit ran, or with `review.session.mode: off`. Detail: `session_review_repeats.py`. |
