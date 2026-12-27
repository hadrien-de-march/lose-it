| Row | Grades |
|---|---|
| `hygiene_shared_checkout_on_main` | The checkout every worktree shares. FAIL on another branch than the deploy branch, or on none. WARN when over one commit behind the remote branch it last fetched. PASS otherwise. UNKNOWN when git refuses. On a CI runner the five rows of `hygiene.py` are one NA row, `hygiene`. Detail: `hygiene.py`. |
| `hygiene_worktrees_missing` | WARN on a registered worktree whose folder is gone; the locked ones, which `git worktree prune` skips, are counted apart. PASS without one. UNKNOWN when git refuses. Detail: `hygiene.py`. |
| `hygiene_untracked_in_shared_checkout` | WARN on an untracked file of the shared checkout named like a secret (`.env.bak*`, `*token*`, `*.pem`). Names only: no file is opened. PASS without one. UNKNOWN when git refuses. Detail: `hygiene.py`. |
| `hygiene_git_config_entries` | The `[branch]` sections of the shared git config, which every git command of every worktree reads. PASS up to 5,000, WARN over that, FAIL over 10,000. UNKNOWN when the file is unreadable. Detail: `hygiene.py`. |
| `hygiene_claim_locks` | WARN on a worktree claim lock over an hour old that names no worktree: nothing owns it, and it refuses its slot name to every later claim. PASS without one. UNKNOWN when the lock folder is missing or unreadable. Detail: `hygiene.py`. |
