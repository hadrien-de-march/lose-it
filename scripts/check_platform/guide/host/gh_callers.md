| Row | Grades |
|---|---|
| `host_gh_callers` | Who spent this host's REST calls (user token) in 1 h. A paginated read counts its pages, or as 2 calls when they were not counted. WARN: one makes over `HSTACK_GH_CALLER_WARN_SHARE` (0.5) of a login's calls, and that login used over half its allowance. Else PASS. The board is not graded. NA: none graded. UNMEASURED: no ledger. UNKNOWN: a bad line. Detail: `gh_callers.py`. |
