| Row | Grades |
|---|---|
| `backlog_issue/<N>` | FAIL when no open PR closes or addresses issue #N; WARN when one does, naming each PR and the signal. Detail: `backlog.py`. |
| `backlog_pr/<N>` | FAIL for each open PR, drafts included. Detail: `backlog.py`. |
| `backlog_draft/<N>` | One more FAIL for each draft PR (`isDraft`, same query), on top of its `backlog_pr/<N>` row. Detail: `backlog.py`. |
| `backlog_issues`, `backlog_prs`, `backlog_drafts`, `issues_tracker_tail`, `backlog_no_ci_runs` | One PASS row for a kind with no item. With only theme trackers open, `backlog_issues` is that PASS row and says so. Detail: `backlog.py`, `backlog_tracker_tail.py`, `backlog_runless.py`. |
