| Row | Grades |
|---|---|
| `review_wait_p90` | Per fresh verdict, its time minus its start: a head's first from its pull_request CI run, a later one from its own attempt. FAIL over 5 min in the last 24 h, else PASS. Under 20 verdicts that day: in 7 days, or, when those are over, today's wait of all on the shared machines if its newest 3 agree. NA without a measurable wait. Detail: `reviews_wait.py`. |
