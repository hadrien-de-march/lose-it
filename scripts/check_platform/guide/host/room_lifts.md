| Row | Grades |
|---|---|
| `room_lifts` | NA when `room_listeners` declares no pair. UNKNOWN when the ledger folder cannot be listed. Detail: `room_lifts.py`. |
| `room_lifts/<room>/<member>` | How often the budget check on a member's costly jobs was right over 7 days, judged on their measured cost. PASS from 80 %, WARN below. UNMEASURED when no job has a measured cost and a verdict before and after. NA when the check (`heavy_gate=real_risk`) is unused. UNKNOWN when a ledger is unreadable. Detail: `room_lifts.py`. |
