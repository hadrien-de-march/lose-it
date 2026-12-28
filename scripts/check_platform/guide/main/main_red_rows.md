| Row | Grades |
|---|---|
| `main_red/<job>` | FAIL for each judged job red on the default branch, from the rolling issue of `main-red-issue.yml`: its first failures, the merges each can come from, its first and newest runs. It advises a revert only when one merge brought them all. It leaves at a green run on a commit that holds the red; for named test files, in any job, or once they are gone. Detail: `main_red_rows.py`. |
| `main_red/issue` | UNKNOWN, printed only when that issue or its record cannot be read: never read as no red. Detail: `main_red_rows.py`. |
| `main_red/record` | Whether that workflow works. FAIL when one of its runs failed in 24 h, or when a run judged by then ended 30 min to 24 h ago and started none. UNKNOWN when one waits over 3 h, or when its newest 1,000 runs do not reach back far enough. UNMEASURED while none has succeeded. NA without the workflow. PASS otherwise. Detail: `main_red_rows.py`. |
