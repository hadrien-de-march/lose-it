| Row | Grades |
|---|---|
| `issues_followup_drain` | NA with no open section (and none before), or with `followup_drain.enabled: false`. UNKNOWN when the config or the trackers cannot be read. No such row otherwise. Detail: `followup_drain_rows.py`. |
| `issues_followup_stock_flow` | Open sections, and what opened and closed since the newest snapshot at least 7 days old, a section that did both in between included when a snapshot (one every 6 hours) saw it. FAIL when the net growth is over `net_per_day` (0). UNMEASURED until a snapshot is a week old. Detail: `followup_drain_rows.py`. |
| `issues_followup_pickup` | The p50 and p90 age of the open sections of each theme, from the merge of the parent. FAIL over `pickup_p90_days` (7), or a theme's own value. Detail: `followup_drain_rows.py`. |
| `issues_followup_cost` | Merged pull requests with a `Sections:` line since that snapshot x `launch_percent`, per closed section: an estimate. FAIL over `percent_per_section` (0.05), or when nothing closed while sections are open. Detail: `followup_drain_rows.py`. |
| `issues_section_source_sha` | FAIL naming each open section whose Source SHA is not 40 characters: no pickup claim can name it. Detail: `followup_drain_rows.py`. |
| `issues_followup_queue` | The scheduled planner on this host. NA where its job is not installed, also after a pass by hand. FAIL when its last pass failed, left something out or is over an hour old, or a prompt waits past `hold_hours`. Detail: `followup_drain_rows.py`. |
