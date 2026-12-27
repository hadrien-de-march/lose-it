| Row | Grades |
|---|---|
| `ci_pr_gate_wait` | Whether queued jobs of a PR gate kind (`gate_starvation.gate_kinds`) get no box now, from the scaler's tick log. FAIL when a kind lacked boxes at every tick for more than 10 min up to the newest, else PASS. UNMEASURED without a tick in the last 10 min. UNKNOWN when the newest tick lacks the kind. NA without `gate_starvation`. Detail: `gate_starvation.py`. |
| `ci_box_busy_ratio` | Whether a paid box waits for its next config while jobs of its kind queue, from the same log. FAIL when one box did at every tick for at least 10 min up to the newest, serving no job, with under 70 % of the boxes busy. Else PASS. UNMEASURED, UNKNOWN and NA as `ci_pr_gate_wait`. Detail: `gate_starvation.py`. |
