| Row | Grades |
|---|---|
| `ci_pr_gate_wait` | How long the oldest queued job of a PR gate kind (`gate_starvation.gate_kinds`) has waited for a runner or box, from the scaler's tick log. FAIL past 10 min, else PASS. An older scaler logs no age: its deficit is timed. UNMEASURED without a tick in the last 10 min. UNKNOWN when the newest tick lacks the kind. NA without `gate_starvation`. Detail: `gate_starvation.py`. |
| `ci_box_busy_ratio` | Whether a paid box waits for its next config while jobs of its kind queue, from the same log. FAIL when one box did at every tick for at least 10 min up to the newest, serving no job, with under 70 % of the boxes busy. Else PASS. UNMEASURED, UNKNOWN and NA as `ci_pr_gate_wait`. Detail: `gate_starvation.py`. |
