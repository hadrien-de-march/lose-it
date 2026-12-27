| Row | Grades |
|---|---|
| `urgent_lane_review/<pr>` | One row per merge of the urgent lane in 7 days, reviewed after it. Without a verdict: PASS under 2 h, FAIL from 2 h, DANGER from 6 h. FAIL on a HIGH or MEDIUM until its follow-up issue is open and its fixer started, and on a `DESIGN_CONFLICT` until it is `DECIDED:`. NA without a merge. No row where the lane was never used. Detail: `urgent_lane_reviews.py`. |
