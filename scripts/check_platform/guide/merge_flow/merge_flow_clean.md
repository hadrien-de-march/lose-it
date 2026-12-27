| Row | Grades |
|---|---|
| `merge_flow_clean_reviews_open` | PRs with a PASS review on the head, their wait and holder: `do-not-merge`, draft, conflict, this host's writer lease, merge hold. WARN when one waits over `green_to_merge_minutes` with nothing holding it. UNMEASURED when a review, or a late one's holder, was not read. Else PASS. NA with none. UNKNOWN on an unreadable listing. Detail: `merge_flow_clean.py`. |
