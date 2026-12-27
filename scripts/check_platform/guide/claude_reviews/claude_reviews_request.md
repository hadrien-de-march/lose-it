| Row | Grades |
|---|---|
| `claude_review_request` | WARN while an unapproved request is open (its age, the reviews that wait; the founders comment `/approve-claude-reviews` on it) or more than one is, when an approved one is not fully handled 30 min after its approval, or when the notice to the founders is uncertain. PASS otherwise. Detail: `claude_reviews_request.py`. |
