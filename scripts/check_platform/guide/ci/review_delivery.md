| Row | Grades |
|---|---|
| `review_delivery` | Whether Agent Review answered, from each PR's newest 20 comments. FAIL when the newest review of a current head gave no verdict (`INFRASTRUCTURE`). WARN when only a superseded head had one in 6 h. Both name who refused and why. Else PASS, naming heads whose review may be in older comments. NA with no open PR. UNKNOWN on an unreadable listing. Detail: `review_delivery.py`. |
