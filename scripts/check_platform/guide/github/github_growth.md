| Row | Grades |
|---|---|
| `github_branches` | The branches against the published 5,000, and the dead ones (WARN from `dead_branches_warn`): the tip is a closed PR's head, or a commit of the default branch. An open PR keeps its head and its base branch alive. Detail: `github_growth.py`. |
| `github_artifacts` | The Actions artifacts and their stored size, estimated from up to 15 pages of 100 spread over the listing (the largest file counts once), against `artifact_storage_mb`. WARN from 80 % of it, FAIL past it, PASS under. An expired artifact stores nothing. GitHub shares that storage between the account's repositories; this row reads one. Detail: `github_growth.py`. |
| `github_caches` | The Actions caches against the published 10 GB per repository. Detail: `github_growth.py`. |
| `github_runs` | The runs of the 24 h to the last full hour, and the share that ended cancelled or skipped: WARN from 25 % (UNVALIDATED). A window whose count stands at GitHub's ceiling (2,500) is counted in halves; UNKNOWN when one of 1.5 h does. Detail: `github_growth.py`. |
| `github_comments` | WARN for an open issue or PR at 80 % of 2,500 comments, past which GitHub refuses the next one, and for `watched_thread` when its pace reaches that in under 30 days (UNVALIDATED). Detail: `github_growth.py`. |
| `github_pr_noise` | The median bot comments (WARN from 5) and their size (WARN from 25 KB) per PR merged in 7 days, over at most 14 PRs a day (UNVALIDATED). UNKNOWN when one of them has over 100 comments, because the rest are not listed. NA when no PR was merged in 7 days: there is no median, and none is kept. Detail: `github_growth.py`. |
| `github_repository_size` | The repository's size on GitHub's disk against the published 10 GB. Detail: `github_growth.py`. |
| `github_largest_paths` | NA, informational: the 5 largest tracked files. Detail: `github_growth.py`. |
| `github_directory_width` | The widest directory against the published 3,000 entries, and the change of that largest count. Detail: `github_growth.py`. |
| `github_history` | Only when the kept readings cannot be read, locked within 60 s or written: UNKNOWN, naming the file. The other rows then have no change to show. Detail: `github_growth.py`. |
