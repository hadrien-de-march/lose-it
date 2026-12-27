| Row | Grades |
|---|---|
| `issues_deferral_chain` | How many times in a row each open section was postponed: a follow-up's own section is 2. WARN over the gate's limit (2). UNMEASURED when a chain runs in a circle or cannot be read. PASS otherwise. NA with no section. UNKNOWN on a failed read. One GraphQL call a level. `deferral_chain_row.py`. |
