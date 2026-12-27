| Row | Grades |
|---|---|
| `retro_weekly` | FAIL when the last retrospective is older than `retro.weekly.window_days` plus one day (8 by default), or an applied finding is past its due day without a verdict (up to 15 named). PASS otherwise. UNMEASURED before the first retrospective, while the ledger is empty. UNKNOWN when an input cannot be read. NA without the `retro` template group. Detail: `retro_weekly.py`. |
